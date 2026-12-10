"""Regression tests for serial bootstrap and recovery."""

import itertools
import logging
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from google.protobuf.message import DecodeError

from meshtastic import serial_interface as serial_module
from meshtastic.mesh_interface import MeshInterface
from meshtastic.mesh_interface_runtime.ports import _ReceivePipelinePort
from meshtastic.mesh_interface_runtime.receive_pipeline import ReceivePipeline
from meshtastic.protobuf import mesh_pb2
from meshtastic.serial_interface import (
    SERIAL_BOOTSTRAP_DECODE_ERROR_REASON,
    SERIAL_BOOTSTRAP_DECODE_ERROR_RETRY_THRESHOLD,
    SerialInterface,
)
from meshtastic.stream_interface import StreamInterface


@pytest.mark.unit
def test_receive_pipeline_records_malformed_bootstrap_frame() -> None:
    with MeshInterface(noProto=True) as interface:
        pipeline = ReceivePipeline(_ReceivePipelinePort(interface))

        with pytest.raises(DecodeError):
            pipeline._parse_from_radio_bytes(b"\x80")  # noqa: SLF001

        assert interface._bootstrap_decode_error_count_snapshot() == 1  # noqa: SLF001


@pytest.mark.unit
def test_receive_pipeline_honors_instance_bootstrap_error_recorder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed-frame accounting should respect per-instance overrides."""
    with MeshInterface(noProto=True) as interface:
        recorder = MagicMock(return_value=3)
        monkeypatch.setattr(interface, "_record_bootstrap_decode_error", recorder)
        pipeline = ReceivePipeline(_ReceivePipelinePort(interface))

        with pytest.raises(DecodeError):
            pipeline._parse_from_radio_bytes(b"\x80")  # noqa: SLF001

        recorder.assert_called_once_with()


@pytest.mark.unit
def test_serial_wait_aborts_after_repeated_bootstrap_decode_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interface = object.__new__(SerialInterface)
    interface._wantExit = False
    interface.stream = SimpleNamespace(is_open=True)
    interface._rxThread = MagicMock()
    interface._rxThread.is_alive.return_value = True
    snapshot = MagicMock(return_value=SERIAL_BOOTSTRAP_DECODE_ERROR_RETRY_THRESHOLD)
    monkeypatch.setattr(interface, "_bootstrap_decode_error_count_snapshot", snapshot)

    reason = interface._connect_wait_should_abort()

    assert reason is not None
    assert SERIAL_BOOTSTRAP_DECODE_ERROR_REASON in reason
    snapshot.assert_called_once_with()


@pytest.mark.unit
def test_serial_wait_prioritizes_transport_shutdown_over_decode_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interface = object.__new__(SerialInterface)
    interface._wantExit = True
    interface.stream = SimpleNamespace(is_open=True)
    interface._rxThread = MagicMock()
    interface._rxThread.is_alive.return_value = True
    snapshot = MagicMock(return_value=SERIAL_BOOTSTRAP_DECODE_ERROR_RETRY_THRESHOLD)
    monkeypatch.setattr(interface, "_bootstrap_decode_error_count_snapshot", snapshot)

    assert (
        interface._connect_wait_should_abort()
        == "Connection cancelled while waiting for completion"
    )
    snapshot.assert_not_called()


@pytest.mark.unit
def test_serial_connect_retries_bootstrap_decode_failure() -> None:
    interface = object.__new__(SerialInterface)
    interface.devPath = "/dev/ttyUSB0"
    interface._dev_path_auto_detected = False
    interface._connect_lock = threading.Lock()
    stream = MagicMock()
    stream.is_open = True
    interface.stream = stream
    transient_error = MeshInterface.MeshInterfaceError(
        "Corrupt protocol frames during serial connection bootstrap (2 decode errors)"
    )

    with (
        patch.object(
            StreamInterface, "connect", side_effect=[transient_error, None]
        ) as connect,
        patch.object(interface, "_open_serial_stream", return_value=stream),
        patch("meshtastic.serial_interface.time.sleep") as sleep,
    ):
        interface.connect()

    assert connect.call_count == 2
    stream.close.assert_called_once_with()
    sleep.assert_called_once()


@pytest.mark.unit
def test_prepare_for_connect_clears_previous_decode_failures() -> None:
    with MeshInterface(noProto=True) as interface:
        for _ in range(4):
            interface._record_bootstrap_decode_error()  # noqa: SLF001

        interface._prepare_for_connect()  # noqa: SLF001

        assert interface._bootstrap_decode_error_count_snapshot() == 0  # noqa: SLF001


@pytest.mark.unit
@pytest.mark.parametrize(
    ("dev_path", "response", "expect_timeout"),
    [
        (None, None, True),
        (None, mesh_pb2.FromRadio(id=42), True),
        (None, mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=1)), False),
        ("/dev/ttyUSB0", None, False),
    ],
    ids=["silent", "no-payload", "valid-response", "explicit-port"],
)
def test_serial_autodetection_waits_for_a_valid_response(
    dev_path: str | None,
    response: mesh_pb2.FromRadio | None,
    expect_timeout: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0
    monkeypatch.setattr(serial_module, "time", SimpleNamespace(monotonic=lambda: now))

    def _send_config_request(_request: mesh_pb2.ToRadio) -> None:
        nonlocal now
        now += 6.0

    with (
        patch("meshtastic.util.findPorts", return_value=["/dev/ttyUSB0"]),
        patch.object(SerialInterface, "_open_serial_stream", return_value=MagicMock()),
        SerialInterface(devPath=dev_path, connectNow=False) as interface,
        patch.object(interface._rxThread, "is_alive", return_value=True),
        patch.object(interface, "_send_to_radio", side_effect=_send_config_request),
    ):
        interface._prepare_for_connect()
        now += 4.0
        interface._start_config()
        now += 4.9
        assert interface._connect_wait_should_abort() is None

        if response is not None:
            interface._handle_from_radio(response.SerializeToString())

        now += 0.2
        reason = interface._connect_wait_should_abort()
        if expect_timeout:
            assert reason is not None
            assert "No Meshtastic response" in reason
            assert "/dev/ttyUSB0" in reason
            assert not interface._is_retryable_connect_error(
                MeshInterface.MeshInterfaceError(reason)
            )
        else:
            assert reason is None

        if response is not None and not expect_timeout:
            interface._prepare_for_connect()
            interface._start_config()
            now += 6.0
            assert interface._connect_wait_should_abort() is not None


@pytest.mark.unit
def test_serial_config_completion_timeout_names_the_selected_port() -> None:
    with (
        patch.object(SerialInterface, "_open_serial_stream", return_value=MagicMock()),
        SerialInterface(devPath="/dev/ttyUSB0", connectNow=False) as interface,
        patch.object(interface._rxThread, "is_alive", return_value=True),
        pytest.raises(
            MeshInterface.MeshInterfaceError,
            match="Timed out waiting for connection completion.*?/dev/ttyUSB0",
        ),
    ):
        interface._wait_connected(timeout=0.0)


@pytest.mark.unit
def test_silent_autodetected_port_fails_fast_without_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The full connect path must raise the autodetect error once, unretried."""
    # Each monotonic() read advances the fake clock by 5s, so the 5s window
    # elapses at the first abort-check poll without real waiting.
    fake_clock = itertools.count(step=5.0)
    release_reader = threading.Event()

    def _reader_blocks() -> None:
        # Keep the reader alive so the transport abort check passes and the
        # auto-detect deadline is what terminates the connection attempt.
        release_reader.wait(1.5)

    with (
        patch("meshtastic.util.findPorts", return_value=["/dev/ttyUSB0"]),
        patch.object(SerialInterface, "_open_serial_stream", return_value=MagicMock()),
        patch.object(SerialInterface, "_reader", staticmethod(_reader_blocks)),
        patch("meshtastic.stream_interface._connection_sleep"),
    ):
        interface = SerialInterface(devPath=None, connectNow=False)
        try:
            with (
                caplog.at_level(logging.DEBUG),
                patch.object(interface, "_send_to_radio"),
                patch.object(
                    serial_module,
                    "time",
                    SimpleNamespace(
                        monotonic=lambda: next(fake_clock),
                        sleep=lambda _seconds: None,
                    ),
                ),
                pytest.raises(
                    MeshInterface.MeshInterfaceError,
                    match=(
                        "No Meshtastic response on auto-detected serial port "
                        "/dev/ttyUSB0"
                    ),
                ),
            ):
                interface.connect()
            release_reader.set()
        finally:
            release_reader.set()
            interface.close()
    assert "non-retryable" in caplog.text
    assert "Retrying in" not in caplog.text
    assert "attempt 2/" not in caplog.text
