"""TCPInterface class for communicating with Meshtastic devices over TCP connections.

This module provides the TCPInterface class which handles communication with
Meshtastic devices via TCP/IP network connections.
"""

import contextlib
import logging
import math
import select
import socket
import threading
import time
from typing import IO, Any, Callable

# pylint: disable=R0917
from meshtastic._transport_selection import _connect_tcp, _network_addresses
from meshtastic.cancellation import (
    _cancellable_init,
    _check_cancelled,
    _connect_socket,
    _current_event,
)
from meshtastic.mesh_interface_runtime.connection_fence import (
    _connection_fence_expected,
    _connection_fence_is_stale,
)
from meshtastic.stream_interface import (
    WRITE_PROGRESS_TIMEOUT_SECONDS,
    StreamInterface,
)
from meshtastic.transport_retry import (
    _exponential_retry_delay,
    _plan_counted_retry,
    _sleep_interruptibly,
)

DEFAULT_TCP_PORT = 4403
TCP_CLOSE_DRAIN_TIMEOUT_SECONDS = 0.25
TCP_CLOSE_DRAIN_BUFFER_BYTES = 4096
TCP_IO_EXCEPTIONS: tuple[type[BaseException], ...] = (
    OSError,
    ValueError,
    TypeError,
)
logger = logging.getLogger(__name__)
_TRANSPORT_FD_STATE_VALUEERROR_MARKERS: tuple[str, ...] = (
    "fd is none",
    "file descriptor cannot be a negative integer",
    "invalid file descriptor",
    "negative file descriptor",
    "bad file descriptor",
    "closed file",
)


def _is_transport_fd_state_value_error(exc: ValueError) -> bool:
    """Return whether a ValueError indicates a transient fd/state race."""
    message = str(exc).casefold()
    return any(marker in message for marker in _TRANSPORT_FD_STATE_VALUEERROR_MARKERS)


