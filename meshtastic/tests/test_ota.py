"""Meshtastic unit tests for ota.py."""

import hashlib
import logging
import os
import socket
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from meshtastic.ota import (
    FILE_HASH_READ_CHUNK_SIZE_BYTES,
    OTA_CHUNK_SIZE_BYTES,
    OTA_MAX_RESPONSE_LINE_BYTES,
    OTA_SOCKET_TIMEOUT_SECONDS,
    ESP32WiFiOTA,
    OTAError,
    OTATransportError,
)


@pytest.fixture
def firmware_file_factory(tmp_path: Path) -> Callable[..., str]:
    """Provide a helper that writes firmware bytes to a test-local file path."""
    counter = 0

    def _create_firmware_file(payload: bytes = b"fake firmware data") -> str:
        nonlocal counter
        firmware_path = tmp_path / f"firmware-{counter}.bin"
        counter += 1
        firmware_path.write_bytes(payload)
        return str(firmware_path)

    return _create_firmware_file


class _FakeOTAClock:
    """Deterministic monotonic clock for OTA phase-budget tests."""

    def __init__(self) -> None:
        """Start the fake clock at zero."""
        self.now = 0.0

    def advance(self, delta: float) -> None:
        """Advance the fake clock by ``delta`` seconds."""
        self.now += delta

    def __call__(self) -> float:
        """Return the fake clock reading."""
        return self.now


class _DelayedOTAResponse:
    """Scripted read that blocks before yielding, modeling device silence.

    The block is compared against the timeout most recently set on the
    socket double: a block longer than that timeout raises ``socket.timeout``
    after consuming the timeout as fake time, a block within it consumes the
    block duration and yields the payload.
    """

    def __init__(self, blocked_seconds: float, payload: bytes = b"x") -> None:
        """Script the block duration and the payload yielded on success."""
        self.blocked_seconds = blocked_seconds
        self.payload = payload


class _ScriptedOTASocket:
    """Socket double serving scripted recv chunks and advancing a fake clock.

    Each ``recv`` call pops the next scripted chunk and then advances the
    shared fake clock, so response phases consume budget deterministically
    without any real waiting. A scripted entry may be an exception instance,
    which the read raises to model a socket-level fault, or a
    ``_DelayedOTAResponse`` modeling a read that blocks against the timeout
    currently set on the double.
    """

    def __init__(
        self,
        chunks: Sequence[bytes | Exception | _DelayedOTAResponse],
        clock: _FakeOTAClock,
        *,
        advance_per_read: float = 0.0,
    ) -> None:
        """Script the recv chunks and the per-read clock advance."""
        self._chunks: list[bytes | Exception | _DelayedOTAResponse] = list(chunks)
        self._clock = clock
        self._advance_per_read = advance_per_read
        self.sent: list[bytes] = []
        self.settimeout_calls: list[float] = []
        self.closed = False

    def sendall(self, data: bytes) -> None:
        """Record one sent payload."""
        self.sent.append(bytes(data))

    def settimeout(self, value: float) -> None:
        """Record one timeout change for clamp and restore assertions."""
        self.settimeout_calls.append(value)

    def _current_timeout(self) -> float | None:
        """Return the timeout most recently set on the double."""
        return self.settimeout_calls[-1] if self.settimeout_calls else None

    def recv(self, _bufsize: int) -> bytes:
        """Serve the next scripted chunk after advancing the fake clock."""
        if not self._chunks:
            raise AssertionError("recv script exhausted before the phase ended")
        chunk = self._chunks.pop(0)
        if isinstance(chunk, Exception):
            self._clock.advance(self._advance_per_read)
            raise chunk
        if isinstance(chunk, _DelayedOTAResponse):
            delay, payload = chunk.blocked_seconds, chunk.payload
        else:
            delay, payload = self._advance_per_read, chunk
        current_timeout = self._current_timeout()
        if current_timeout is not None and delay > current_timeout:
            self._clock.advance(current_timeout)
            raise socket.timeout()
        self._clock.advance(delay)
        return payload

    def close(self) -> None:
        """Record the socket release."""
        self.closed = True


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_hash_bytes_matches_known_digest_for_short_image(
    firmware_file_factory: Callable[..., str],
) -> None:
    """HashBytes returns the known SHA-256 digest of the cached image."""
    payload = b"Hello, World!"
    ota = ESP32WiFiOTA(firmware_file_factory(payload), "192.168.1.1")
    assert ota.hashBytes() == hashlib.sha256(payload).digest()


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_hash_hex_matches_known_digest_for_exact_block_image(
    firmware_file_factory: Callable[..., str],
) -> None:
    """HashHex returns the known digest for an image of exactly one read block."""
    payload = b"A" * FILE_HASH_READ_CHUNK_SIZE_BYTES
    ota = ESP32WiFiOTA(firmware_file_factory(payload), "192.168.1.1")
    assert ota.hashHex() == hashlib.sha256(payload).hexdigest()


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_hash_matches_known_digest_for_multiblock_image(
    firmware_file_factory: Callable[..., str],
) -> None:
    """Both digest spellings match the known hash for a multi-read-block image."""
    payload = b"B" * (FILE_HASH_READ_CHUNK_SIZE_BYTES * 2 + 17)
    ota = ESP32WiFiOTA(firmware_file_factory(payload), "192.168.1.1")
    assert ota.hashBytes() == hashlib.sha256(payload).digest()
    assert ota.hashHex() == hashlib.sha256(payload).hexdigest()
    assert len(ota.hashBytes()) == 32
    assert len(ota.hashHex()) == 64


