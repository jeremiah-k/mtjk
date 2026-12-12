"""Reconnect socket-ownership regressions for TCPInterface.

These tests pin the reconnect state machine guarantees around socket
ownership: a reconnect attempt must never report success for a socket it no
longer owns, a waiting ``connect()`` must respect shutdown/fatal intent
immediately, an already-active socket keeps the historical silent-return
path in ``_connect_socket_if_needed()``, and stream decoding restarts on a
frame boundary when the reader adopts a replacement socket.
"""

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from ..stream_interface import START1, START2
from ..tcp_interface import TCPInterface

pytestmark = pytest.mark.unit


def _make_reconnect_test_interface() -> TCPInterface:
    """Build a TCPInterface without touching the network or reader thread."""
    with patch("socket.socket"):
        return TCPInterface(hostname="localhost", noProto=True, connectNow=False)


def _frame_script(payload: bytes) -> list[bytes]:
    """Return one-byte recv results for a single valid FromRadio frame."""
    frame = (
        bytes([START1, START2, (len(payload) >> 8) & 0xFF, len(payload) & 0xFF])
        + payload
    )
    return [frame[index : index + 1] for index in range(len(frame))]


def _scripted_socket(
    script: list[bytes],
    *,
    on_eof: Callable[[], None] | None = None,
    on_recv: Callable[[int], None] | None = None,
) -> MagicMock:
    """Build a fake socket whose recv returns the scripted items in order.

    Each script item is one recv result; the reader requests one byte at a
    time, so frame bytes are scripted individually. ``on_recv`` observes each
    one-based recv call number before the item is returned, letting tests
    install a replacement socket while a read is in flight. An exhausted
    script models a dead socket: recv returns b"" from then on.
    """
    remaining = list(script)
    recv_calls = 0

    def _recv(_length: int) -> bytes:
        nonlocal recv_calls
        recv_calls += 1
        if on_recv is not None:
            on_recv(recv_calls)
        if not remaining:
            if on_eof is not None:
                on_eof()
            return b""
        return remaining.pop(0)

    sock = MagicMock()
    sock.recv.side_effect = _recv
    return sock


@contextmanager
def _reader_patches(
    iface: TCPInterface, replacement_socket: MagicMock
) -> Iterator[None]:
    """Patch reconnect collaborators so a scripted reader never dials the network.

    The reconnect path adopts ``replacement_socket`` in place of the shared dial helper
    and post-reconnect configuration is skipped; reader idle backoff and reader
    teardown publication are no-ops so the reader runs synchronously.
    """

    def _adopt_replacement() -> MagicMock:
        iface.socket = replacement_socket
        return replacement_socket

    with (
        patch.object(iface, "_dial_and_adopt_socket", side_effect=_adopt_replacement),
        patch.object(iface, "_start_config"),
        patch.object(iface, "_disconnected"),
        patch("meshtastic.stream_interface.time.sleep", lambda _seconds: None),
    ):
        yield


def test_waiting_connect_raises_immediately_on_shutdown() -> None:
    """A connect() waiting on an in-flight reconnect fails fast on shutdown."""
    iface = _make_reconnect_test_interface()
    try:
        with iface._reconnect_attempt_lock:
            with iface._reconnect_lock:
                iface._reconnect_attempt_in_progress = True
                iface._wantExit = True

        with (
            patch(
                "meshtastic.tcp_interface.time.sleep",
                side_effect=AssertionError("must not poll during shutdown"),
            ),
            patch.object(iface, "myConnect") as mock_connect,
        ):
            with pytest.raises(ConnectionError, match="interface is shutting down"):
                iface._connect_socket_if_needed()
        mock_connect.assert_not_called()
    finally:
        iface.close()


def test_waiting_connect_raises_immediately_on_fatal_disconnect() -> None:
    """A connect() waiting on an in-flight reconnect fails fast after fatal."""
    iface = _make_reconnect_test_interface()
    try:
        with iface._reconnect_attempt_lock:
            with iface._reconnect_lock:
                iface._reconnect_attempt_in_progress = True
                iface._fatal_disconnect = True

        with (
            patch(
                "meshtastic.tcp_interface.time.sleep",
                side_effect=AssertionError("must not poll after fatal disconnect"),
            ),
            patch.object(iface, "myConnect") as mock_connect,
        ):
            with pytest.raises(
                ConnectionError, match="reconnect disabled after fatal disconnect"
            ):
                iface._connect_socket_if_needed()
        mock_connect.assert_not_called()
    finally:
        iface.close()


