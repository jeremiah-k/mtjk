"""Binary Meshtastic packet channels for stream and BLE central transports."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import ssl
import sys
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ParamSpec, Protocol, TypeVar, cast

from meshtastic._transport_selection import _open_tcp_connection
from meshtastic.interface_proxy.wire import FrameDecoder, frame, validate_payload
from meshtastic.interface_proxy.ws_input import WebSocketInputChannel
from meshtastic.interfaces.ble.constants import (
    FROMNUM_UUID,
    FROMRADIO_UUID,
    TORADIO_UUID,
)
from meshtastic.interfaces.ble.gating import (
    _addr_lock_context,
    _clear_connecting,
    _inflight_connect_fenced,
    _interrupted_cleanup_fenced,
    _is_currently_connected_elsewhere,
    _live_ble_client_owns_address,
    _mark_connected,
    _mark_connecting,
    _mark_disconnected,
)
from meshtastic.interfaces.ble.stale_connection import _clear_stale_connection
from meshtastic.stream_interface import DEVICE_WAKE_DELAY, START2, WAKE_BYTE_COUNT
from meshtastic.websocket_interface import _phone_api_url

if TYPE_CHECKING:
    from bleak import BleakClient

_LOG = logging.getLogger(__name__)
_READ_CHUNK = 4096
_CLAIM_LOCK_POLL_SECONDS = 0.05
_SERIAL_SHORT_WRITE_ERROR: str = "serial proxy short write: {written}/{length}"
_BLE_DISCONNECT_TIMEOUT_SECONDS = 10.0
_BLE_RECEIVE_STOP_TIMEOUT_SECONDS = 5.0
_ble_close_tasks: set[asyncio.Task[None]] = set()
_P = ParamSpec("_P")
_T = TypeVar("_T")


async def _serial_io(
    operation: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """Finish bounded serial I/O before cancellation allows the port to close.

    Cancelling to_thread only cancels its awaiter. Closing/reopening the port
    while its worker still reads or writes can race descriptor reuse.
    """
    worker = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await worker
        raise


async def _write_exactly(port: _SerialPort, data: bytes) -> None:
    """Write the complete buffer or fail; a short write is never retried.

    A partially written stream leaves the peer's frame decoder in an
    ambiguous state, so a backend reporting fewer bytes than requested —
    including none — raises instead of resending the remainder. The write
    runs through ``_serial_io``, so cancellation still waits for the worker
    before the port may close.
    """
    written = await _serial_io(port.write, data)
    if written != len(data):
        raise OSError(
            _SERIAL_SHORT_WRITE_ERROR.format(written=written, length=len(data))
        )


class PacketChannel(Protocol):
    """One-direction-at-a-time byte-preserving protobuf channel."""

    async def recv(self) -> bytes | None:
        """Get the next complete protobuf message, or None for EOF."""

    async def send(self, payload: bytes) -> None:
        """Send one complete protobuf message."""

    async def close(self) -> None:
        """Release the channel's transport resources."""


