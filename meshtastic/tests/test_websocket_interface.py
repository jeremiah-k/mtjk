"""PhoneAPI exchange with a local WebSocket peer."""

from __future__ import annotations

import queue
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path

import pytest

from meshtastic.cancellation import ConnectionCancelledError
from meshtastic.protobuf import channel_pb2, mesh_pb2
from meshtastic.websocket_interface import (
    WebSocketInterface,
    _phone_api_url,
    _WebSocketSession,
)

pytest.importorskip("websockets")

from websockets.http11 import Request, Response  # noqa: E402
from websockets.sync.server import ServerConnection, serve  # noqa: E402

pytestmark = pytest.mark.unit
_TIMEOUT = 3.0


@contextmanager
def _server(
    handler: Callable[[ServerConnection], None],
    *,
    tls: ssl.SSLContext | None = None,
    process_request: (
        Callable[[ServerConnection, Request], Response | None] | None
    ) = None,
) -> Iterator[str]:
    try:
        listener = socket.create_server(("127.0.0.1", 0))
    except PermissionError:
        pytest.skip("Loopback sockets are unavailable")
    port = listener.getsockname()[1]
    with (
        listener,
        serve(
            handler,
            sock=listener,
            ssl=tls,
            process_request=process_request,
            ping_interval=None,
        ) as server,
    ):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            scheme = "ws" if tls is None else "wss"
            yield f"{scheme}://127.0.0.1:{port}"
        finally:
            server.shutdown()
            thread.join(_TIMEOUT)


def _receive_protobuf(connection: ServerConnection) -> mesh_pb2.ToRadio:
    payload = connection.recv(timeout=_TIMEOUT)
    assert isinstance(payload, bytes)
    return mesh_pb2.ToRadio.FromString(payload)


def _bootstrap_radio(connection: ServerConnection) -> None:
    request = _receive_protobuf(connection)
    assert request.WhichOneof("payload_variant") == "want_config_id"
    assert connection.request is not None
    assert connection.request.path == "/api/v1/ws"
    metadata = mesh_pb2.FromRadio()
    metadata.metadata.firmware_version = "2.8.3"
    config = mesh_pb2.FromRadio()
    config.config.lora.SetInParent()
    for reply in (
        mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=42)),
        metadata,
        mesh_pb2.FromRadio(node_info=mesh_pb2.NodeInfo(num=42)),
        config,
        mesh_pb2.FromRadio(
            channel=channel_pb2.Channel(role=channel_pb2.Channel.PRIMARY)
        ),
        mesh_pb2.FromRadio(config_complete_id=request.want_config_id),
    ):
        connection.send(reply.SerializeToString())


def test_websocket_connect_transmits_and_receives_binary_phone_api() -> None:
    """Config and text use native WebSocket messages and the usual mesh state."""
    sent: queue.Queue[mesh_pb2.ToRadio] = queue.Queue()

    def handle(connection: ServerConnection) -> None:
        _bootstrap_radio(connection)
        while True:
            reply = _receive_protobuf(connection)
            if reply.WhichOneof("payload_variant") == "disconnect":
                return
            if reply.HasField("packet"):
                sent.put(reply)

    with _server(handle) as url, WebSocketInterface(url, timeout=_TIMEOUT) as iface:
        assert iface.isConnected.is_set()
        assert iface.myInfo is not None and iface.myInfo.my_node_num == 42
        assert iface.metadata is not None and iface.metadata.firmware_version == "2.8.3"
        iface.sendText("hello")
        assert sent.get(timeout=_TIMEOUT).packet.decoded.payload == b"hello"


def _wait_for_disconnect(connection: ServerConnection) -> None:
    _bootstrap_radio(connection)
    while _receive_protobuf(connection).WhichOneof("payload_variant") != "disconnect":
        pass


def test_cli_connects_to_websocket_for_node_info(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from meshtastic.__main__ import main

    with _server(_wait_for_disconnect) as url:
        monkeypatch.setattr(
            sys,
            "argv",
            ["mtjk", "--websocket", url, "--info", "--timeout", str(_TIMEOUT)],
        )
        main()
    assert "2.8.3" in capsys.readouterr().out


def test_websocket_reports_missing_upgrade_route() -> None:
    def reject(connection: ServerConnection, _request: Request) -> Response:
        return connection.respond(HTTPStatus.NOT_FOUND, "No endpoint")

    with (
        _server(_wait_for_disconnect, process_request=reject) as url,
        pytest.raises(WebSocketInterface.StreamInterfaceError, match="HTTP 404"),
    ):
        WebSocketInterface(url)


def test_websocket_tls_verifies_certificate_and_accepts_a_local_ca(
    tmp_path: Path,
) -> None:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("OpenSSL CLI is unavailable")
    certificate = tmp_path / "ca.pem"
    key = tmp_path / "test-key.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-nodes",
            "-newkey",
            "rsa:2048",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ],
        check=True,
        capture_output=True,
        timeout=_TIMEOUT,
    )
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(certificate, key)
    trusted = ssl.create_default_context(cafile=str(certificate))

    with _server(_wait_for_disconnect, tls=server_tls) as url:
        with pytest.raises(
            WebSocketInterface.StreamInterfaceError, match="CERTIFICATE_VERIFY_FAILED"
        ):
            WebSocketInterface(url)
        with WebSocketInterface(url, tlsContext=trusted, timeout=_TIMEOUT) as iface:
            assert iface.isConnected.is_set()


