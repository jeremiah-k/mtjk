"""No-timeout TCP dial versus close: the exit-hook budget holds (handoff item 4).

Covers ``TCPInterface._dial_and_adopt_socket``'s no-explicit-timeout branch:
with ``connectTimeout=None`` the dial calls ``socket.create_connection``
without a timeout argument, so the only bounds on a connect-hung address are
the daemon reader teardown and the interpreter-exit join budget. This test
pins that current bound against a real localhost listener; it deliberately
does not add a timeout (no product change is authorized).

Sequence: the reader hits a scripted dead socket and starts reconnect
attempt 1, parking inside a real ``socket.create_connection`` call to the
listener. The production interpreter-exit hook runs on its own thread,
publishes shutdown intent, and must finish within
``EXIT_CLOSE_JOIN_BUDGET_SECONDS``. The released dial then returns a real
connected socket, which the shutdown-aware adoption path must discard and
close instead of installing.
"""

import logging
import socket
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from .. import stream_interface as stream_interface_module
from ..stream_interface import (
    EXIT_CLOSE_JOIN_BUDGET_SECONDS,
    _close_open_stream_interfaces_at_exit,
    _open_stream_interfaces,
)
from ..tcp_interface import TCPInterface

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("reset_mt_config")]

_WAIT_SECONDS = 10.0
# Shorten close()'s bounded reader join so close returns while the reader is
# parked inside the dial; the ordering under test is unchanged.
_SHORT_READER_JOIN_TIMEOUT = 0.1


def test_close_during_no_timeout_dial_discards_dialed_socket(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Close during a parked no-timeout dial keeps the exit hook bounded."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        with patch("socket.socket"):
            # connectTimeout=None is the validated public construction
            # argument selecting the production no-explicit-timeout branch.
            iface = TCPInterface(
                hostname="127.0.0.1",
                portNumber=port,
                noProto=True,
                connectNow=False,
                connectTimeout=None,
            )
        monkeypatch.setattr(
            stream_interface_module,
            "READER_THREAD_JOIN_TIMEOUT",
            _SHORT_READER_JOIN_TIMEOUT,
        )

        dialed: list[socket.socket] = []
        dial_entered = threading.Event()
        release_dial = threading.Event()
        real_create_connection = socket.create_connection

        def parked_create_connection(
            address: tuple[str, int], *args: object, **kwargs: object
        ) -> socket.socket:
            """Run the real dial, then park before the socket can be adopted."""
            # Pin the current bound: the no-timeout branch passes no timeout
            # argument. Changing this is a documented product decision.
            assert (
                args == () and not kwargs
            ), "the no-timeout dial branch now passes connect arguments"
            sock = real_create_connection(address)
            dialed.append(sock)
            dial_entered.set()
            assert release_dial.wait(timeout=_WAIT_SECONDS), "dial was never released"
            return sock

        monkeypatch.setattr(socket, "create_connection", parked_create_connection)

        start_config_calls: list[bool] = []

        def recording_start_config() -> None:
            """Record whether protocol startup ever ran after shutdown intent."""
            start_config_calls.append(bool(iface._wantExit))

        monkeypatch.setattr(iface, "_start_config", recording_start_config)

        dead_socket = MagicMock(name="dead_socket")
        dead_socket.recv.return_value = b""  # immediate EOF: dead connection
        iface.socket = dead_socket
        reader: threading.Thread | None = None
        hook: threading.Thread | None = None
        try:
            iface.connect()  # starts the real reader thread and registers the interface

            reader = iface._rxThread
            assert reader is not None and reader.is_alive()
            assert dial_entered.wait(
                timeout=_WAIT_SECONDS
            ), "reader never reached the no-timeout dial"
            assert iface._reconnect_attempt_in_progress is True
            assert iface._reconnect_attempts == 1

            hook = threading.Thread(
                target=_close_open_stream_interfaces_at_exit, daemon=True
            )
            hook_start = time.monotonic()
            hook.start()
            hook.join(timeout=EXIT_CLOSE_JOIN_BUDGET_SECONDS + _WAIT_SECONDS)
            assert not hook.is_alive(), "exit hook exceeded its join budget"
            assert time.monotonic() - hook_start < EXIT_CLOSE_JOIN_BUDGET_SECONDS
            assert iface._wantExit is True

            generation_before_release = iface._connection_generation
            release_dial.set()
            reader.join(timeout=_WAIT_SECONDS)
            assert not reader.is_alive()
            assert iface._connection_generation == generation_before_release

            # The dialed socket was never adopted: discarded and closed.
            assert iface.socket is None
            assert len(dialed) == 1
            assert dialed[0].fileno() == -1
            # No protocol startup ran after shutdown intent.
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
            assert list(_open_stream_interfaces) == []
        finally:
            try:
                iface.close()
            finally:
                release_dial.set()
                if hook is not None and hook.is_alive():
                    hook.join(timeout=EXIT_CLOSE_JOIN_BUDGET_SECONDS + _WAIT_SECONDS)
                if reader is not None and reader.is_alive():
                    reader.join(timeout=_WAIT_SECONDS)
                for dial_socket in dialed:
                    if dial_socket.fileno() != -1:
                        dial_socket.close()
    finally:
        listener.close()