class StreamChannel:
    """Framed stream reader/writer, backed by TCP or a POSIX file descriptor."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.reader = reader
        self.writer = writer
        self._decoder = FrameDecoder()
        self._pending: list[bytes] = []

    async def recv(self) -> bytes | None:
        """Read one packet, preserving other packets in the same stream chunk."""
        while not self._pending:
            chunk = await self.reader.read(_READ_CHUNK)
            if not chunk:
                return None
            self._pending.extend(self._decoder.feed(chunk))
        return self._pending.pop(0)

    async def send(self, payload: bytes) -> None:
        """Write one complete packet and apply asyncio transport backpressure."""
        self.writer.write(frame(payload))
        await self.writer.drain()

    async def close(self) -> None:
        """Close the stream and wait for shutdown where possible."""
        self.writer.close()
        with contextlib.suppress(OSError, ConnectionError, asyncio.TimeoutError):
            await asyncio.wait_for(self.writer.wait_closed(), 2)


class _SerialPort(Protocol):
    """Operations needed from an opened pyserial port."""

    def read(self, size: int) -> bytes:
        """Read up to ``size`` bytes or return empty bytes on timeout."""

    def write(self, data: bytes) -> int:
        """Return the number of bytes written."""

    def close(self) -> None:
        """Release the underlying file handle."""


class SerialChannel:
    """PySerial link with bounded blocking reads and explicit teardown."""

    def __init__(self, serial_port: _SerialPort) -> None:
        self._port = serial_port
        self._decoder = FrameDecoder()
        self._pending: list[bytes] = []

    @classmethod
    async def open(cls, path: str) -> SerialChannel:
        """Open one serial port at 115200 baud without initializing MeshInterface."""
        import serial  # type: ignore[import-untyped]  # pylint: disable=import-outside-toplevel  # optional at import time for pure framing tests

        def _open_port() -> _SerialPort:
            # Set control lines before opening, as SerialInterface does. The
            # default asserted RTS can hold USB radios in reset/bootloader mode.
            port = serial.Serial(
                port=None, baudrate=115200, timeout=0.2, write_timeout=5
            )
            try:
                port.port = path
                port.dtr = True  # nRF52 USB CDC requires DTR for output.
                port.rts = False
                if sys.platform != "win32":
                    port.exclusive = True
                port.open()
            except BaseException:
                port.close()
                raise
            return cast(_SerialPort, port)

        opening = asyncio.create_task(asyncio.to_thread(_open_port))
        try:
            port = await asyncio.shield(opening)
        except asyncio.CancelledError:
            # Cancelling to_thread cannot stop its worker. Reclaim the handle
            # after acquisition rather than losing it when the await is cancelled.
            with contextlib.suppress(Exception):
                port = await opening
                await asyncio.to_thread(port.close)
            raise
        try:
            # Match SerialInterface's wake/resynchronization behavior. The
            # whole wake sequence must land before the channel is exposed, so
            # a backend reporting a partial wake fails the open.
            await _write_exactly(port, bytes([START2] * WAKE_BYTE_COUNT))
            await asyncio.sleep(DEVICE_WAKE_DELAY)
        except BaseException:
            await asyncio.to_thread(port.close)
            raise
        return cls(port)

    async def recv(self) -> bytes | None:
        """Read framed bytes; a serial idle timeout is not EOF."""
        while not self._pending:
            chunk = await _serial_io(self._port.read, _READ_CHUNK)
            if not chunk:
                await asyncio.sleep(0)
                continue
            self._pending.extend(self._decoder.feed(bytes(chunk)))
        return self._pending.pop(0)

    async def send(self, payload: bytes) -> None:
        """Send exactly one frame, rejecting partial/zero-progress writes."""
        await _write_exactly(self._port, frame(payload))

    async def close(self) -> None:
        """Close the serial port; the bounded read timeout unblocks recv."""
        await asyncio.to_thread(self._port.close)


def _try_claim_ble_address(
    address: str, owner: object, aborted: threading.Event | None = None
) -> bool:
    """Atomically reserve a BLE address in the shared ownership registry.

    Runs as a short blocking critical section on a worker thread (the caller
    starts a dedicated thread): it takes the
    same per-address lock an in-flight ``BLEInterface.connect()`` holds,
    refuses when another in-process owner already holds a connected or
    connecting claim, refuses while an interrupted connect's disconnect
    cleanup is still fenced for the address or while a direct connect
    attempt to the address is in flight, and otherwise records a
    provisional connecting claim.
    Because the check and the claim happen under one lock acquisition, a
    concurrent interface connect either wins first (and this refuses) or sees
    this claim recorded (and its duplicate gate refuses).

    The per-address lock is always released before returning, so no registry
    or address lock is ever held across an ``await`` on the caller's event
    loop and the loop thread never blocks on it.
    """
    with _addr_lock_context(address) as lock:
        while not lock.acquire(timeout=_CLAIM_LOCK_POLL_SECONDS):
            if aborted is not None and aborted.is_set():
                return False
        try:
            if aborted is not None and aborted.is_set():
                return False
            # An interrupted direct client's BlueZ disconnect may still be
            # pending for this address; a new link here could race it.
            if _interrupted_cleanup_fenced(address):
                return False
            # A direct connect attempt is in flight for this address and
            # holds no connected or provisional claim yet; a new link here
            # could race it. The in-flight attempt's own owner is exempt.
            if _inflight_connect_fenced(address, owner=owner):
                return False
            if _is_currently_connected_elsewhere(address, owner=owner):
                return False
            _mark_connecting(address, owner=owner)
            return True
        finally:
            lock.release()


class BLECentralChannel:
    """Bleak central link to a real Meshtastic BLE radio.

    FROMNUM indicates queued data; FROMRADIO reads consume it. A slow polling
    fallback handles firmware/backend notification loss. GATT payloads are raw.

    The channel registers itself as the process-local owner of its address in
    the shared BLE ownership registry for its whole lifetime: a provisional
    claim from ``open()`` until the client is connected, then a connected
    claim until native cleanup completes or the backend disconnects. A failed
    or cancelled setup retains its claim until its cleanup task retires.
    """

    def __init__(self, client: BleakClient, address: str | None = None) -> None:
        self._client = client
        self._address = address
        self._wake = asyncio.Event()
        self._pending: asyncio.Queue[bytes] = asyncio.Queue(maxsize=256)
        self._transport_disconnected = asyncio.Event()
        self._disconnected = asyncio.Event()
        self._receive_error: Exception | None = None
        self._receive_task: asyncio.Task[None] | None = None
        self._claim_held = False
        self._opening = True
        self._backend_disconnected = threading.Event()
        self._close_task: asyncio.Task[None] | None = None
        self._closing = False
        self._claim_lock = threading.RLock()

    def _is_connection_connected(self) -> bool:
        """Report the live transport state for ownership-registry pruning."""
        # Keep ownership through notification setup and asynchronous disconnect,
        # including when the backend has already cleared is_connected.
        return self._claim_held or bool(self._client.is_connected)

    def _release_claim(self) -> None:
        """Retire this channel's claim without touching a successor's claim."""
        self._claim_held = False
        _mark_disconnected(self._address, owner=self)

    @classmethod
    async def open(
        cls, address: str, *, adapter: str | None = None
    ) -> BLECentralChannel:
        """Connect to a BLE radio using the existing Bleak dependency.

        The address is claimed in the process-wide ownership registry before
        any clearance or connection work, so a concurrent proxy open or
        ``BLEInterface.connect()`` for the same address serializes with this
        attempt: exactly one caller wins and the loser never disconnects the
        winner's link.
        """
        from bleak import BleakClient  # pylint: disable=import-outside-toplevel

        loop = asyncio.get_running_loop()
        link: BLECentralChannel | None = None

        def _disconnected(_client: object) -> None:
            # Bleak backends may invoke callbacks from a non-event-loop thread,
            # including while connect() is still in progress. Never touch an
            # asyncio.Event directly from that callback. The registry release
            # is owner-checked and idempotent and touches no asyncio objects.
            if link is not None:
                with link._claim_lock:
                    link._backend_disconnected.set()
                    if not link._opening and not link._closing:
                        link._release_claim()
                with contextlib.suppress(RuntimeError):  # event loop already closed
                    loop.call_soon_threadsafe(link._transport_disconnected.set)
                    loop.call_soon_threadsafe(link._wake.set)

        transport_options: dict[str, Any] = {}
        if adapter is not None:
            transport_options["bluez"] = {"adapter": adapter}
        client = BleakClient(
            address,
            disconnected_callback=_disconnected,
            **transport_options,
        )
        link = cls(client, address=address)

        # Claim the shared per-address gate before any clearance or connect
        # work. The critical section blocks a worker thread, never the event
        # loop, and releases the lock before the awaits below.
        aborted = threading.Event()
        worker_future: concurrent.futures.Future[bool] = concurrent.futures.Future()

        def _claim() -> None:
            try:
                result = _try_claim_ble_address(address, link, aborted)
            except BaseException as exc:
                worker_future.set_exception(exc)
            else:
                worker_future.set_result(result)

        # A pool warmed in the parent contains thread records without workers
        # after fork. A fresh daemon thread also avoids executor shutdown waiting
        # for an address lock held by another connection attempt.
        worker = threading.Thread(target=_claim, daemon=True, name="mtjk-ble-claim")
        worker.start()
        claim_future = asyncio.wrap_future(worker_future)
        try:
            claimed: bool = await asyncio.shield(claim_future)
        except BaseException:
            aborted.set()

            # A second cancellation must not interrupt claim cleanup. The
            # claim worker may still be running, so release any claim it made
            # once the result is available without awaiting in this handler.
            # The release attaches to the thread-side future, so it also
            # runs in the worker thread when the caller's loop closed before
            # the job finished; _clear_connecting takes the registry's own
            # lock and is safe from any thread.
            def _release_if_claimed(fut: concurrent.futures.Future[bool]) -> None:
                if not fut.cancelled() and fut.exception() is None and fut.result():
                    _clear_connecting(address, owner=link)

            if worker_future.done():
                _release_if_claimed(worker_future)
            else:
                worker_future.add_done_callback(_release_if_claimed)
            raise
        if not claimed:
            if _interrupted_cleanup_fenced(address):
                raise RuntimeError(
                    f"BLE address {address} is fenced: an interrupted "
                    "connection's disconnect cleanup has not been confirmed "
                    "retired; retry after it finishes or the fence expires"
                )
            if _inflight_connect_fenced(address, owner=link):
                raise RuntimeError(
                    f"BLE address {address} is fenced: a direct connection "
                    "attempt is already in flight; retry after it finishes "
                    "or the fence expires"
                )
            raise RuntimeError(
                f"BLE address {address} is already claimed by another "
                "in-process owner"
            )
        link._claim_held = True

        def _notified(_char: object, _value: bytearray) -> None:
            with contextlib.suppress(RuntimeError):  # late notification on shutdown
                loop.call_soon_threadsafe(link._wake.set)

        try:
            # BlueZ keeps a link open until something disconnects it; a link
            # stranded by a dead process stops the radio from advertising and
            # would break this connect. The claim excludes other registered
            # BLEInterface and proxy owners; low-level clients that bypass the
            # registry are outside this ownership protocol.
            # Transport failures are best-effort; an unconfirmed timeout
            # refuses this open so a late Disconnect cannot tear it down.
            if not _is_currently_connected_elsewhere(
                address, owner=link
            ) and not _live_ble_client_owns_address(address):
                await _clear_stale_connection(address, adapter=adapter)
            await client.connect(timeout=20)
            await client.start_notify(FROMNUM_UUID, _notified)
            with link._claim_lock:
                disconnected_during_open = link._backend_disconnected.is_set()
                link._opening = False
                if not disconnected_during_open:
                    _mark_connected(address, owner=link)
            if disconnected_during_open:
                # The backend dropped the link before the channel was handed
                # to the caller. Returning it would reserve an address whose
                # transport is gone and whose EOF latch stays set; fail and
                # let the outer handler retain the claim through cleanup.
                raise RuntimeError(
                    f"BLE transport for {address} disconnected during connection setup"
                )
            link._wake.set()  # drain anything queued before subscription
            link._receive_task = asyncio.create_task(link._poll_radio())
        except BaseException:
            # Cleanup retains the claim until the disconnect finishes. Shield
            # it so repeated cancellation cannot expose a successor to the
            # predecessor's pending BlueZ disconnect.
            with contextlib.suppress(Exception):
                await asyncio.shield(link._start_close())
            raise
        return link

    async def _poll_radio(self) -> None:
        try:
            while not self._transport_disconnected.is_set():
                # asyncio.timeout, not wait_for: on Python 3.11 wait_for
                # swallows a cancel that lands as the wake completes, which
                # kept this loop polling and close() waiting on it forever.
                try:
                    async with asyncio.timeout(0.4):
                        await self._wake.wait()
                except TimeoutError:
                    pass
                self._wake.clear()
                # Multiple packets can accumulate for a single FROMNUM change.
                while not self._transport_disconnected.is_set():
                    payload = bytes(await self._client.read_gatt_char(FROMRADIO_UUID))
                    if not payload:
                        break
                    validate_payload(payload)
                    # Stop fetching GATT values while the downstream is slow;
                    # a full queue is backpressure, not a radio disconnect.
                    await self._pending.put(payload)
        except Exception as exc:
            self._receive_error = exc
            _LOG.exception("BLE upstream read stopped")
        finally:
            # Signal EOF only after a packet blocked on queue space is enqueued.
            self._disconnected.set()

    async def recv(self) -> bytes | None:
        """Wait for a packet or disconnect, draining buffered data first.

        A GATT read failure must not be disguised as a normal radio EOF.
        """
        if not self._pending.empty():
            return self._pending.get_nowait()
        if self._disconnected.is_set():
            self._raise_receive_error()
            return None

        packet_task = asyncio.create_task(self._pending.get())
        disconnect_task = asyncio.create_task(self._disconnected.wait())
        try:
            await asyncio.wait(
                (packet_task, disconnect_task), return_when=asyncio.FIRST_COMPLETED
            )
            if packet_task.done():
                return packet_task.result()
            # A packet and disconnect can become ready in the same iteration.
            if not self._pending.empty():
                return self._pending.get_nowait()
            self._raise_receive_error()
            return None
        finally:
            for task in (packet_task, disconnect_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(packet_task, disconnect_task, return_exceptions=True)

    def _raise_receive_error(self) -> None:
        """Distinguish an invalid/failed GATT read from a clean disconnect."""
        if self._receive_error is not None:
            raise RuntimeError("BLE upstream receive failed") from self._receive_error

    async def send(self, payload: bytes) -> None:
        """Write one unframed protobuf to TORADIO."""
        await self._client.write_gatt_char(
            TORADIO_UUID, validate_payload(payload), response=True
        )

    async def close(self) -> None:
        """Cancel receive and disconnect the GATT client."""
        await asyncio.shield(self._start_close())

    def _start_close(self) -> asyncio.Task[None]:
        """Own one cleanup task until it retires even if every waiter cancels."""
        with self._claim_lock:
            if self._close_task is None:
                self._closing = True
                self._close_task = asyncio.create_task(self._close_transport())
                _ble_close_tasks.add(self._close_task)

                def _retire(task: asyncio.Task[None]) -> None:
                    _ble_close_tasks.discard(task)
                    if not task.cancelled():
                        task.exception()

                self._close_task.add_done_callback(_retire)
            return self._close_task

    async def _close_transport(self) -> None:
        """Keep the address reserved until bounded native cleanup retires."""
        try:
            receive_task = self._receive_task
            if receive_task is not None:
                receive_task.cancel()
                # A pending GATT read can ignore cancellation on some
                # backends. Bound the stop wait so the disconnect below still
                # runs and the claim can retire.
                with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                    async with asyncio.timeout(_BLE_RECEIVE_STOP_TIMEOUT_SECONDS):
                        await asyncio.shield(receive_task)
            async with asyncio.timeout(_BLE_DISCONNECT_TIMEOUT_SECONDS):
                await self._client.disconnect()
        finally:
            # Release the ownership claim on every path; the backend
            # disconnect callback may already have done so (idempotent).
            self._release_claim()


async def connect_upstream(
    uri: str,
    *,
    ble_adapter: str | None = None,
    network_interface: str | None = None,
    ws_tls_context: ssl.SSLContext | None = None,
) -> PacketChannel:
    """Connect to a serial, TCP, BLE, or WebSocket upstream radio endpoint."""
    if uri.startswith("serial:") and uri[7:]:
        return await SerialChannel.open(uri[7:])
    if uri.startswith("tcp:"):
        host, port = parse_tcp_endpoint(uri[4:])
        reader, writer = await _open_tcp_connection(host, port, network_interface)
        return StreamChannel(reader, writer)
    if uri.startswith("ble:") and uri[4:]:
        return await BLECentralChannel.open(
            uri[4:], **({"adapter": ble_adapter} if ble_adapter is not None else {})
        )
    if uri.startswith(("ws://", "wss://")):
        return await WebSocketInputChannel.open(
            _phone_api_url(uri), tls_context=ws_tls_context
        )
    raise ValueError(
        "proxy input must be serial:PATH, tcp:HOST:PORT, ble:ADDRESS, "
        "or a ws:// or wss:// URL"
    )


def parse_tcp_endpoint(text: str) -> tuple[str, int]:
    """Parse TCP endpoints, allowing bracketed IPv6 without colon ambiguity."""
    if text.startswith("["):
        closing = text.find("]")
        if closing == -1 or text[closing + 1 : closing + 2] != ":":
            raise ValueError("IPv6 TCP endpoints require [HOST]:PORT")
        host, port_text = text[1:closing], text[closing + 2 :]
    else:
        if text.count(":") != 1:
            raise ValueError("TCP endpoint must be HOST:PORT (IPv6 uses [HOST]:PORT)")
        host, port_text = text.rsplit(":", 1)
    if not host or not port_text.isdecimal():
        raise ValueError("TCP endpoint requires host and numeric port")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError("TCP port must be in range 1..65535")
    return host, port
