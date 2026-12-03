"""WebSocket PhoneAPI input channel for the interface proxy.

A radio's web listener delivers one whole ``FromRadio`` message per binary
WebSocket frame, so like BLE GATT this transport carries packet units and
needs no stream re-framing. Frames pass through byte-opaque: the channel
never parses, filters, or re-encodes protobuf content.
"""

from __future__ import annotations

import logging
import ssl
from typing import TYPE_CHECKING

from meshtastic.interface_proxy.wire import validate_payload
from meshtastic.stream_interface import MAX_TO_FROM_RADIO_SIZE
from meshtastic.websocket_interface import (
    _CLOSE_TIMEOUT,
    _OPEN_TIMEOUT,
    _REPLACED_CLOSE_CODE,
    _wire_logger,
)

if TYPE_CHECKING:
    from websockets.asyncio.client import ClientConnection
    from websockets.exceptions import InvalidStatus

_LOG = logging.getLogger(__name__)
_WS_MAX_QUEUE = 16
# Peer close codes that legitimately mean "session over". Everything else
# (1002 protocol error, 1009 message too big, 1011 internal error, ...) is a
# failure the bridge must report rather than pose as radio EOF.
_CLEAN_CLOSE_CODES = frozenset({1000, 1001, _REPLACED_CLOSE_CODE})
_MISSING_EXTRA_MESSAGE = (
    "WebSocket support requires the mtjk[websocket] extra "
    "(pip install 'mtjk[websocket]')"
)


def _upgrade_failure_message(exc: InvalidStatus) -> str:
    """Describe a rejected opening handshake without echoing its headers."""
    status = exc.response.status_code
    message = f"WebSocket upgrade rejected (HTTP {status})"
    if status in (404, 405):
        message += ". Check the web listener port and PhoneAPI route."
    elif 300 <= status < 400:
        message += ". Use the radio's direct WebSocket URL."
    return message


class WebSocketInputChannel:
    """One radio WebSocket session as a packet-unit ``PacketChannel``.

    The radio's WebSocket API serves one client per endpoint; when another
    client takes the slot the radio closes the session with code 4001 and
    this channel reports EOF without reconnecting, so a proxy never fights
    the replacing client for the slot.
    """

    def __init__(self, connection: ClientConnection) -> None:
        self._connection = connection
        # Marks a close initiated by this channel. A received close frame
        # makes the library echo one back, so a non-None ``exc.sent`` alone
        # cannot distinguish a local close from a peer-initiated handshake.
        self._closing = False

    @classmethod
    async def open(
        cls, url: str, *, tls_context: ssl.SSLContext | None = None
    ) -> WebSocketInputChannel:
        """Open one radio WebSocket session, refusing redirects and proxies."""
        # The TLS transport is installed through an optional extra.
        # pylint: disable=import-outside-toplevel
        try:
            from websockets.asyncio.client import connect
            from websockets.exceptions import InvalidStatus, WebSocketException
        except ImportError as exc:
            raise RuntimeError(_MISSING_EXTRA_MESSAGE) from exc

        if tls_context is not None and not url.startswith("wss://"):
            raise ValueError("A TLS context requires a wss:// endpoint")
        if tls_context is None and url.startswith("wss://"):
            # Certificate and hostname verification stay on by default.
            tls_context = ssl.create_default_context()

        class _DirectConnect(connect):  # pylint: disable=too-few-public-methods
            """Keep proxy traffic on the configured upstream endpoint."""

            def process_redirect(self, exc: Exception) -> Exception:
                """Return the exception unchanged so redirects are never followed."""
                return exc

        try:
            connection: ClientConnection = await _DirectConnect(
                url,
                ssl=tls_context if url.startswith("wss://") else None,
                open_timeout=_OPEN_TIMEOUT,
                close_timeout=_CLOSE_TIMEOUT,
                compression=None,
                proxy=None,
                max_size=MAX_TO_FROM_RADIO_SIZE,
                max_queue=_WS_MAX_QUEUE,
                # The library's DEBUG records include entire binary messages.
                logger=_wire_logger,
            )
        except InvalidStatus as exc:
            raise RuntimeError(_upgrade_failure_message(exc)) from exc
        except WebSocketException as exc:
            # Handshake exceptions can contain response headers or a URI.
            raise RuntimeError(
                f"WebSocket protocol failure ({type(exc).__name__})"
            ) from exc
        return cls(connection)

    async def recv(self) -> bytes | None:
        """Wait for one binary message, or None after a clean close.

        A text frame is a protocol error rather than a deliverable packet.
        A peer error close code, a library-detected protocol violation, or an
        abnormal transport drop raises instead of posing as radio EOF.
        """
        # The TLS transport is installed through an optional extra.
        # pylint: disable=import-outside-toplevel
        from websockets.exceptions import ConnectionClosed

        while True:
            try:
                message = await self._connection.recv()
            except ConnectionClosed as exc:
                # A close frame with an application code (for example the
                # radio's 4001 slot takeover) still surfaces as
                # ConnectionClosedError, so classify on the close frame
                # instead of the exception subclass.
                if self._closing:
                    # This channel closed the session while recv was pending.
                    return None
                if exc.rcvd is not None and exc.rcvd.code in _CLEAN_CLOSE_CODES:
                    if exc.rcvd.code == _REPLACED_CLOSE_CODE:
                        _LOG.debug(
                            "WebSocket upstream session was replaced by "
                            "another client"
                        )
                    return None
                raise RuntimeError("WebSocket upstream receive failed") from exc
            if isinstance(message, str):
                raise RuntimeError(
                    "WebSocket upstream sent a text frame; Meshtastic proxy "
                    "traffic is binary only"
                )
            if message:
                return message
            # Empty binary messages carry no packet; keep waiting like the
            # direct WebSocket transport's reader does.

    async def send(self, payload: bytes) -> None:
        """Send one complete ToRadio message as a single binary frame."""
        # The TLS transport is installed through an optional extra.
        # pylint: disable=import-outside-toplevel
        from websockets.exceptions import WebSocketException

        try:
            await self._connection.send(validate_payload(payload))
        except WebSocketException as exc:
            # A send racing a peer close surfaces as ConnectionClosed.
            raise RuntimeError("WebSocket upstream send failed") from exc

    async def close(self) -> None:
        """Close the session with the library's bounded close handshake."""
        self._closing = True
        await self._connection.close()


__all__ = ["WebSocketInputChannel"]