def test_active_socket_returns_silently_during_shutdown() -> None:
    """An active socket keeps the historical silent-return path during shutdown.

    The shutdown/fatal guard applies to opening a new socket, not to callers
    that already own a live one; StreamInterface.connect() coordinates with
    close() for that case.
    """
    iface = _make_reconnect_test_interface()
    try:
        active_socket = MagicMock()
        iface.socket = active_socket
        iface._wantExit = True

        with (
            patch(
                "meshtastic.tcp_interface.time.sleep",
                side_effect=AssertionError("must not poll with an active socket"),
            ),
            patch.object(iface, "myConnect") as mock_connect,
        ):
            iface._connect_socket_if_needed()
        mock_connect.assert_not_called()
        assert iface.socket is active_socket
    finally:
        iface.close()


def test_active_socket_returns_silently_after_fatal_disconnect() -> None:
    """An active socket returns silently instead of raising after fatal disconnect."""
    iface = _make_reconnect_test_interface()
    try:
        active_socket = MagicMock()
        iface.socket = active_socket
        iface._fatal_disconnect = True

        with (
            patch(
                "meshtastic.tcp_interface.time.sleep",
                side_effect=AssertionError("must not poll with an active socket"),
            ),
            patch.object(iface, "myConnect") as mock_connect,
        ):
            iface._connect_socket_if_needed()
        mock_connect.assert_not_called()
        assert iface.socket is active_socket
    finally:
        iface.close()


def test_close_during_config_cannot_report_success() -> None:
    """A close() that wins during _start_config() must not report reconnect success."""
    iface = _make_reconnect_test_interface()
    try:
        reconnect_socket = MagicMock()

        def _fake_dial() -> MagicMock:
            iface.socket = reconnect_socket
            return reconnect_socket

        def _fake_start_config() -> None:
            # Simulate close() winning while _start_config() runs: shutdown
            # intent is set and the socket is torn down.
            iface._wantExit = True
            iface.socket = None

        with (
            patch.object(iface, "_dial_and_adopt_socket", side_effect=_fake_dial),
            patch.object(iface, "_start_config", side_effect=_fake_start_config),
        ):
            assert iface._attempt_reconnect() is False
        assert iface._reconnect_attempts == 1
        assert iface._reconnect_attempt_in_progress is False
        assert iface.socket is None
    finally:
        iface.close()


def test_socket_replacement_during_config_cannot_report_success() -> None:
    """A socket handed over during _start_config() must not report success."""
    iface = _make_reconnect_test_interface()
    try:
        original_socket = MagicMock()
        replacement_socket = MagicMock()

        def _fake_dial() -> MagicMock:
            iface.socket = original_socket
            return original_socket

        def _fake_start_config() -> None:
            iface.socket = replacement_socket

        with (
            patch.object(iface, "_dial_and_adopt_socket", side_effect=_fake_dial),
            patch.object(iface, "_start_config", side_effect=_fake_start_config),
        ):
            assert iface._attempt_reconnect() is False
        assert iface.socket is replacement_socket
        assert iface._reconnect_attempts == 1
    finally:
        iface.close()


def test_fatal_transition_during_config_is_not_cleared() -> None:
    """A fatal transition during config must not be cleared by reconnect success."""
    iface = _make_reconnect_test_interface()
    try:
        reconnect_socket = MagicMock()

        def _fake_dial() -> MagicMock:
            iface.socket = reconnect_socket
            return reconnect_socket

        def _fake_start_config() -> None:
            iface._fatal_disconnect = True

        with (
            patch.object(iface, "_dial_and_adopt_socket", side_effect=_fake_dial),
            patch.object(iface, "_start_config", side_effect=_fake_start_config),
        ):
            assert iface._attempt_reconnect() is False
        assert iface._fatal_disconnect is True
        assert iface._reconnect_attempts == 1
    finally:
        iface.close()


def test_successful_reconnect_resets_retry_counter() -> None:
    """A reconnect that keeps socket ownership resets the retry counter."""
    iface = _make_reconnect_test_interface()
    try:
        reconnect_socket = MagicMock()

        def _fake_dial() -> MagicMock:
            iface.socket = reconnect_socket
            return reconnect_socket

        with (
            patch.object(iface, "_dial_and_adopt_socket", side_effect=_fake_dial),
            patch.object(iface, "_start_config") as mock_start_config,
        ):
            assert iface._attempt_reconnect() is True
        mock_start_config.assert_called_once()
        assert iface._reconnect_attempts == 0
        assert iface.socket is reconnect_socket
        assert iface._reconnect_attempt_in_progress is False
    finally:
        iface.close()


def test_failed_config_does_not_close_newer_socket_owner() -> None:
    iface = _make_reconnect_test_interface()
    adopted = MagicMock()
    successor = MagicMock()
    try:

        def adopt() -> MagicMock:
            iface.socket = adopted
            return adopted

        def fail_after_handoff() -> None:
            iface.socket = successor
            raise OSError("config failed")

        with (
            patch.object(iface, "_dial_and_adopt_socket", side_effect=adopt),
            patch.object(iface, "_start_config", side_effect=fail_after_handoff),
        ):
            assert iface._attempt_reconnect() is False
        adopted.close.assert_called()
        successor.close.assert_not_called()
        assert iface.socket is successor
    finally:
        iface.close()