class TCPInterface(StreamInterface):  # pylint: disable=too-many-instance-attributes
    """Interface class for meshtastic devices over a TCP link."""

    DEFAULT_CONNECT_TIMEOUT = 10.0
    CONNECT_TIMEOUT_ERROR = (
        "connectTimeout must be a positive finite number (bool values are not accepted), "
        "got {0!r} (type: {1})"
    )
    SOCKET_NOT_CONNECTED_ERROR = "TCP socket is closed or not connected"
    SOCKET_READ_DEAD_ERROR_LOG = "Socket read error, treating as dead socket: %s"
    READ_LENGTH_ERROR = "length must be a positive int, got {value!r}"
    WRITE_TIMEOUT_ERROR = "TCP write timed out waiting for socket readiness"
    WRITE_NO_PROGRESS_ERROR = "TCP write returned no bytes"
    CONNECT_SHUTTING_DOWN_ERROR = "Cannot connect to {}: interface is shutting down"
    RECONNECT_DISABLED_AFTER_FATAL_ERROR = (
        "Cannot connect to {}: reconnect disabled after fatal disconnect"
    )
    DEFAULT_MAX_RECONNECT_ATTEMPTS = 8
    DEFAULT_RECONNECT_BACKOFF = 1.6
    DEFAULT_RECONNECT_BASE_DELAY = 1.0
    DEFAULT_RECONNECT_MAX_DELAY = 30.0
    DEFAULT_RECONNECT_SLEEP_SLICE = 0.25

    @_cancellable_init
    def __init__(
        self,
        hostname: str,
        debugOut: IO[str] | Callable[[str], Any] | None = None,
        noProto: bool = False,
        connectNow: bool = True,
        portNumber: int = DEFAULT_TCP_PORT,
        noNodes: bool = False,
        timeout: float = 300.0,
        connectTimeout: float | None = DEFAULT_CONNECT_TIMEOUT,
        networkInterface: str | None = None,
        *,
        cancelEvent: threading.Event | None = None,
    ) -> None:
        """Initialize a TCPInterface for a meshtastic device and optionally establish a TCP connection.

        Parameters
        ----------
        hostname : str
            Hostname or IP address of the device to connect to.
        debugOut : IO[str] | Callable[[str], Any] | None
            Optional debug output stream or callable; passed to the base class. (Default value = None)
        noProto : bool
            If True, disable protocol handling. (Default value = False)
        connectNow : bool
            If True, attempt to open the TCP connection during initialization. (Default value = True)
        portNumber : int
            TCP port to connect to (default: DEFAULT_TCP_PORT).
        noNodes : bool
            If True, do not populate node state. (Default value = False)
        timeout : float
            Request/response timeout in seconds (default: 300.0).
        connectTimeout : float | None
            Timeout in seconds for socket connect attempts (default: 10.0).
            ``None`` omits the timeout parameter, allowing the platform socket
            default to apply.
        cancelEvent : threading.Event | None
            Optional caller-owned event. Setting it cancels construction and
            releases partial resources. It is not retained by a connected interface.

        networkInterface : str | None
            Local NIC name or source IP to bind for every connection attempt.
            Routing still follows the operating system's routing table.
        """
        if connectTimeout is not None:
            if (
                isinstance(connectTimeout, bool)
                or not isinstance(connectTimeout, (int, float))
                or not math.isfinite(connectTimeout)
                or connectTimeout <= 0
            ):
                raise ValueError(
                    self.CONNECT_TIMEOUT_ERROR.format(
                        connectTimeout, type(connectTimeout).__name__
                    )
                )

        self.stream = None
        self._provides_own_stream = True

        self.hostname: str = hostname
        self.portNumber: int = portNumber
        self._connect_now: bool = connectNow
        self._connect_timeout: float | None = connectTimeout
        self._network_interface = networkInterface
        # Pre-assign base-class attributes so __repr__ stays safe even if
        # myConnect() raises before StreamInterface.__init__ runs.
        self.debugOut = debugOut
        self.noProto = noProto
        self.noNodes = noNodes

        self.socket: socket.socket | None = None
        # The socket whose bytes the stream decoder currently holds. Owned by
        # the reader thread; None until the reader adopts its first socket.
        self._decoder_socket: socket.socket | None = None
        if networkInterface is not None:
            _network_addresses(networkInterface)
        self._reconnect_attempts = 0
        self._max_reconnect_attempts = self.DEFAULT_MAX_RECONNECT_ATTEMPTS
        self._reconnect_backoff = self.DEFAULT_RECONNECT_BACKOFF
        self._reconnect_base_delay = self.DEFAULT_RECONNECT_BASE_DELAY
        self._reconnect_max_delay = self.DEFAULT_RECONNECT_MAX_DELAY
        self._reconnect_lock = threading.RLock()
        self._reconnect_attempt_lock = threading.Lock()
        self._reconnect_dial = threading.local()
        self._reconnect_attempt_in_progress = False
        self._fatal_disconnect = False

        try:
            if connectNow:
                self.myConnect()
            super().__init__(
                debugOut=debugOut,
                noProto=noProto,
                connectNow=connectNow,
                noNodes=noNodes,
                timeout=timeout,
            )
        except BaseException:
            # myConnect() runs before base init so ensure we don't leak socket
            # resources if StreamInterface setup fails.
            sock = self.socket
            if sock is not None:
                self._close_socket_handle(sock)
                with self._reconnect_lock:
                    self.socket = None
            raise

    def __repr__(self) -> str:
        """Return a concise string representation of the TCPInterface instance including hostname and relevant flags.

        Returns
        -------
        str
            A representation showing the hostname and any active options:
            `debugOut`, `noProto`, `connectNow=False` (when configured), socket
            state, a non-default `portNumber`, and `noNodes`.
        """
        rep = f"TCPInterface({self.hostname!r}"
        if self.debugOut is not None:
            rep += f", debugOut={self.debugOut!r}"
        if self.noProto:
            rep += ", noProto=True"
        if not self._connect_now:
            rep += ", connectNow=False"
        if self.socket is None:
            rep += ", socket=None"
        if self.portNumber != DEFAULT_TCP_PORT:
            rep += f", portNumber={self.portNumber!r}"
        if self.noNodes:
            rep += ", noNodes=True"
        if self._network_interface is not None:
            rep += f", networkInterface={self._network_interface!r}"
        rep += ")"
        return rep

    def _socket_shutdown(self, sock: socket.socket | None = None) -> None:
        """Initiate a bidirectional shutdown of the specified socket if one exists.

        When ``sock`` is omitted, operates on ``self.socket``.
        """
        sock_to_shutdown = self.socket if sock is None else sock
        if sock_to_shutdown is not None:
            with contextlib.suppress(OSError):
                sock_to_shutdown.shutdown(socket.SHUT_RDWR)

    def _close_socket_handle(self, sock: socket.socket | None) -> None:
        """Best-effort shutdown/close for a concrete socket handle."""
        if sock is None:
            return
        with contextlib.suppress(Exception):
            self._socket_shutdown(sock)
        with contextlib.suppress(Exception):
            sock.close()

    def _raise_if_connect_blocked_locked(self) -> None:
        """Raise when current state disallows opening a new TCP socket.

        Must be called while holding ``_reconnect_lock``.
        """
        if getattr(self, "_wantExit", False):
            raise ConnectionError(
                self.CONNECT_SHUTTING_DOWN_ERROR.format(self.hostname)
            )
        if self._fatal_disconnect:
            raise ConnectionError(
                self.RECONNECT_DISABLED_AFTER_FATAL_ERROR.format(self.hostname)
            )

    def _connect_socket_if_needed(self) -> None:
        """Open a TCP socket when none is active, with reconnect-safe serialization."""
        while True:
            reconnect_in_progress = False
            with self._reconnect_attempt_lock:
                should_connect = False
                with self._reconnect_lock:
                    if self.socket is not None:
                        # The historical connect() contract is a silent return
                        # for an installed socket, even if a reconnect is still
                        # starting config or shutdown was subsequently requested.
                        return
                    if self._reconnect_attempt_in_progress:
                        # A public connect() waiting for another reconnect must
                        # still respect shutdown/fatal intent immediately instead
                        # of polling until the in-flight attempt finishes. An
                        # already-active socket keeps the historical silent-return
                        # path below; StreamInterface.connect() coordinates with
                        # close() for that case.
                        self._raise_if_connect_blocked_locked()
                        reconnect_in_progress = True
                    else:
                        self._raise_if_connect_blocked_locked()
                        # Fence a custom myConnect() implementation before it
                        # can bind a transport. Do this only while no socket is
                        # installed, so a rejected or redundant public connect
                        # cannot advance a live socket's delivery generation.
                        self._bump_connection_generation()
                        should_connect = True
                if should_connect:
                    self.myConnect()
                    return
            if not reconnect_in_progress:
                return
            # Give the in-flight reconnect attempt a chance to finish before
            # reevaluating socket state. A condition variable would avoid polling,
            # but the small sleep keeps this path simple and lock-order-safe.
            time.sleep(self.DEFAULT_RECONNECT_SLEEP_SLICE)

    def _close_socket_if_current(self, sock: socket.socket | None) -> bool:
        """Best-effort socket teardown and conditional state clear.

        Returns
        -------
        bool
            `True` if this call cleared `self.socket` (because it still matched
            `sock` and close did not own teardown), otherwise `False`.
        """
        if sock is None:
            return False
        # Invalidate the socket under the same lock as reconnect success before
        # performing native close. Closing first left a window where reconnect
        # could report a closed handle as its current successful owner.
        retired_generation = None
        with self._connect_lock:
            # Once close publishes shutdown intent, it alone owns the socket,
            # including the write half of a socket whose reader observed EOF.
            # Synchronize this decision with the close gate, not just _wantExit.
            if self._stream_close_in_progress:
                return False
            with self._reconnect_lock:
                is_current = self.socket is sock
                if is_current:
                    # Transport ownership precedes the heartbeat lock, as on
                    # adoption. close() handles retirement once closing begins.
                    with self._heartbeat_lock:
                        if not self._closing:
                            retired_generation = self._connection_generation
                        self.socket = None
        # A native close may block while another thread adopts a successor.
        # Notify outside both locks and never read the generation again.
        if retired_generation is not None:
            self._delivery_runtime._disconnect(retired_generation)
        self._close_socket_handle(sock)
        return is_current

    def myConnect(self) -> None:
        """Establish a TCP connection to the instance hostname and port.

        Stores the resulting connected socket on self.socket. The shared dial
        helper also serves reconnect attempts and invalidates the previous
        connection lifetime before the new socket can be observed. A parked
        heartbeat then fails the fence instead of writing into the replacement.
        The constructor's first socket has no heartbeat to invalidate, so the
        bump is a no-op before the base constructor creates the heartbeat state.
        """
        adopted = self._dial_and_adopt_socket()
        if hasattr(self._reconnect_dial, "adopted"):
            self._reconnect_dial.adopted = adopted

    def _dial_for_reconnect(self) -> socket.socket | None:
        """Honor myConnect overrides without claiming another thread's socket."""
        # Only a call through the base adoption path proves ownership. A
        # custom dial may install its own socket but cannot authorize a drop.
        self._reconnect_dial.adopted = None
        try:
            self.myConnect()
            adopted: socket.socket | None = self._reconnect_dial.adopted
            return adopted
        finally:
            del self._reconnect_dial.adopted

    def _dial_and_adopt_socket(self) -> socket.socket | None:
        """Dial and return the socket only if this call adopts it."""
        logger.debug("Connecting to %s", self.hostname)
        server_address = (self.hostname, self.portNumber)
        if self._network_interface is not None:
            # Explicit source binding takes precedence; _connect_tcp honors
            # construction cancellation between its per-address attempts.
            connected_socket = _connect_tcp(
                self.hostname,
                self.portNumber,
                self._network_interface,
                self._connect_timeout,
            )
        elif _current_event() is not None:
            connected_socket = _connect_socket(server_address, self._connect_timeout)
        elif self._connect_timeout is None:
            connected_socket = socket.create_connection(server_address)
        else:
            connected_socket = socket.create_connection(
                server_address, timeout=self._connect_timeout
            )
        discard_redundant_socket = False
        closing = False
        try:
            _check_cancelled()
            connected_socket.settimeout(None)
            with self._reconnect_lock:
                if getattr(self, "_wantExit", False):
                    closing = True
                elif self.socket is not None:
                    discard_redundant_socket = True
                else:
                    # A dial can overlap failure of the installed socket.
                    # Advance the fence only when this handle wins adoption.
                    self._bump_connection_generation()
                    self.socket = connected_socket
                    self._fatal_disconnect = False
        except BaseException:
            # Until self.socket adopts the handle, all exit paths—including
            # KeyboardInterrupt and SystemExit—must retire the native socket.
            self._close_socket_handle(connected_socket)
            raise
        if closing or discard_redundant_socket:
            self._close_socket_handle(connected_socket)
            if closing:
                raise ConnectionError(
                    self.CONNECT_SHUTTING_DOWN_ERROR.format(self.hostname)
                )
            logger.debug(
                "Dropping redundant TCP socket for %s because a socket is already active.",
                self.hostname,
            )
            return None
        return connected_socket

    @staticmethod
    def _notify_pending_sender_failure(pending_entry: Any, reason: str) -> bool:
        """Best-effort notify a pending sender entry about reconnect queue drop.

        Supports common waiter/future-like interfaces when present. Returns
        True when any notifier was invoked.
        """
        # Future-like objects.
        set_exception = getattr(pending_entry, "set_exception", None)
        if callable(set_exception):
            set_exception(ConnectionError(reason))
            return True

        # Custom waiter patterns.
        set_failed = getattr(pending_entry, "set_failed", None)
        if callable(set_failed):
            set_failed(ConnectionError(reason))
            return True

        signal_set = getattr(pending_entry, "set", None)
        if callable(signal_set):
            # Event-style waiters only receive wakeup semantics; callers must check
            # reconnect/error state separately for failure details.
            signal_set()
            return True
        return False

    def close(self) -> None:
        """Close the TCP connection and stop the reader thread.

        Send the disconnect frame, half-close the send side, and allow a bounded
        reader drain before forcing socket teardown. Join the reader after
        teardown as well so a peer that keeps its send side open cannot strand
        the reader indefinitely.
        """
        logger.debug("Closing TCP stream")
        self._shared_close()

    def _close_transport_and_join_reader(self) -> None:
        """Finish TCP teardown only while the shared close gate is owned."""
        try:
            self._close_stream_safely()
        finally:
            self._close_socket_and_join_reader()

    def _close_socket_and_join_reader(self) -> None:
        """Release the TCP handle even when shared close cleanup fails."""
        # The cancellation wrapper can call close() while the constructor is
        # still validating arguments, before the reconnect lock exists. No
        # other thread can own this partial instance at that point.
        reconnect_lock = getattr(self, "_reconnect_lock", None)
        if reconnect_lock is None:
            sock = getattr(self, "socket", None)
            self.socket = None
        else:
            with reconnect_lock:
                sock = self.socket
                self.socket = None
        try:
            if sock is not None:
                deadline = time.monotonic() + TCP_CLOSE_DRAIN_TIMEOUT_SECONDS
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_WR)
                rx_thread = getattr(self, "_rxThread", None)
                if (
                    rx_thread is not None
                    and rx_thread is not threading.current_thread()
                    and rx_thread.is_alive()
                ):
                    rx_thread.join(timeout=TCP_CLOSE_DRAIN_TIMEOUT_SECONDS)
                # The normal reader stops on shutdown intent, often leaving
                # buffered bytes. Consume them without publishing callbacks,
                # but never race another reader or extend the close budget.
                if (
                    rx_thread is None
                    or rx_thread is threading.current_thread()
                    or not rx_thread.is_alive()
                ):
                    self._drain_closing_socket(sock, deadline=deadline)
        finally:
            self._close_socket_handle(sock)
            # Unblock a reader that outlived the graceful close window.
            self._join_reader_thread()

    @staticmethod
    def _drain_closing_socket(sock: socket.socket, *, deadline: float) -> None:
        """Discard pending input until EOF or the shared close deadline."""
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                readable, _, _ = select.select([sock], [], [], remaining)
                if not readable or not sock.recv(TCP_CLOSE_DRAIN_BUFFER_BYTES):
                    break
        except TCP_IO_EXCEPTIONS:
            # The reader or another shutdown path may have closed the handle.
            pass

    def connect(self) -> None:
        """Ensure socket availability, then run shared StreamInterface startup.

        Raises
        ------
        ConnectionError
            If connect is attempted while shutdown is in progress.
        ConnectionError
            If reconnect has been disabled after a fatal disconnect.
        """
        # The socket helper fences new bindings; the shared connect path
        # advances the generation only after accepting a reader startup.
        self._connect_socket_if_needed()
        super().connect()

    def _write_bytes(self, b: bytes) -> None:
        """Send the full byte sequence over the TCP socket with progress timeout protection.

        Uses ``select.select`` to wait for socket writability before each partial
        send so this method cannot block indefinitely inside a single ``send()``
        call. When a transport failure detaches the current socket, the
        connection lifetime's pending delivery outcomes are retired before the
        error propagates.

        Parameters
        ----------
        b : bytes
            Bytes to send.

        Raises
        ------
        ConnectionError
            If the TCP socket is missing or disconnected.
        OSError
            If the underlying socket write fails.
        """
        # Intentionally snapshot without _reconnect_lock; concurrent close/reconnect
        # is handled by sendall() exceptions and _close_socket_if_current().
        sock = self.socket
        # Connection fence: a send marked in flight in a previous connection
        # lifetime must never write into this lifetime's socket. The check runs
        # after the socket was captured into the local ``sock`` and the write
        # loop below sends only that captured object; the generation is bumped
        # before any replacement transport can be bound, so a passing check
        # proves ``sock`` is the lifetime the send started in. This read takes
        # no locks, so it cannot self-deadlock against _reconnect_lock.
        if _connection_fence_is_stale(self._connection_generation):
            logger.debug(
                "Dropping send fenced to a previous connection lifetime "
                "(send generation %s, transport generation %s); the "
                "socket has been replaced.",
                _connection_fence_expected(),
                self._connection_generation,
            )
            return
        if sock is None:
            raise ConnectionError(self.SOCKET_NOT_CONNECTED_ERROR)
        # Validate payload shape before entering socket-recovery handling so
        # caller contract errors do not reset an otherwise healthy socket.
        payload = memoryview(b)
        try:
            total_sent = 0
            write_deadline = time.monotonic() + WRITE_PROGRESS_TIMEOUT_SECONDS
            while total_sent < len(payload):
                remaining = write_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(self.WRITE_TIMEOUT_ERROR)
                _, writable, _ = select.select([], [sock], [], remaining)
                if not writable:
                    raise TimeoutError(self.WRITE_TIMEOUT_ERROR)
                sent = sock.send(payload[total_sent:])
                if sent <= 0:
                    raise OSError(self.WRITE_NO_PROGRESS_ERROR)
                total_sent += sent
                write_deadline = time.monotonic() + WRITE_PROGRESS_TIMEOUT_SECONDS
        except TCP_IO_EXCEPTIONS as ex:
            logger.warning(
                "TCP write failed (%d bytes), resetting socket: %s", len(b), ex
            )
            if self._close_socket_if_current(sock):
                logger.debug(
                    "Reconnect deferred to reader/reconnect path for %s",
                    self.hostname,
                )
            if isinstance(ex, TypeError):
                # Socket backends can surface fd-state races here (for example
                # TypeError("fd is None")) after a descriptor is invalidated
                # during close/reconnect. These cases are intentional,
                # regression-tested transport failures and should continue down
                # the reconnect path as OSError, not be treated as programmer
                # bugs or silently ignored.
                raise OSError(str(ex)) from ex
            if isinstance(ex, ValueError):
                if _is_transport_fd_state_value_error(ex):
                    raise OSError(str(ex)) from ex
                raise
            raise

    def _adopt_decoder_socket_locked(self, sock: socket.socket) -> None:
        """Adopt `sock` as the connection the stream decoder is assembled against.

        Must be called while holding ``_reconnect_lock`` with ``sock`` verified
        as the current socket. When the reader moves from a retired socket to
        its replacement, the pending frame buffer and the device log line
        accumulator are discarded exactly once, so bytes from two connection
        lifetimes can never combine into one frame or one log line. Pauses
        between bytes on one socket never discard state, and a failed dial
        never reaches this method because no bytes are returned.
        """
        if self._decoder_socket is sock:
            return
        self._reset_connection_decoder()
        self._decoder_socket = sock

    def _compute_reconnect_delay(self) -> float:
        """Compute exponential reconnect backoff delay in seconds."""
        return _exponential_retry_delay(
            attempt=self._reconnect_attempts,
            base_delay=self._reconnect_base_delay,
            backoff=self._reconnect_backoff,
            max_delay=self._reconnect_max_delay,
        )

    def _sleep_reconnect_delay(self, delay: float) -> bool:
        """Sleep reconnect delay with frequent shutdown checks.

        Returns
        -------
        bool
            `True` if the full delay elapsed, `False` if interrupted by shutdown.
        """
        return _sleep_interruptibly(
            delay,
            should_abort=lambda: self._wantExit or self._fatal_disconnect,
            sleep_slice=self.DEFAULT_RECONNECT_SLEEP_SLICE,
            monotonic=time.monotonic,
            sleep=time.sleep,
        )

    def _on_fatal_disconnect(self, reason: str) -> None:
        """Mark the interface as fatally disconnected and stop reconnect attempts."""
        attempts = 0
        with self._reconnect_lock:
            if self._fatal_disconnect:
                return
            self._fatal_disconnect = True
            self._wantExit = True
            attempts = self._reconnect_attempts
        logger.error(
            "Stopping TCP reconnect for %s after %d attempts: %s",
            self.hostname,
            attempts,
            reason,
        )

    def _attempt_reconnect(self) -> bool:
        """Attempt to re-establish the TCP socket and rerun protocol startup.

        Returns
        -------
        bool
            `True` if reconnect and post-connect startup succeeded, `False` otherwise.
        """
        if not self._reconnect_attempt_lock.acquire(  # pylint: disable=consider-using-with
            blocking=False
        ):
            logger.debug("Reconnect already in progress for %s", self.hostname)
            return False
        released_attempt_lock = False
        owns_reconnect_attempt = False
        try:
            abort_reconnect = False
            should_mark_fatal = False
            attempt_number = 0
            delay = 0.0
            with self._reconnect_lock:
                if self._reconnect_attempt_in_progress:
                    abort_reconnect = True
                elif self._wantExit or self._fatal_disconnect:
                    abort_reconnect = True
                else:
                    retry_decision = _plan_counted_retry(
                        completed_attempts=self._reconnect_attempts,
                        max_attempts=self._max_reconnect_attempts,
                        base_delay=self._reconnect_base_delay,
                        backoff=self._reconnect_backoff,
                        max_delay=self._reconnect_max_delay,
                    )
                    if not retry_decision.should_retry:
                        should_mark_fatal = True
                    else:
                        self._reconnect_attempt_in_progress = True
                        owns_reconnect_attempt = True
                        self._reconnect_attempts = retry_decision.attempt
                        attempt_number = retry_decision.attempt
                        delay = retry_decision.delay

            if should_mark_fatal:
                self._on_fatal_disconnect("reconnect retry limit reached")
                return False
            if abort_reconnect:
                return False
            # Release the attempt lock before blocking delay/connect I/O. A per-attempt
            # flag still prevents overlapping reconnect/connect work.
            self._reconnect_attempt_lock.release()
            released_attempt_lock = True

            logger.debug(
                "Reconnect attempt %d/%d for %s in %.1fs",
                attempt_number,
                self._max_reconnect_attempts,
                self.hostname,
                delay,
            )
            if delay > 0.0 and not self._sleep_reconnect_delay(delay):
                return False
            reconnect_ok = False
            connect_failed = False
            previous_queue = None
            if threading.current_thread() is getattr(self, "_rxThread", None):
                snapshot = self._queue_send_runtime._snapshot_reconnect_queue()
                # A direct dial can win during backoff or the snapshot. In
                # that case the queue may already include its live sends.
                with self._reconnect_lock:
                    if self.socket is None:
                        previous_queue = snapshot
            # Only this dial's adoption result can authorize queue cleanup.
            # A direct myConnect() call may win after the snapshot.
            adopted_socket = None
            try:
                adopted_socket = self._dial_for_reconnect()
            except ConnectionError as connect_ex:
                logger.debug("Reconnect for %s aborted: %s", self.hostname, connect_ex)
                connect_failed = True
            except OSError as connect_ex:
                logger.warning("Reconnect to %s failed: %s", self.hostname, connect_ex)
                connect_failed = True

            if not connect_failed:
                # Keep the ownership decision and queue mutation atomic.
                # No socket I/O or waiter callback runs under either lock.
                with self._reconnect_lock:
                    reconnect_socket = self.socket
                    dropped_entries = (
                        self._queue_send_runtime._drop_queued_entries_for_reconnect(
                            previous_queue
                        )
                        if previous_queue is not None
                        and reconnect_socket is not None
                        and adopted_socket is reconnect_socket
                        and not self._wantExit
                        else []
                    )
                if dropped_entries:
                    drop_reason = (
                        f"Queued send dropped during reconnect for {self.hostname}"
                    )
                    notified = 0
                    for pending_entry in dropped_entries:
                        with contextlib.suppress(Exception):
                            if self._notify_pending_sender_failure(
                                pending_entry, drop_reason
                            ):
                                notified += 1
                    logger.warning(
                        "Dropped %d queued packet(s) before reconnect config on %s (notified=%d)",
                        len(dropped_entries),
                        self.hostname,
                        notified,
                    )
                if reconnect_socket is None:
                    logger.warning(
                        "TCP dial returned without setting socket for %s",
                        self.hostname,
                    )
                elif self._wantExit:
                    # close() may race while we reconnect; tear down the new socket.
                    self._close_socket_if_current(reconnect_socket)
                else:
                    try:
                        self._start_config()
                    # Keep reader thread alive on unexpected post-reconnect errors.
                    except Exception as config_ex:  # noqa: BLE001
                        logger.warning(
                            "Post-reconnect config for %s failed: %s",
                            self.hostname,
                            config_ex,
                        )
                        # Startup belongs to the socket adopted *before* the
                        # blocking config step. Do not close a replacement owner.
                        self._close_socket_if_current(reconnect_socket)
                    else:
                        with self._reconnect_lock:
                            # close() or a newer socket owner may have won
                            # while config startup was in progress. Never
                            # report the old socket as reconnected or clear
                            # a fatal/shutdown transition on that path.
                            if (
                                not self._wantExit
                                and not self._fatal_disconnect
                                and self.socket is reconnect_socket
                            ):
                                self._reconnect_attempts = 0
                                reconnect_ok = True

            return reconnect_ok
        finally:
            if not released_attempt_lock:
                self._reconnect_attempt_lock.release()
            if owns_reconnect_attempt:
                with self._reconnect_lock:
                    self._reconnect_attempt_in_progress = False

    # pylint: disable=too-many-return-statements
    # Multiple early returns are intentional here for clear handling of each
    # exit condition: no socket, shutdown requested (checked twice during
    # reconnect wait), reconnect failure, socket not set after reconnect,
    # shutdown during reconnect, successful reconnect, and normal data return.
    def _read_bytes(self, length: int) -> bytes:
        """Read up to `length` bytes from the TCP socket, handling dead connections and automatic reconnection.

        If a socket is present and data is available, returns the received bytes. If the
        socket is detected as disconnected, the method retires the connection lifetime's
        pending delivery outcomes, initiates a reconnect sequence, and returns
        `b""`. If no socket is available, the method attempts reconnect unless a
        shutdown is already requested.

        Parameters
        ----------
        length : int
            Maximum number of bytes to read. Must be a positive integer
            (booleans are rejected).

        Returns
        -------
        bytes
            The received bytes, or `b""` if no data was returned
            because the socket is absent, a reconnect was started, the result
            came from a retired socket, or shutdown was requested.

        Raises
        ------
        ValueError
            If `length` is not a positive integer (for example, bool,
            non-int, or `<= 0`).
        """
        if isinstance(length, bool) or not isinstance(length, int) or length <= 0:
            raise ValueError(self.READ_LENGTH_ERROR.format(value=length))
        sock = self.socket
        if sock is not None:
            try:
                data = sock.recv(length)
            except OSError as ex:
                logger.debug(self.SOCKET_READ_DEAD_ERROR_LOG, ex)
                data = b""
            except ValueError as ex:
                if not _is_transport_fd_state_value_error(ex):
                    raise
                logger.debug(self.SOCKET_READ_DEAD_ERROR_LOG, ex)
                data = b""
            except TypeError as ex:
                logger.debug(self.SOCKET_READ_DEAD_ERROR_LOG, ex)
                data = b""
            # empty byte indicates a disconnected socket,
            # we need to handle it to avoid an infinite loop reading from null socket
            if data == b"":
                logger.debug("dead socket, re-connecting")
                # Detach the dead socket, retire its pending delivery
                # outcomes, and reconnect without breaking the reader thread.
                if self._close_socket_if_current(sock):
                    self._attempt_reconnect()
                else:
                    logger.debug(
                        "Socket changed or close owns teardown, skipping reconnect"
                    )
                return b""
            with self._reconnect_lock:
                # Discard a result returned by a socket that was retired while
                # this read was in flight: the bytes belong to a dead
                # connection lifetime and must neither reach the decoder nor
                # reset the reconnect backoff of the replacement.
                if self.socket is not sock:
                    return b""
                # Start decoding on a clean boundary when the reader moves
                # from a retired socket to its replacement. Decoder state is
                # mutated here on the owning reader thread only.
                self._adopt_decoder_socket_locked(sock)
                # Reset reconnect backoff after any successful read from the active
                # socket so transient disconnects do not keep stale penalties.
                self._reconnect_attempts = 0
                self._fatal_disconnect = False
            return data

        # Socket may be briefly nulled by a concurrent writer failure; try to
        # recover unless shutdown was explicitly requested.
        if not self._wantExit and not self._fatal_disconnect:
            logger.debug("Socket unavailable, attempting reconnect")
            self._attempt_reconnect()
        return b""