@pytest.mark.unit
def test_esp32_wifi_ota_init_file_not_found() -> None:
    """Test ESP32WiFiOTA raises OTAError for non-existent file."""
    with pytest.raises(OTAError, match="does not exist"):
        ESP32WiFiOTA("/nonexistent/firmware.bin", "192.168.1.1")


@pytest.mark.unit
def test_esp32_wifi_ota_init_success() -> None:
    """Test ESP32WiFiOTA initializes correctly with valid file."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"fake firmware data")
        temp_file = f.name

    try:
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1", 3232)
        assert ota._filename == temp_file
        assert ota._hostname == "192.168.1.1"
        assert ota._port == 3232
        assert ota._size == len(b"fake firmware data")
        assert ota._socket is None
        # Verify hash is calculated
        assert ota._file_hash is not None
        assert len(ota.hash_hex()) == 64  # SHA256 hex is 64 chars
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
def test_esp32_wifi_ota_init_default_port() -> None:
    """Test ESP32WiFiOTA uses default port 3232."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"fake firmware data")
        temp_file = f.name

    try:
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")
        assert ota._port == 3232
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_init_parses_host_port_destination(
    firmware_file_factory: Callable[..., str],
) -> None:
    """ESP32WiFiOTA should normalize HOST:PORT destinations via shared parser."""
    ota = ESP32WiFiOTA(firmware_file_factory(), "192.168.1.1:4545")
    assert ota._hostname == "192.168.1.1"
    assert ota._port == 4545


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_init_rejects_invalid_destination(
    firmware_file_factory: Callable[..., str],
) -> None:
    """ESP32WiFiOTA should raise OTAError for malformed OTA destination values."""
    with pytest.raises(OTAError, match="Invalid OTA destination"):
        ESP32WiFiOTA(firmware_file_factory(), "[]:3232")