def test_native_close_in_progress_cannot_report_success() -> None:
    iface = _make_reconnect_test_interface()
    adopted = MagicMock()
    config_entered = threading.Event()
    close_started = threading.Event()
    release_config = threading.Event()
    release_close = threading.Event()
    outcome: list[bool] = []
    try:

        def adopt() -> MagicMock:
            iface.socket = adopted
            return adopted

        def config() -> None:
            config_entered.set()
            assert release_config.wait(10.0)

        def slow_close(sock: object) -> None:
            assert sock is adopted
            close_started.set()
            assert release_close.wait(10.0)
            adopted.close()

        with (
            patch.object(iface, "_dial_and_adopt_socket", side_effect=adopt),
            patch.object(iface, "_start_config", side_effect=config),
            patch.object(iface, "_close_socket_handle", side_effect=slow_close),
        ):
            attempt = threading.Thread(
                target=lambda: outcome.append(iface._attempt_reconnect())
            )
            attempt.start()
            assert config_entered.wait(10.0)
            closer = threading.Thread(
                target=lambda: iface._close_socket_if_current(adopted)
            )
            closer.start()
            try:
                assert close_started.wait(10.0)
                # Native close has started, but still not completed: the socket
                # must already be invalidated for reconnect's success check.
                assert iface.socket is None
                release_config.set()
                attempt.join(10.0)
                assert not attempt.is_alive()
                assert outcome == [False]
            finally:
                release_config.set()
                release_close.set()
                closer.join(10.0)
        assert not closer.is_alive()
    finally:
        release_config.set()
        release_close.set()
        iface.close()


def test_connect_with_installed_socket_is_noop_even_during_shutdown_intent() -> None:
    iface = _make_reconnect_test_interface()
    try:
        current = MagicMock()
        iface.socket = current
        iface._wantExit = True
        iface._reconnect_attempt_in_progress = True
        with patch.object(iface, "myConnect") as connect:
            iface._connect_socket_if_needed()
            connect.assert_not_called()
        assert iface.socket is current
    finally:
        iface.close()


def test_frame_from_replacement_socket_survives_torn_predecessor() -> None:
    """A torn frame from a retired socket cannot consume the replacement's first frame.

    The retired socket delivers a header declaring a three-byte payload plus
    only one payload byte before EOF, and the replacement then delivers one
    complete frame. Exactly one dispatch must occur, of the valid frame only.
    """
    iface = _make_reconnect_test_interface()
    torn_socket = _scripted_socket(
        [bytes([START1]), bytes([START2]), b"\x00", b"\x03", b"\xaa"]
    )
    replacement_socket = _scripted_socket(
        _frame_script(b"Z"), on_eof=lambda: setattr(iface, "_wantExit", True)
    )
    iface.socket = torn_socket
    try:
        with _reader_patches(iface, replacement_socket):
            with patch.object(iface, "_handle_from_radio") as handle_from_radio:
                iface._reader()
        handle_from_radio.assert_called_once_with(b"Z")
    finally:
        iface.close()


def test_writer_detached_socket_discards_torn_frame_on_replacement() -> None:
    """A socket detached by a failed write cannot complete its torn frame.

    The writer failure path detaches the socket after it delivered a frame
    header with no payload bytes, and the reader reconnects from the missing
    socket. The replacement then delivers one complete frame; only that frame
    may dispatch.
    """
    iface = _make_reconnect_test_interface()
    torn_socket = _scripted_socket(
        [bytes([START1]), bytes([START2]), b"\x00", b"\x03"],
        on_eof=lambda: setattr(iface, "socket", None),
    )
    replacement_socket = _scripted_socket(
        _frame_script(b"Z"), on_eof=lambda: setattr(iface, "_wantExit", True)
    )
    iface.socket = torn_socket
    try:
        with _reader_patches(iface, replacement_socket):
            with patch.object(iface, "_handle_from_radio") as handle_from_radio:
                iface._reader()
        handle_from_radio.assert_called_once_with(b"Z")
    finally:
        iface.close()


