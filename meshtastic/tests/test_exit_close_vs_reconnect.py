"""Interpreter-exit close versus an in-flight reader reconnect (Probe A).

Promotes the deterministic session probe recorded in
``mtjk-lifecycle.md`` (SS 3/6.1) into a repo-native pytest. A TCPInterface
reader hits a scripted dead socket, retires it, and claims reconnect attempt
1, parking inside the replacement dial. While the dial is parked, the
production interpreter-exit hook (``_close_open_stream_interfaces_at_exit``)
runs and publishes shutdown intent; the dial is then released.

Pinned contract at this ordering:

- the replacement socket adopted after shutdown intent is torn down exactly
  once (``_attempt_reconnect``'s ``elif self._wantExit:`` teardown branch via
  ``_close_socket_if_current``) - a leaked or double-closed replacement both
  fail;
- no reconnect success is reported and no protocol startup runs after close;
- the exit hook finishes inside its join budget (no "Timed out after ...
  interpreter exit" warning);
- the registry is left empty, the reader exits, and the attempt flag clears.

Expected noise, not a defect: one "Reader thread did not exit within shutdown
timeout" warning, because the reader is parked inside the dial while close()'s
bounded ``READER_THREAD_JOIN_TIMEOUT`` join expires. Shutdown stays bounded.
"""

import logging
import threading
from unittest.mock import MagicMock, patch

import pytest

from .. import stream_interface as stream_interface_module
from ..stream_interface import (
    _close_open_stream_interfaces_at_exit,
    _open_stream_interfaces,
)
from ..tcp_interface import TCPInterface

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("reset_mt_config")]

# Shorten close()'s bounded reader join so close returns while the reader is
# parked inside the dial; the ordering under test is unchanged.
_SHORT_READER_JOIN_TIMEOUT = 0.1
_WAIT_SECONDS = 10.0


def test_exit_hook_close_wins_over_inflight_reconnect_dial(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A close published during a parked reconnect dial tears the socket down once."""
    monkeypatch.setattr(
        stream_interface_module,
        "READER_THREAD_JOIN_TIMEOUT",
        _SHORT_READER_JOIN_TIMEOUT,
    )

    with patch("socket.socket"):
        iface = TCPInterface(hostname="localhost", noProto=True, connectNow=False)

    dead_socket = MagicMock(name="dead_socket")
    dead_socket.recv.return_value = b""  # immediate EOF: dead connection
    replacement = MagicMock(name="replacement_socket")

    dial_entered = threading.Event()
    release_dial = threading.Event()

    def parked_dial() -> MagicMock:
        """Park the reconnect dial until the exit hook has run."""
        dial_entered.set()
        assert release_dial.wait(timeout=_WAIT_SECONDS), "dial was never released"
        iface.socket = replacement
        return replacement

    start_config_calls: list[bool] = []

    def recording_start_config() -> None:
        """Record whether protocol startup ever ran after shutdown intent."""
        start_config_calls.append(bool(iface._wantExit))

    monkeypatch.setattr(iface, "_dial_and_adopt_socket", parked_dial)
    monkeypatch.setattr(iface, "_start_config", recording_start_config)

    iface.socket = dead_socket
    reader: threading.Thread | None = None
    try:
        iface.connect()  # starts the real reader thread

        reader = iface._rxThread
        assert reader is not None and reader.is_alive()
        assert dial_entered.wait(timeout=_WAIT_SECONDS), "reader never reached the dial"
        assert iface._reconnect_attempt_in_progress is True
        assert iface._reconnect_attempts == 1

        with caplog.at_level(logging.WARNING, logger="meshtastic.stream_interface"):
            _close_open_stream_interfaces_at_exit()
        assert iface._wantExit is True

        release_dial.set()
        reader.join(timeout=_WAIT_SECONDS)

        assert not reader.is_alive()
        # The replacement is torn down exactly once: a leak (0) and a double
        # close (2) both fail these two assertions.
        assert replacement.close.call_count == 1
        assert replacement.shutdown.call_count == 1
        assert iface.socket is None
        assert iface._reconnect_attempt_in_progress is False
        assert list(_open_stream_interfaces) == []
        # No protocol startup ran after shutdown intent: the recorded call is
        # the single pre-close connect() call only.
        assert start_config_calls == [False]
        # Reconnect never reported success: success would reset the counter.
        assert iface._reconnect_attempts == 1
        budget_warnings = [
            record
            for record in caplog.records
            if record.levelno >= logging.WARNING
            and "Timed out after" in record.getMessage()
            and "interpreter exit" in record.getMessage()
        ]
        assert not budget_warnings
    finally:
        try:
            iface.close()
        finally:
            release_dial.set()
            if reader is not None and reader.is_alive():
                reader.join(timeout=_WAIT_SECONDS)