@pytest.mark.unit
def test_esp32_wifi_ota_hash_bytes() -> None:
    """Test hash_bytes returns correct bytes."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        test_data = b"firmware data"
        f.write(test_data)
        temp_file = f.name

    try:
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")
        hash_bytes = ota.hash_bytes()
        expected_bytes = hashlib.sha256(test_data).digest()
        assert hash_bytes == expected_bytes
        assert len(hash_bytes) == 32  # SHA256 is 32 bytes
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
def test_esp32_wifi_ota_hash_hex() -> None:
    """Test hash_hex returns correct hex string."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        test_data = b"firmware data"
        f.write(test_data)
        temp_file = f.name

    try:
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")
        hash_hex = ota.hash_hex()
        expected_hex = hashlib.sha256(test_data).hexdigest()
        assert hash_hex == expected_hex
        assert len(hash_hex) == 64  # SHA256 hex is 64 chars
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
def test_esp32_wifi_ota_read_line_not_connected() -> None:
    """Test _read_line raises ConnectionError when not connected."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"firmware")
        temp_file = f.name

    try:
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")
        with pytest.raises(ConnectionError, match="Socket not connected"):
            ota._read_line()
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
def test_esp32_wifi_ota_read_line_connection_closed() -> None:
    """Test _read_line raises ConnectionError when connection closed."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"firmware")
        temp_file = f.name

    try:
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")
        mock_socket = MagicMock()
        # Simulate connection closed
        mock_socket.recv.return_value = b""
        ota._socket = mock_socket

        with pytest.raises(ConnectionError, match="Connection closed"):
            ota._read_line()
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
def test_esp32_wifi_ota_read_line_success() -> None:
    """Test _read_line successfully reads a line."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"firmware")
        temp_file = f.name

    try:
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")
        mock_socket = MagicMock()
        # Simulate receiving "OK\n"
        mock_socket.recv.side_effect = [b"O", b"K", b"\n"]
        ota._socket = mock_socket

        result = ota._read_line()
        assert result == "OK"
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_success(mock_socket_class: MagicMock) -> None:
    """Test update() with successful OTA."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        test_data = b"A" * 1024  # 1KB of data
        f.write(test_data)
        temp_file = f.name

    try:
        # Setup mock socket
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket

        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")

        # Mock _read_line to return appropriate responses
        # First call: ERASING, Second call: OK (ready), Third call: OK (complete)
        with patch.object(ota, "_read_line") as mock_read_line:
            mock_read_line.side_effect = [
                "ERASING",  # Device is erasing flash
                "OK",  # Device ready for firmware
                "OK",  # Device finished successfully
            ]

            ota.update()

            # Verify socket connection was created.
            mock_socket_class.assert_called_once_with(("192.168.1.1", 3232), timeout=15)

            # Verify start command was sent
            start_cmd = f"OTA {len(test_data)} {ota.hash_hex()}\n".encode("utf-8")
            mock_socket.sendall.assert_any_call(start_cmd)

            # Verify firmware was sent (at least one chunk)
            assert mock_socket.sendall.call_count >= 2

            # Verify socket was closed
            mock_socket.close.assert_called_once()

    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_uses_frozen_snapshot_when_source_changes(
    mock_socket_class: MagicMock,
) -> None:
    """update() should upload constructor snapshot bytes even if source file changes."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        original_data = b"A" * 32
        f.write(original_data)
        temp_file = f.name

    try:
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")
        assert ota._size == len(original_data)
        assert ota.hash_hex() == hashlib.sha256(original_data).hexdigest()
        assert ota.hashBytes() == hashlib.sha256(original_data).digest()
        replacement_data = b"B" * ota._size
        with open(temp_file, "wb") as fw:
            fw.write(replacement_data)

        with patch.object(ota, "_read_line") as mock_read_line:
            mock_read_line.side_effect = ["OK", "OK"]
            ota.update()

        start_cmd = f"OTA {len(original_data)} {ota.hash_hex()}\n".encode("utf-8")
        assert mock_socket.sendall.call_args_list[0].args[0] == start_cmd
        assert mock_socket.sendall.call_args_list[1].args[0] == original_data
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_succeeds_when_source_file_truncated_after_init(
    mock_socket_class: MagicMock,
) -> None:
    """update() should still use the frozen snapshot when source file is truncated."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        original_data = b"A" * 32
        f.write(original_data)
        temp_file = f.name

    try:
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")
        with open(temp_file, "wb") as fw:
            fw.write(b"")

        with patch.object(ota, "_read_line") as mock_read_line:
            mock_read_line.side_effect = ["OK", "OK"]
            ota.update()

        mock_socket_class.assert_called_once()
        start_cmd = f"OTA {len(original_data)} {ota.hash_hex()}\n".encode("utf-8")
        assert mock_socket.sendall.call_args_list[0].args[0] == start_cmd
        assert mock_socket.sendall.call_args_list[1].args[0] == original_data
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_succeeds_when_source_file_removed_after_init(
    mock_socket_class: MagicMock,
) -> None:
    """update() should still upload the frozen snapshot when source file is removed."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        original_data = b"A" * 32
        f.write(original_data)
        temp_file = f.name

    try:
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")
        os.unlink(temp_file)

        with patch.object(ota, "_read_line") as mock_read_line:
            mock_read_line.side_effect = ["OK", "OK"]
            ota.update()

        mock_socket_class.assert_called_once()
        start_cmd = f"OTA {len(original_data)} {ota.hash_hex()}\n".encode("utf-8")
        assert mock_socket.sendall.call_args_list[0].args[0] == start_cmd
        assert mock_socket.sendall.call_args_list[1].args[0] == original_data
    finally:
        if os.path.exists(temp_file):
            os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_logs_progress_without_callback(
    mock_socket_class: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test update() logs coarse progress when no progress callback is provided."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        test_data = b"A" * (OTA_CHUNK_SIZE_BYTES * 10)
        f.write(test_data)
        temp_file = f.name

    try:
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket

        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")

        with (
            patch.object(ota, "_read_line") as mock_read_line,
            patch("meshtastic.ota.OTA_PROGRESS_LOG_PERCENT_STEP", 50.0),
        ):
            mock_read_line.side_effect = [
                "OK",  # Device ready
                "OK",  # Device finished
            ]

            with caplog.at_level(logging.INFO):
                ota.update()
                progress_messages = [
                    record.message
                    for record in caplog.records
                    if "OTA progress:" in record.message
                ]
                total_bytes = len(test_data)
                half_bytes = min(OTA_CHUNK_SIZE_BYTES * 5, total_bytes)
                assert progress_messages == [
                    f"OTA progress: 50.0% ({half_bytes}/{total_bytes} bytes)",
                    f"OTA progress: 100.0% ({total_bytes}/{total_bytes} bytes)",
                ]
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_rejects_non_positive_progress_step(
    mock_socket_class: MagicMock,
) -> None:
    """update() should fail fast when OTA progress step is misconfigured."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"A" * 1024)
        temp_file = f.name

    try:
        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")
        with patch("meshtastic.ota.OTA_PROGRESS_LOG_PERCENT_STEP", 0.0):
            with pytest.raises(
                ValueError, match="OTA_PROGRESS_LOG_PERCENT_STEP must be > 0"
            ):
                ota.update()
        mock_socket_class.assert_not_called()
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
def test_esp32_wifi_ota_init_rejects_empty_firmware() -> None:
    """Constructor should fail fast for zero-byte firmware before OTA mode begins."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        temp_file = f.name

    try:
        with pytest.raises(OTAError, match="is empty"):
            ESP32WiFiOTA(temp_file, "192.168.1.1")
    finally:
        os.unlink(temp_file)


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_init_rejects_unreadable_firmware(
    firmware_file_factory: Callable[..., str],
) -> None:
    """Constructor should fail fast when the firmware file cannot be read."""
    firmware_path = firmware_file_factory(b"firmware")
    with (
        patch("builtins.open", side_effect=PermissionError(13, "Permission denied")),
        pytest.raises(OTAError, match="Unable to read firmware file"),
    ):
        ESP32WiFiOTA(firmware_path, "192.168.1.1")


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_with_progress_callback(
    mock_socket_class: MagicMock,
) -> None:
    """Test update() with progress callback."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        test_data = b"A" * 1024  # 1KB of data
        f.write(test_data)
        temp_file = f.name

    try:
        # Setup mock socket
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket

        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")

        # Track progress callback calls
        progress_calls = []

        def progress_callback(sent: int, total: int) -> None:
            progress_calls.append((sent, total))

        # Mock _read_line
        with patch.object(ota, "_read_line") as mock_read_line:
            mock_read_line.side_effect = [
                "OK",  # Device ready
                "OK",  # Device finished
            ]

            ota.update(progress_callback=progress_callback)

            # Verify progress callback was called
            assert len(progress_calls) > 0
            # First call should show some progress
            assert progress_calls[0][0] > 0
            # Total should be the firmware size
            assert progress_calls[0][1] == len(test_data)
            # Last call should show all bytes sent
            assert progress_calls[-1][0] == len(test_data)

    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_device_error_on_start(
    mock_socket_class: MagicMock,
) -> None:
    """Test update() raises OTAError when device reports error during start."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"firmware")
        temp_file = f.name

    try:
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket

        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")

        with patch.object(ota, "_read_line") as mock_read_line:
            mock_read_line.return_value = "ERR BAD_HASH"

            with pytest.raises(OTAError, match="Device reported error"):
                ota.update()

    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_device_error_on_finish(
    mock_socket_class: MagicMock,
) -> None:
    """Test update() raises OTAError when device reports error after firmware sent."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"firmware")
        temp_file = f.name

    try:
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket

        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")

        with patch.object(ota, "_read_line") as mock_read_line:
            mock_read_line.side_effect = [
                "OK",  # Device ready
                "ERR FLASH_ERR",  # Error after firmware sent
            ]

            with pytest.raises(OTAError, match="OTA update failed"):
                ota.update()

    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_socket_cleanup_on_error(
    mock_socket_class: MagicMock,
) -> None:
    """Test that socket is properly cleaned up on error."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"firmware")
        temp_file = f.name

    try:
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket

        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")

        # Simulate transport error during send after connection creation.
        mock_socket.sendall.side_effect = ConnectionRefusedError("Connection refused")

        with pytest.raises(
            OTATransportError,
            match=r"OTA transport to 192\.168\.1\.1:3232 failed",
        ):
            ota.update()

        # Verify socket was closed even on error
        mock_socket.close.assert_called_once()
        assert ota._socket is None

    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_transport_error_includes_stage(
    mock_socket_class: MagicMock,
    firmware_file_factory: Callable[..., str],
) -> None:
    """OTATransportError should include transport stage context for connection failures."""
    mock_socket_class.side_effect = OSError("network unreachable")
    ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
    with pytest.raises(
        OTATransportError,
        match=r"failed during connect: network unreachable",
    ):
        ota.update()


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_transport_error_includes_send_stage(
    mock_socket_class: MagicMock,
    firmware_file_factory: Callable[..., str],
) -> None:
    """OTATransportError should include non-connect stage context for send failures."""
    mock_socket = MagicMock()
    mock_socket.sendall.side_effect = OSError("network unreachable")
    mock_socket_class.return_value = mock_socket

    ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
    with pytest.raises(
        OTATransportError,
        match=r"failed during send OTA start command: network unreachable",
    ):
        ota.update()
    mock_socket.close.assert_called_once()


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_slow_partial_line_stays_within_phase_budget(
    firmware_file_factory: Callable[..., str],
) -> None:
    """Bytes that keep arriving cannot extend the ready phase past its budget."""
    clock = _FakeOTAClock()
    socket_double = _ScriptedOTASocket(
        [b"O", b"K", b"\n"],
        clock,
        advance_per_read=13.0,
    )

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
        patch("meshtastic.ota.OTA_READY_PHASE_TIMEOUT_SECONDS", 25.0),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        with pytest.raises(
            OTAError, match="did not finish.*within 25.0 seconds"
        ) as exc_info:
            ota.update()

    assert not isinstance(exc_info.value, OTATransportError)
    assert socket_double.closed
    # Each blocking read was clamped to the remaining phase budget.
    assert socket_double.settimeout_calls == [
        OTA_SOCKET_TIMEOUT_SECONDS,
        12.0,
    ]


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_rejects_invalid_utf8_response(
    firmware_file_factory: Callable[..., str],
) -> None:
    """A non-UTF-8 response line raises a stage-specific OTAError, not a bare decode error."""
    clock = _FakeOTAClock()
    socket_double = _ScriptedOTASocket([b"\xff\xfe\x0a"], clock)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        with pytest.raises(
            OTAError, match="not valid UTF-8 during wait for OTA ready"
        ) as exc_info:
            ota.update()

    assert not isinstance(exc_info.value, OTATransportError)
    assert socket_double.closed


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_accepts_line_at_exact_byte_cap(
    firmware_file_factory: Callable[..., str],
) -> None:
    """A response line of exactly the byte cap ending in a newline is accepted."""
    clock = _FakeOTAClock()
    chunks = [b"x"] * (OTA_MAX_RESPONSE_LINE_BYTES - 1) + [
        b"\n",
        b"O",
        b"K",
        b"\n",
        b"O",
        b"K",
        b"\n",
    ]
    socket_double = _ScriptedOTASocket(chunks, clock)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        ota.update()

    assert socket_double.closed
    assert socket_double.sent[-1] == b"firmware"


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_rejects_over_limit_response_line(
    firmware_file_factory: Callable[..., str],
) -> None:
    """A line that reaches the byte cap without a newline is a malformed response."""
    clock = _FakeOTAClock()
    socket_double = _ScriptedOTASocket(
        [b"x"] * OTA_MAX_RESPONSE_LINE_BYTES,
        clock,
    )

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        with pytest.raises(
            OTAError,
            match=rf"exceeded {OTA_MAX_RESPONSE_LINE_BYTES} bytes during wait for OTA ready",
        ) as exc_info:
            ota.update()

    assert not isinstance(exc_info.value, OTATransportError)
    assert socket_double.closed


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_eof_is_retryable_transport_error(
    firmware_file_factory: Callable[..., str],
) -> None:
    """A peer that closes mid-response keeps ordinary socket faults retryable."""
    clock = _FakeOTAClock()
    socket_double = _ScriptedOTASocket([b""], clock)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        with pytest.raises(
            OTATransportError,
            match=r"failed during wait for OTA ready response",
        ):
            ota.update()

    assert socket_double.closed


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_ready_budget_expiry_at_clamp_is_not_retryable(
    firmware_file_factory: Callable[..., str],
) -> None:
    """A stall blocking through its budget clamp ends the ready phase terminally."""
    clock = _FakeOTAClock()
    socket_double = _ScriptedOTASocket([socket.timeout()], clock)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
        patch("meshtastic.ota.OTA_READY_PHASE_TIMEOUT_SECONDS", 5.0),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        with pytest.raises(OTAError) as exc_info:
            ota.update()

    assert not isinstance(exc_info.value, OTATransportError)
    assert "did not finish wait for OTA ready response within 5.0 seconds" in str(
        exc_info.value
    )
    assert socket_double.closed


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_verify_budget_expiry_at_clamp_is_not_retryable(
    firmware_file_factory: Callable[..., str],
) -> None:
    """A verification stall through its clamp must never invite an image replay."""
    clock = _FakeOTAClock()
    socket_double = _ScriptedOTASocket(
        [b"O", b"K", b"\n", _DelayedOTAResponse(600.0)],
        clock,
    )

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        with pytest.raises(OTAError) as exc_info:
            ota.update()

    assert not isinstance(exc_info.value, OTATransportError)
    assert "did not finish wait for OTA completion response within 15.0 seconds" in str(
        exc_info.value
    )
    assert socket_double.closed


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_erase_wait_within_budget_succeeds(
    firmware_file_factory: Callable[..., str],
) -> None:
    """The silent erase wait after ERASING runs on the ready budget, not per-read caps.

    The device sends ERASING and then blocks silently for the whole flash
    erase before answering, so the wait for the handshake result must not be
    clamped to the per-read transfer timeout.
    """
    clock = _FakeOTAClock()
    socket_double = _ScriptedOTASocket(
        [
            b"E",
            b"R",
            b"A",
            b"S",
            b"I",
            b"N",
            b"G",
            b"\n",
            _DelayedOTAResponse(30.0, payload=b"O"),
            b"K",
            b"\n",
            b"O",
            b"K",
            b"\n",
        ],
        clock,
        advance_per_read=1.0,
    )

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        ota.update()

    assert socket_double.closed
    assert socket_double.sent[-1] == b"firmware"
    # Reads before ERASING clamp to the transfer timeout; the erase wait and
    # the handshake result clamp to the remaining ready budget.
    assert socket_double.settimeout_calls[:8] == [OTA_SOCKET_TIMEOUT_SECONDS] * 8
    assert socket_double.settimeout_calls[8:11] == [112.0, 82.0, 81.0]


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_erase_wait_exceeding_budget_is_not_retryable(
    firmware_file_factory: Callable[..., str],
) -> None:
    """An erase wait that exhausts the ready budget reports terminally, not retryable.

    A device that stays silent longer than the ready budget has stalled its
    erase; replaying the image on that deadline would start another erase
    cycle on a device that may already be in its download state.
    """
    clock = _FakeOTAClock()
    socket_double = _ScriptedOTASocket(
        [
            b"E",
            b"R",
            b"A",
            b"S",
            b"I",
            b"N",
            b"G",
            b"\n",
            _DelayedOTAResponse(600.0),
        ],
        clock,
        advance_per_read=1.0,
    )

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        with pytest.raises(OTAError) as exc_info:
            ota.update()

    assert not isinstance(exc_info.value, OTATransportError)
    assert "did not finish wait for OTA ready response within 120.0 seconds" in str(
        exc_info.value
    )
    assert socket_double.closed
    assert socket_double.settimeout_calls[8] == 112.0


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_accepts_ack_backlog_within_verify_budget(
    firmware_file_factory: Callable[..., str],
) -> None:
    """A backlog of chunk ACKs drains within the verification budget before the result."""
    clock = _FakeOTAClock()
    chunks = [b"O", b"K", b"\n"]
    chunks += [b"A", b"C", b"K", b"\n"] * 30
    chunks += [b"O", b"K", b"\n"]
    socket_double = _ScriptedOTASocket(chunks, clock)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        ota.update()

    assert socket_double.closed
    assert socket_double.sent[-1] == b"firmware"


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_read_timeout_with_budget_left_is_retryable(
    firmware_file_factory: Callable[..., str],
) -> None:
    """A silent start answer times out per read, retryably, on the full transfer timeout."""
    clock = _FakeOTAClock()
    socket_double = _ScriptedOTASocket([_DelayedOTAResponse(600.0)], clock)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        with pytest.raises(
            OTATransportError,
            match=r"failed during wait for OTA ready response",
        ):
            ota.update()

    # The read consumed the full per-read transfer timeout with budget left.
    assert clock() == OTA_SOCKET_TIMEOUT_SECONDS
    assert socket_double.settimeout_calls == [OTA_SOCKET_TIMEOUT_SECONDS]
    assert socket_double.closed


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_accepts_repeated_erasing_within_budget(
    firmware_file_factory: Callable[..., str],
) -> None:
    """Repeated ERASING progress lines stay accepted within the ready budget."""
    clock = _FakeOTAClock()
    chunks = [b"E", b"R", b"A", b"S", b"I", b"N", b"G", b"\n"] * 2
    chunks += [b"O", b"K", b"\n", b"O", b"K", b"\n"]
    socket_double = _ScriptedOTASocket(chunks, clock, advance_per_read=1.0)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        ota.update()

    assert socket_double.closed


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_accepts_repeated_ack_within_budget(
    firmware_file_factory: Callable[..., str],
) -> None:
    """Repeated ACK progress lines stay accepted within the verification budget."""
    clock = _FakeOTAClock()
    chunks = [b"O", b"K", b"\n"]
    chunks += [b"A", b"C", b"K", b"\n"] * 2
    chunks += [b"O", b"K", b"\n"]
    socket_double = _ScriptedOTASocket(chunks, clock, advance_per_read=1.0)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        ota.update()

    assert socket_double.closed


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_succeeds_on_both_phases_within_budgets(
    firmware_file_factory: Callable[..., str],
) -> None:
    """A full update completes on the fake clock with the transfer timeout restored."""
    clock = _FakeOTAClock()
    chunks = (
        [b"E", b"R", b"A", b"S", b"I", b"N", b"G", b"\n"]
        + [b"O", b"K", b"\n"]
        + [b"A", b"C", b"K", b"\n"]
        + [b"O", b"K", b"\n"]
    )
    socket_double = _ScriptedOTASocket(chunks, clock, advance_per_read=1.0)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        ota.update()

    assert socket_double.closed
    assert socket_double.sent[0] == (
        f"OTA {len(b'firmware')} {ota.hash_hex()}\n".encode("utf-8")
    )
    assert socket_double.sent[-1] == b"firmware"
    # Reads before ERASING clamp to the transfer timeout; the erase wait
    # clamps to the remaining ready budget; both phase exits restore the
    # transfer timeout before the socket is released.
    calls = socket_double.settimeout_calls
    assert calls[:8] == [OTA_SOCKET_TIMEOUT_SECONDS] * 8
    assert calls[8:11] == [112.0, 111.0, 110.0]
    assert calls[11] == OTA_SOCKET_TIMEOUT_SECONDS
    assert calls[-1] == OTA_SOCKET_TIMEOUT_SECONDS
    assert all(value <= OTA_SOCKET_TIMEOUT_SECONDS for value in calls[12:-1])


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_restores_transfer_timeout_after_phase(
    firmware_file_factory: Callable[..., str],
) -> None:
    """Clamped read timeouts are restored before the firmware transfer continues."""
    clock = _FakeOTAClock()
    socket_double = _ScriptedOTASocket(
        [_DelayedOTAResponse(6.0, payload=byte) for byte in (b"O", b"K", b"\n")]
        + [b"O", b"K", b"\n"],
        clock,
        advance_per_read=4.0,
    )

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
        patch("meshtastic.ota.OTA_READY_PHASE_TIMEOUT_SECONDS", 20.0),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        ota.update()

    # The last ready-phase read was clamped to its remaining budget and the
    # transfer timeout was restored before the next phase ran.
    assert socket_double.settimeout_calls[:3] == [
        OTA_SOCKET_TIMEOUT_SECONDS,
        14.0,
        8.0,
    ]
    assert socket_double.settimeout_calls[3:] == [
        OTA_SOCKET_TIMEOUT_SECONDS,
        OTA_SOCKET_TIMEOUT_SECONDS,
        11.0,
        7.0,
        OTA_SOCKET_TIMEOUT_SECONDS,
    ]


@pytest.mark.unit
@pytest.mark.parametrize("verification", [False, True])
@pytest.mark.parametrize("pause", [4.0, 5.0, 6.0])
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_checks_deadline_after_final_read(
    firmware_file_factory: Callable[..., str], verification: bool, pause: float
) -> None:
    """A newline buffered during a scheduling pause cannot extend either phase."""
    clock = _FakeOTAClock()
    chunks = [b"O", b"K", b"\n", b"O", b"K", b"\n"]
    socket_double = _ScriptedOTASocket(chunks, clock)
    set_timeout = socket_double.settimeout
    final_read_call = 7 if verification else 3

    def pause_after_clamp(value: float) -> None:
        set_timeout(value)
        if len(socket_double.settimeout_calls) == final_read_call:
            clock.advance(pause)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
        patch("meshtastic.ota.OTA_READY_PHASE_TIMEOUT_SECONDS", 5.0),
        patch("meshtastic.ota.OTA_VERIFY_PHASE_TIMEOUT_SECONDS", 5.0),
        patch.object(socket_double, "settimeout", side_effect=pause_after_clamp),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        if pause < 5.0:
            ota.update()
        else:
            stage = "completion" if verification else "ready"
            with pytest.raises(
                OTAError, match=rf"did not finish wait for OTA {stage} response"
            ) as exc_info:
                ota.update()
            assert not isinstance(exc_info.value, OTATransportError)

    assert socket_double.closed
    assert (b"firmware" in socket_double.sent) is (verification or pause < 5.0)


@pytest.mark.unit
# pylint: disable=redefined-outer-name
def test_esp32_wifi_ota_update_verify_phase_budget_is_not_retryable(
    firmware_file_factory: Callable[..., str],
) -> None:
    """An exhausted verification budget must not invite an automatic image replay."""
    clock = _FakeOTAClock()
    chunks = [b"O", b"K", b"\n", b"A", b"C"]
    socket_double = _ScriptedOTASocket(chunks, clock, advance_per_read=13.0)

    with (
        patch("meshtastic.ota.socket.create_connection", return_value=socket_double),
        patch("meshtastic.ota._monotonic_time", clock),
        patch("meshtastic.ota.OTA_VERIFY_PHASE_TIMEOUT_SECONDS", 10.0),
    ):
        ota = ESP32WiFiOTA(firmware_file_factory(b"firmware"), "192.168.1.1")
        with pytest.raises(
            OTAError,
            match="did not finish wait for OTA completion response within 10.0 seconds",
        ) as exc_info:
            ota.update()

    assert not isinstance(exc_info.value, OTATransportError)
    assert socket_double.closed


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_large_firmware(mock_socket_class: MagicMock) -> None:
    """Test update() correctly chunks large firmware files."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        # Create a payload that always spans multiple OTA chunks.
        test_data = b"B" * (OTA_CHUNK_SIZE_BYTES * 3 + 17)
        f.write(test_data)
        temp_file = f.name

    try:
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket

        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")

        with patch.object(ota, "_read_line") as mock_read_line:
            mock_read_line.side_effect = [
                "OK",  # Device ready
                "OK",  # Device finished
            ]

            ota.update()

            # Verify that all data was sent in chunks
            # Payload should be split across multiple OTA-sized chunks.
            sendall_calls = [
                call
                for call in mock_socket.sendall.call_args_list
                if call[0][0]
                != f"OTA {len(test_data)} {ota.hash_hex()}\n".encode("utf-8")
            ]
            expected_chunk_count = (
                len(test_data) + OTA_CHUNK_SIZE_BYTES - 1
            ) // OTA_CHUNK_SIZE_BYTES
            expected_last_size = len(test_data) % OTA_CHUNK_SIZE_BYTES
            if expected_last_size == 0:
                expected_last_size = OTA_CHUNK_SIZE_BYTES
            assert len(sendall_calls) == expected_chunk_count
            for send_call in sendall_calls[:-1]:
                assert len(send_call.args[0]) == OTA_CHUNK_SIZE_BYTES
            assert len(sendall_calls[-1].args[0]) == expected_last_size

    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_unexpected_response_warning(
    mock_socket_class: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Test update() logs warning on unexpected response during startup."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"firmware")
        temp_file = f.name

    try:
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket

        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")

        with patch.object(ota, "_read_line") as mock_read_line:
            mock_read_line.side_effect = [
                "UNKNOWN",  # Unexpected response
                "OK",  # Then proceed
                "OK",  # Device finished
            ]

            with caplog.at_level(logging.WARNING):
                ota.update()

                # Check that warning was logged for unexpected response
                assert "Unexpected response" in caplog.text

    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@patch("meshtastic.ota.socket.create_connection")
def test_esp32_wifi_ota_update_unexpected_final_response(
    mock_socket_class: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Test update() logs warning on unexpected final response after firmware upload."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"firmware")
        temp_file = f.name

    try:
        mock_socket = MagicMock()
        mock_socket_class.return_value = mock_socket

        ota = ESP32WiFiOTA(temp_file, "192.168.1.1")

        with patch.object(ota, "_read_line") as mock_read_line:
            mock_read_line.side_effect = [
                "OK",  # Device ready for firmware
                "UNKNOWN",  # Unexpected final response (not OK, not ERR, not ACK)
                "OK",  # Then succeed
            ]

            with caplog.at_level(logging.WARNING):
                ota.update()

                # Check that warning was logged for unexpected final response
                assert "Unexpected final response" in caplog.text

    finally:
        os.unlink(temp_file)


@pytest.mark.unit
@pytest.mark.parametrize("failure", ["last_write", "eof", "reset"])
def test_ota_uncertain_completion_does_not_invite_replay(
    failure: str, firmware_file_factory: Callable[..., str]
) -> None:
    """A failed final send can still have delivered the whole image."""
    sock = MagicMock()
    sock.recv.side_effect = [
        b"O",
        b"K",
        b"\n",
        ConnectionResetError("lost") if failure == "reset" else b"",
    ]
    if failure == "last_write":
        sock.sendall.side_effect = [None, None, BrokenPipeError("lost")]
    ota = ESP32WiFiOTA(
        firmware_file_factory(b"x" * (OTA_CHUNK_SIZE_BYTES + 1)), "mesh.local"
    )

    with patch("meshtastic.ota.socket.create_connection", return_value=sock):
        with pytest.raises(OTAError) as caught:
            ota.update()

    assert not isinstance(caught.value, OTATransportError)
    assert "check the device" in str(caught.value)
    assert sock.sendall.call_count == 3
    sock.close.assert_called_once()


@pytest.mark.unit
def test_ota_incomplete_image_send_remains_retryable(
    firmware_file_factory: Callable[..., str],
) -> None:
    """A failed non-final write cannot have delivered the whole image."""
    sock = MagicMock()
    sock.recv.side_effect = [b"O", b"K", b"\n"]
    sock.sendall.side_effect = [None, BrokenPipeError("lost")]
    ota = ESP32WiFiOTA(
        firmware_file_factory(b"x" * (OTA_CHUNK_SIZE_BYTES + 1)), "mesh.local"
    )

    with patch("meshtastic.ota.socket.create_connection", return_value=sock):
        with pytest.raises(OTATransportError, match="send firmware chunk"):
            ota.update()

    sock.close.assert_called_once()
