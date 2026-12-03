"""Meshtastic PhoneAPI transport over binary WebSocket messages."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
import threading
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from typing import IO, TYPE_CHECKING, Any, TypeVar
from urllib.parse import urlsplit, urlunsplit

from google.protobuf.message import DecodeError  # pylint: disable=no-name-in-module

from meshtastic._deadline import _remaining_timeout, _validate_timeout
from meshtastic.cancellation import _cancellable_init, _wait_future
from meshtastic.mesh_interface_runtime.connection_fence import (
    _connection_fence_is_stale,
)
from meshtastic.protobuf import mesh_pb2
from meshtastic.stream_interface import MAX_TO_FROM_RADIO_SIZE, StreamInterface

if TYPE_CHECKING:
    from websockets.asyncio.client import ClientConnection

__all__ = ["WebSocketInterface"]

_DEFAULT_PATH = "/api/v1/ws"
_OPEN_TIMEOUT = 10.0
_CLOSE_TIMEOUT = 1.0
_WRITE_TIMEOUT = 5.0
_REPLACED_CLOSE_CODE = 4001
_MISSING_WEBSOCKET_EXTRA_MESSAGE = (
    "WebSocket support requires the mtjk[websocket] extra "
    "(pip install 'mtjk[websocket]')"
)
_T = TypeVar("_T")
logger = logging.getLogger(__name__)
# The WebSocket library's DEBUG records can include entire binary messages.
_wire_logger = logging.Logger("meshtastic.websocket_wire", level=logging.WARNING)


class _WebSocketExtraMissingError(ImportError, StreamInterface.StreamInterfaceError):
    """A connection attempt needs the optional ``websockets`` package.

    Subclasses both ``ImportError`` (so callers detect a missing optional
    dependency the way they detect a missing ``bleak``) and
    ``StreamInterfaceError`` (so interface-error and CLI transport handling
    keeps working).
    """


def _phone_api_url(url: str) -> str:
    """Validate a direct WebSocket endpoint and fill in the PhoneAPI path."""
    if not url or any(
        char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url
    ):
        raise ValueError(
            "Provide a nonempty WebSocket URL without whitespace or control characters"
        )
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ValueError("Invalid WebSocket host or port") from exc
    if (
        parts.scheme not in {"ws", "wss"}
        or not parts.hostname
        or parts.username is not None
        or any((parts.query, parts.fragment))
        or port == 0
    ):
        raise ValueError("Provide a ws:// or wss:// URL with a host and optional path")
    path = _DEFAULT_PATH if parts.path in {"", "/"} else parts.path
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


class _WebSocketSession:
    """Own the async socket and expose bounded synchronous I/O to the reader."""

    def __init__(
        self, url: str, tls_context: ssl.SSLContext | None, timeout: float
    ) -> None:
        self._url = url
        self._tls_context = tls_context
        self._timeout = timeout
        self._ready: Future[ClientConnection] = Future()
        self._submission_lock = threading.Lock()
        self._closing = False
        self._operations: set[Future[Any]] = set()
        self._loop = asyncio.new_event_loop()
        self._task = self._loop.create_task(self._open())
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="websocket I/O"
        )
        try:
            self._thread.start()
        except BaseException:
            if self._thread.ident is None:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    self._loop.run_until_complete(self._task)
                self._loop.close()
            else:
                self._close()
            raise
        try:
            self.connection = _wait_future(self._ready, timeout)
        except BaseException:
            self._close()
            raise

    async def _open(self) -> None:
        # The TLS transport is installed through an optional extra.
        # pylint: disable=import-outside-toplevel
        try:
            from websockets.asyncio.client import connect
            from websockets.exceptions import InvalidStatus, WebSocketException
        except ImportError:
            self._fail(_WebSocketExtraMissingError(_MISSING_WEBSOCKET_EXTRA_MESSAGE))
            return

        class _DirectConnect(connect):  # pylint: disable=too-few-public-methods
            """Keep PhoneAPI traffic on the configured endpoint."""

            def process_redirect(self, exc: Exception) -> Exception:
                """Return the exception unchanged so redirects are never followed."""
                return exc

        try:
            tls_context = self._tls_context
            if tls_context is None and self._url.startswith("wss://"):
                tls_context = ssl.create_default_context()
            async with _DirectConnect(
                self._url,
                ssl=tls_context,
                open_timeout=self._timeout,
                close_timeout=_CLOSE_TIMEOUT,
                compression=None,
                proxy=None,
                max_size=MAX_TO_FROM_RADIO_SIZE,
                max_queue=16,
                logger=_wire_logger,
            ) as connection:
                if self._ready.set_running_or_notify_cancel():
                    self._ready.set_result(connection)
                    await self._loop.create_future()
        except asyncio.CancelledError:
            return
        except InvalidStatus as exc:
            status = exc.response.status_code
            message = f"WebSocket upgrade rejected (HTTP {status})"
            if status in (404, 405):
                message += ". Check the web listener port and PhoneAPI route."
            elif 300 <= status < 400:
                message += ". Use the radio's direct WebSocket URL."
            self._fail(StreamInterface.StreamInterfaceError(message))
        except WebSocketException as exc:
            # Handshake exceptions can contain response headers or a URI.
            self._fail(
                StreamInterface.StreamInterfaceError(
                    f"WebSocket protocol failure ({type(exc).__name__})"
                )
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self._fail(exc)

    def _fail(self, error: Exception) -> None:
        if not self._ready.done() and self._ready.set_running_or_notify_cancel():
            self._ready.set_exception(error)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._task)
        finally:
            # Stop admission before draining the loop. A submission posted
            # after all_tasks() would otherwise leave its waiter stranded.
            with self._submission_lock:
                self._closing = True
                operations = tuple(self._operations)
            for operation in operations:
                operation.cancel()
            # Run callbacks accepted before admission closed, so their tasks
            # are included in the cancellation sweep.
            self._loop.run_until_complete(asyncio.sleep(0))
            tasks = asyncio.all_tasks(self._loop)
            for task in tasks:
                task.cancel()
            self._loop.run_until_complete(
                asyncio.gather(*tasks, return_exceptions=True)
            )
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.close()

    def _run(
        self, operation: Coroutine[Any, Any, _T], timeout: float | None = None
    ) -> _T:
        with self._submission_lock:
            if self._closing:
                operation.close()
                raise ConnectionError("WebSocket session is closed")
            try:
                future = asyncio.run_coroutine_threadsafe(operation, self._loop)
                self._operations.add(future)
            except RuntimeError as exc:
                operation.close()
                raise ConnectionError("WebSocket session is closed") from exc
        try:
            return future.result(timeout)
        except BaseException:
            future.cancel()
            raise
        finally:
            with self._submission_lock:
                self._operations.discard(future)

    def _send(self, payload: bytes) -> None:
        timeout = _remaining_timeout(_WRITE_TIMEOUT)
        self._run(self.connection.send(payload), timeout)

    def _receive(self) -> str | bytes:
        return self._run(self.connection.recv())

    def _close(self) -> None:
        with self._submission_lock:
            if self._closing:
                return
            self._closing = True
            operations = tuple(self._operations)
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._task.cancel)
        for operation in operations:
            operation.cancel()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=2 * _CLOSE_TIMEOUT)


class WebSocketInterface(StreamInterface):
    """Connect to a radio's PhoneAPI using binary WebSocket messages.

    A bare ws:// or wss:// endpoint uses /api/v1/ws. Secure endpoints use the
    system trust store unless the caller supplies an SSL context.
    """

    @_cancellable_init
    def __init__(
        self,
        url: str,
        debugOut: IO[str] | Callable[[str], Any] | None = None,
        *,
        connectNow: bool = True,
        noNodes: bool = False,
        timeout: float = 300.0,
        connectTimeout: float = _OPEN_TIMEOUT,
        tlsContext: ssl.SSLContext | None = None,
        cancelEvent: threading.Event | None = None,
    ) -> None:
        """Initialize the interface and optionally open the session and read config."""
        _validate_timeout(connectTimeout)
        self.url = _phone_api_url(url)
        if tlsContext is not None and not self.url.startswith("wss://"):
            raise ValueError("A TLS context requires a wss:// endpoint")
        self._tls_context = tlsContext
        self._open_timeout = connectTimeout
        self._session: _WebSocketSession | None = None
        self._provides_own_stream = True
        super().__init__(
            debugOut=debugOut,
            connectNow=connectNow,
            noNodes=noNodes,
            timeout=timeout,
            cancelEvent=cancelEvent,
        )

    def _ensure_stream_for_connect_locked(self, *, requires_stream: bool) -> None:
        """Open the WebSocket before the shared reader and config handshake."""
        self.failure = None
        try:
            self._session = _WebSocketSession(
                self.url, self._tls_context, _remaining_timeout(self._open_timeout)
            )
        except (OSError, TimeoutError, ValueError) as exc:
            raise self.StreamInterfaceError(
                f"Could not open the WebSocket PhoneAPI endpoint: {exc}"
            ) from exc

    def _close_stream_safely(self) -> None:
        """Close the active socket and wake its reader during shared teardown."""
        session, self._session = self._session, None
        if session is not None:
            session._close()

    def _send_to_radio_impl(self, toRadio: mesh_pb2.ToRadio) -> None:
        """Send one ToRadio message per binary WebSocket message."""
        session = self._session
        if _connection_fence_is_stale(self._connection_generation):
            return
        if session is None:
            raise self.StreamClosedError("WebSocket session is closed")
        payload = toRadio.SerializeToString()
        if len(payload) > MAX_TO_FROM_RADIO_SIZE:
            raise self.PayloadTooLargeError(
                payload_size=len(payload), max_size=MAX_TO_FROM_RADIO_SIZE
            )
        logger.debug(
            "Writing WebSocket ToRadio type=%s len=%d",
            toRadio.WhichOneof("payload_variant"),
            len(payload),
        )
        try:
            session._send(payload)
        except TimeoutError as exc:
            session._close()
            raise self.StreamClosedError("WebSocket write timed out") from exc
        except Exception as exc:
            raise self.StreamClosedError("Could not write to the WebSocket") from exc

    def _reader(self) -> None:
        """Dispatch complete FromRadio messages and retire the session on closure."""
        session = self._session
        if session is None:
            return
        try:
            while not self._wantExit:
                payload = session._receive()
                if not isinstance(payload, bytes) or not payload:
                    logger.debug("Ignoring empty or non-binary WebSocket message")
                    continue
                try:
                    self._handle_from_radio(payload)
                except DecodeError:
                    logger.debug("Ignoring malformed WebSocket FromRadio frame")
        except Exception as exc:  # pylint: disable=broad-exception-caught
            if not self._wantExit:
                if session.connection.close_code == _REPLACED_CLOSE_CODE:
                    detail = "WebSocket PhoneAPI session was replaced by another client"
                else:
                    detail = "WebSocket PhoneAPI session closed"
                self.failure = self.StreamClosedError(detail)
                logger.debug("%s (%s)", detail, type(exc).__name__)
                self.close()
        finally:
            self._last_disconnect_source = "websocket.reader_exit"
            self._disconnected()