def test_websocket_replacement_disconnects_without_reclaiming_the_slot() -> None:
    """The close reason is actionable and the client does not reconnect itself."""
    release = threading.Event()
    sessions: list[None] = []

    def handle(connection: ServerConnection) -> None:
        sessions.append(None)
        _bootstrap_radio(connection)
        assert release.wait(_TIMEOUT)
        connection.close(4001)

    with _server(handle) as url:
        iface = WebSocketInterface(url, timeout=_TIMEOUT)
        with iface:
            release.set()
            iface._rxThread.join(_TIMEOUT)
            assert not iface.isConnected.is_set()
            assert "replaced by another client" in str(iface.failure)
            assert len(sessions) == 1


def test_connect_cancellation_interrupts_websocket_upgrade() -> None:
    """An unresponsive HTTP peer cannot hold a cancelled constructor."""
    try:
        listener = socket.create_server(("127.0.0.1", 0))
    except PermissionError:
        pytest.skip("Loopback sockets are unavailable")
    cancel = threading.Event()
    with listener, ThreadPoolExecutor(max_workers=1) as worker:
        listener.settimeout(_TIMEOUT)
        url = f"ws://127.0.0.1:{listener.getsockname()[1]}"
        future = worker.submit(WebSocketInterface, url, cancelEvent=cancel)
        peer, _ = listener.accept()
        with peer:
            cancel.set()
            with pytest.raises(ConnectionCancelledError):
                future.result(timeout=_TIMEOUT)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("wss://radio.example", "wss://radio.example/api/v1/ws"),
        ("ws://[::1]:9080/", "ws://[::1]:9080/api/v1/ws"),
        ("wss://radio.example/custom", "wss://radio.example/custom"),
    ],
)
def test_websocket_url_normalization(source: str, expected: str) -> None:
    assert _phone_api_url(source) == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://radio.example",
        "ws:///no-host",
        "ws://user:password@radio.example",
        "ws://radio.example:0",
        "ws://radio.example:bad",
        "ws://radio.example/?query=value",
    ],
)
def test_websocket_rejects_unsupported_url_forms(url: str) -> None:
    with pytest.raises(ValueError, match="ws://|WebSocket host or port"):
        _phone_api_url(url)


def test_session_close_releases_a_blocked_receive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from concurrent.futures import CancelledError
    from typing import Any

    submitted = threading.Event()
    original = asyncio.run_coroutine_threadsafe

    def submit(operation: Any, loop: asyncio.AbstractEventLoop) -> Any:
        result = original(operation, loop)
        submitted.set()
        return result

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", submit)

    peer_ready = threading.Event()

    def hold_open(connection: ServerConnection) -> None:
        peer_ready.set()
        for _message in connection:
            pass

    with _server(hold_open) as url, ThreadPoolExecutor(max_workers=1) as worker:
        session = _WebSocketSession(_phone_api_url(url), None, _TIMEOUT)
        try:
            assert peer_ready.wait(_TIMEOUT)
            future = worker.submit(session._receive)
            assert submitted.wait(_TIMEOUT)
            session._close()
            with pytest.raises((CancelledError, ConnectionError)):
                future.result(timeout=_TIMEOUT)
            assert not session._thread.is_alive()
        finally:
            session._close()


def test_session_thread_start_failure_closes_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    loop = asyncio.new_event_loop()
    monkeypatch.setattr(asyncio, "new_event_loop", lambda: loop)

    def fail_start(_thread: threading.Thread) -> None:
        raise RuntimeError("thread startup failed")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="thread startup failed"):
        _WebSocketSession("ws://127.0.0.1:1/api/v1/ws", None, _TIMEOUT)
    assert loop.is_closed()


def test_websocket_rejects_redirects_to_another_endpoint() -> None:
    redirected = threading.Event()

    def receive_redirected_connection(_connection: ServerConnection) -> None:
        redirected.set()

    with _server(receive_redirected_connection) as destination:

        def redirect(connection: ServerConnection, _request: Request) -> Response:
            response = connection.respond(HTTPStatus.TEMPORARY_REDIRECT, "Redirect")
            response.headers["Location"] = _phone_api_url(destination)
            return response

        with (
            _server(_wait_for_disconnect, process_request=redirect) as url,
            pytest.raises(WebSocketInterface.StreamInterfaceError, match="HTTP 307"),
        ):
            WebSocketInterface(url, connectTimeout=_TIMEOUT)
    assert not redirected.is_set()