def test_log_line_does_not_straddle_socket_replacement() -> None:
    """A partial device log line from a retired socket is not mixed with new bytes.

    The retired socket delivers 'Hel' without a newline and the replacement
    delivers 'lo' plus a complete frame. The log line accumulator must restart
    at the socket boundary so only 'lo' dispatches.
    """
    iface = _make_reconnect_test_interface()
    torn_socket = _scripted_socket([b"H", b"e", b"l"])
    replacement_socket = _scripted_socket(
        [b"l", b"o", b"\n"] + _frame_script(b"Z"),
        on_eof=lambda: setattr(iface, "_wantExit", True),
    )
    iface.socket = torn_socket
    try:
        with _reader_patches(iface, replacement_socket):
            with (
                patch.object(iface, "_handle_log_line") as handle_log_line,
                patch.object(iface, "_handle_from_radio") as handle_from_radio,
            ):
                iface._reader()
        handle_log_line.assert_called_once_with("lo")
        handle_from_radio.assert_called_once_with(b"Z")
    finally:
        iface.close()


def test_stale_read_result_from_retired_socket_is_discarded() -> None:
    """Bytes returned by a socket retired mid-read neither reach the reader nor reset backoff.

    The retired socket's recv completes successfully after a replacement was
    installed. The result must be reported as no data, and the replacement's
    reconnect retry counter and fatal flag must stay untouched.
    """
    iface = _make_reconnect_test_interface()
    replacement_socket = MagicMock()

    def _replace_on_first_call(call: int) -> None:
        if call == 1:
            iface.socket = replacement_socket

    stale_socket = _scripted_socket([b"\x01"], on_recv=_replace_on_first_call)
    iface.socket = stale_socket
    iface._reconnect_attempts = 5
    iface._fatal_disconnect = True
    try:
        assert iface._read_bytes(1) == b""
        assert iface.socket is replacement_socket
        assert iface._reconnect_attempts == 5
        assert iface._fatal_disconnect is True
    finally:
        iface.close()


def test_stale_bytes_from_retired_socket_never_complete_a_frame() -> None:
    """A stale recv result must not feed pending decoder state.

    The retired socket delivers a frame header, then its next read completes
    with a payload byte after the replacement was installed. That stale byte
    must be discarded; the replacement's own frame is the only dispatch.
    """
    iface = _make_reconnect_test_interface()
    replacement_socket = _scripted_socket(
        _frame_script(b"Z"), on_eof=lambda: setattr(iface, "_wantExit", True)
    )

    def _replace_socket_mid_read(call: int) -> None:
        if call == 5:
            iface.socket = replacement_socket

    stale_socket = _scripted_socket(
        [bytes([START1]), bytes([START2]), b"\x00", b"\x03", b"\xaa"],
        on_recv=_replace_socket_mid_read,
    )
    iface.socket = stale_socket
    try:
        with _reader_patches(iface, replacement_socket):
            with patch.object(iface, "_handle_from_radio") as handle_from_radio:
                iface._reader()
        handle_from_radio.assert_called_once_with(b"Z")
    finally:
        iface.close()


@pytest.mark.parametrize("contender", ["close", "reader_eof"])
def test_close_preserves_disconnect_write(contender: str) -> None:
    """Only the close owner may retire a socket while disconnect is pending."""
    import socket

    from ..mesh_interface import MeshInterface
    from ..protobuf import mesh_pb2

    iface = _make_reconnect_test_interface()
    local, peer = socket.socketpair()
    iface.socket = local
    iface.noProto = False
    peer.settimeout(5)
    original_send = MeshInterface._send_disconnect

    def send_after_competing_close(self: MeshInterface) -> None:
        # Reentrant close and a reader observing a peer half-close are both
        # legitimate while the owner prepares its final protocol write.
        if contender == "close":
            iface.close()
            assert iface.socket is local
            peer.shutdown(socket.SHUT_WR)
        else:
            peer.shutdown(socket.SHUT_WR)
            assert iface._read_bytes(1) == b""
            assert iface.socket is local
        original_send(self)

    try:
        with patch.object(
            MeshInterface, "_send_disconnect", send_after_competing_close
        ):
            iface.close()
        received = bytearray()
        while chunk := peer.recv(64):
            received.extend(chunk)
        payload = mesh_pb2.ToRadio(disconnect=True).SerializeToString()
        assert received == bytes([START1, START2, 0, len(payload)]) + payload
        assert iface.socket is None
        assert not iface._stream_close_in_progress
    finally:
        iface.close()
        local.close()
        peer.close()


def test_close_gate_covers_native_teardown_and_reader_join() -> None:
    """A competing close cannot run teardown after the owner enters native close."""
    iface = _make_reconnect_test_interface()
    sock = MagicMock()
    iface.socket = sock
    observations: list[bool] = []

    def join_reader() -> None:
        observations.append(iface._stream_close_in_progress)
        if len(observations) == 1:
            iface.close()

    try:
        with (
            patch.object(iface, "_drain_closing_socket"),
            patch.object(iface, "_join_reader_thread", side_effect=join_reader),
        ):
            iface.close()
        assert observations == [True]
        sock.close.assert_called_once()
        assert iface.socket is None
        assert not iface._stream_close_in_progress
    finally:
        iface.close()
