"""Unit tests for the interpreter-exit close registry of StreamInterface."""

import atexit
import gc
import logging
import os
import subprocess
import sys
import textwrap
import threading
import time
import weakref
from collections.abc import Callable, Generator
from unittest.mock import MagicMock, mock_open, patch

import pytest

from .. import stream_interface as stream_interface_module
from ..serial_interface import SerialInterface
from ..stream_interface import (
    StreamInterface,
    _add_open_stream_interface,
    _close_open_stream_interfaces_at_exit,
    _open_stream_interfaces,
    _untrack_open_stream_interface,
)
from ..tcp_interface import TCPInterface


def _connected_test_interface() -> StreamInterface:
    """Build a noProto StreamInterface with a mock stream and connect it."""
    iface = StreamInterface(noProto=True, connectNow=False)
    stream = MagicMock()
    stream.read.return_value = b""
    iface.stream = stream
    iface.connect()
    return iface


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_connect_tracks_interface_and_close_discards() -> None:
    """A successful connect registers the interface; close() removes it."""
    iface = _connected_test_interface()
    try:
        assert iface in _open_stream_interfaces
    finally:
        iface.close()

    assert iface not in _open_stream_interfaces


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_cli_style_teardown_leaves_registry_empty() -> None:
    """The CLI path closes its interface, so the exit registry ends empty."""
    iface = _connected_test_interface()
    iface.close()

    assert list(_open_stream_interfaces) == []


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_never_connected_interface_is_not_tracked() -> None:
    """An interface that never connected is absent from the exit registry."""
    iface = StreamInterface(noProto=True, connectNow=False)
    try:
        assert iface not in _open_stream_interfaces
        assert list(_open_stream_interfaces) == []
    finally:
        iface.close()


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_exit_hook_closes_leftover_interfaces(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The exit hook closes interfaces still registered and leaves none behind."""
    stream_one = MagicMock()
    stream_one.read.return_value = b""
    stream_two = MagicMock()
    stream_two.read.return_value = b""

    def connected_interface(stream: MagicMock) -> StreamInterface:
        iface = StreamInterface(noProto=True, connectNow=False)
        iface.stream = stream
        iface.connect()
        return iface

    iface_one = connected_interface(stream_one)
    iface_two = connected_interface(stream_two)
    try:
        with caplog.at_level(logging.WARNING, logger="meshtastic.stream_interface"):
            _close_open_stream_interfaces_at_exit()

        assert list(_open_stream_interfaces) == []
        stream_one.close.assert_called()
        stream_two.close.assert_called()
        assert "Timed out after" not in caplog.text
    finally:
        for iface in (iface_one, iface_two):
            iface.close()


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_exit_hook_is_bounded_when_close_blocks(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A blocked close() cannot stall the exit hook beyond the join budget."""
    iface = _connected_test_interface()
    release_close = threading.Event()
    close_finished = threading.Event()

    def blocking_close() -> None:
        try:
            release_close.wait(timeout=5.0)
        finally:
            close_finished.set()

    monkeypatch.setattr(iface, "close", blocking_close)
    monkeypatch.setattr(stream_interface_module, "EXIT_CLOSE_JOIN_BUDGET_SECONDS", 0.2)
    try:
        with caplog.at_level(logging.WARNING, logger="meshtastic.stream_interface"):
            _close_open_stream_interfaces_at_exit()
        assert "Timed out after" in caplog.text
        assert "continuing shutdown" in caplog.text
    finally:
        release_close.set()
        try:
            assert close_finished.wait(timeout=5.0)
        finally:
            StreamInterface.close(iface)


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_stalled_exit_close_does_not_starve_other_interface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stuck transport cannot consume the whole exit budget for a healthy one.

    Deterministic interleaving: the stuck close parks on an Event and the
    healthy interface keeps its real close, wrapped only to publish
    completion. The hook runs on a helper thread; once the stuck close has
    entered, the healthy interface must finish its close while the release is
    still unset. A sequential implementation can never satisfy that: its
    second close cannot start until the stuck close returns.
    """
    stuck = _connected_test_interface()
    healthy = _connected_test_interface()
    stuck_entered = threading.Event()
    healthy_finished = threading.Event()
    release = threading.Event()

    def stuck_close() -> None:
        stuck_entered.set()
        release.wait(timeout=10.0)

    real_healthy_close = healthy.close

    def healthy_close() -> None:
        real_healthy_close()
        healthy_finished.set()

    monkeypatch.setattr(stuck, "close", stuck_close)
    monkeypatch.setattr(healthy, "close", healthy_close)
    hook_thread = threading.Thread(
        target=_close_open_stream_interfaces_at_exit, daemon=True
    )
    hook_thread.start()
    try:
        assert stuck_entered.wait(timeout=5.0)
        assert healthy_finished.wait(timeout=5.0)
        assert not release.is_set()
    finally:
        release.set()
        hook_thread.join(timeout=10.0)
        StreamInterface.close(stuck)
        StreamInterface.close(healthy)

    assert not hook_thread.is_alive()
    assert list(_open_stream_interfaces) == []


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_exit_hook_joins_all_closes_against_one_deadline(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two blocked closes cost about one join budget, not one per interface.

    Every join is issued against the remaining time of a single deadline
    measured from the hook start, so the hook returns after roughly one
    budget even with several blocked closes. The upper bound is generous
    enough to absorb scheduling slack while staying well below the two full
    budgets a per-interface deadline would cost.
    """
    interfaces = [_connected_test_interface(), _connected_test_interface()]
    entered = [threading.Event(), threading.Event()]
    finished = [threading.Event(), threading.Event()]
    release = threading.Event()

    def blocking_close_factory(
        entered_event: threading.Event,
        finished_event: threading.Event,
    ) -> Callable[[], None]:
        def blocking_close() -> None:
            entered_event.set()
            release.wait(timeout=10.0)
            finished_event.set()

        return blocking_close

    budget = 2.0
    for index, iface in enumerate(interfaces):
        monkeypatch.setattr(
            iface, "close", blocking_close_factory(entered[index], finished[index])
        )
    monkeypatch.setattr(
        stream_interface_module, "EXIT_CLOSE_JOIN_BUDGET_SECONDS", budget
    )
    start = time.monotonic()
    try:
        with caplog.at_level(logging.WARNING, logger="meshtastic.stream_interface"):
            _close_open_stream_interfaces_at_exit()
        elapsed = time.monotonic() - start

        assert entered[0].is_set()
        assert entered[1].is_set()
        assert elapsed >= budget
        assert elapsed < budget + 1.0
        assert "Timed out after" in caplog.text
        assert "continuing shutdown" in caplog.text
        assert "(2 unfinished)" in caplog.text
    finally:
        release.set()
        try:
            for index in range(len(interfaces)):
                assert finished[index].wait(timeout=5.0)
        finally:
            for iface in interfaces:
                StreamInterface.close(iface)


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_start_failure_for_one_interface_still_closes_other(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One failed thread start cannot prevent the other interface's close.

    Deterministic targeting: the patched start fails only for the thread
    whose target argument is the failing interface, so registry snapshot
    order cannot influence which start fails.
    """
    failing = _connected_test_interface()
    healthy = _connected_test_interface()
    healthy_stream = healthy.stream
    real_start = threading.Thread.start

    def selective_start(self: threading.Thread) -> None:
        if failing in getattr(self, "_args", ()):
            raise RuntimeError("cannot start thread")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", selective_start)
    try:
        with caplog.at_level(logging.WARNING, logger="meshtastic.stream_interface"):
            _close_open_stream_interfaces_at_exit()

        assert isinstance(healthy_stream, MagicMock)
        healthy_stream.close.assert_called()
        assert failing in _open_stream_interfaces
        assert healthy not in _open_stream_interfaces
        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and r.name == "meshtastic.stream_interface"
        ]
        assert len(warnings) == 1
        assert "Failed to start" in caplog.text
        assert "cannot start thread" in caplog.text
    finally:
        StreamInterface.close(failing)
        StreamInterface.close(healthy)


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_exit_hook_swallows_close_exceptions(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing close() is swallowed with a debug log, never propagated."""

    def failing_close() -> None:
        raise RuntimeError("close exploded")

    iface = _connected_test_interface()
    monkeypatch.setattr(iface, "close", failing_close)
    try:
        with caplog.at_level(logging.DEBUG, logger="meshtastic.stream_interface"):
            _close_open_stream_interfaces_at_exit()
        assert "Exit-time close of" in caplog.text
        assert "close exploded" in caplog.text
    finally:
        StreamInterface.close(iface)


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_weakset_drops_garbage_collected_interface() -> None:
    """The registry holds weak references and cannot be leaked by an interface."""
    iface = StreamInterface(noProto=True, connectNow=False)
    _add_open_stream_interface(iface)
    assert iface in _open_stream_interfaces

    reference = weakref.ref(iface)
    del iface
    gc.collect()

    assert reference() is None
    assert list(_open_stream_interfaces) == []


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_exit_hook_registered_once_and_lazily(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The atexit hook is registered exactly once, on the first tracked interface.

    Both interfaces exercise a real connect() so the registration path is the
    production one, not a direct registry helper call. Where the platform
    provides it, the same lazy registration point also registers the
    post-fork registry reset exactly once.
    """
    register_calls: list[object] = []
    fork_calls: list[object] = []
    monkeypatch.setattr(
        stream_interface_module._exit_close_hook_state, "registered", False
    )
    monkeypatch.setattr(
        stream_interface_module._exit_close_hook_state, "fork_reset_registered", False
    )

    def spy_register(func: object) -> None:
        register_calls.append(func)

    def spy_register_at_fork(
        before: object | None = None,
        after_in_parent: object | None = None,
        after_in_child: object | None = None,
    ) -> None:
        fork_calls.append(after_in_child)

    monkeypatch.setattr(atexit, "register", spy_register)
    if hasattr(os, "register_at_fork"):
        monkeypatch.setattr(os, "register_at_fork", spy_register_at_fork)

    iface_one = StreamInterface(noProto=True, connectNow=False)
    iface_two = StreamInterface(noProto=True, connectNow=False)
    try:
        for iface in (iface_one, iface_two):
            iface.stream = MagicMock()
            iface.stream.read.return_value = b""
        iface_one.connect()
        assert len(register_calls) == 1
        assert len(fork_calls) == (1 if hasattr(os, "register_at_fork") else 0)
        if hasattr(os, "register_at_fork"):
            assert (
                stream_interface_module._reset_exit_close_registry_after_fork
                in fork_calls
            )

        iface_two.connect()
        assert len(register_calls) == 1
        assert len(fork_calls) == (1 if hasattr(os, "register_at_fork") else 0)
    finally:
        for iface in (iface_one, iface_two):
            iface.close()


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_exit_hook_registration_failure_does_not_poison_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registration failure keeps the hook unclaimed and permits a later retry."""
    state = stream_interface_module._exit_close_hook_state
    monkeypatch.setattr(state, "registered", False)
    failures: list[object] = []

    def refused(_callback: object) -> None:
        failures.append(_callback)
        raise RuntimeError("interpreter is shutting down")

    monkeypatch.setattr(atexit, "register", refused)
    stream_interface_module._register_exit_close_hook_once()
    assert not state.registered
    assert len(failures) == 1

    successful: list[object] = []
    monkeypatch.setattr(atexit, "register", successful.append)
    if hasattr(os, "register_at_fork"):
        monkeypatch.setattr(os, "register_at_fork", lambda **_kwargs: None)
    stream_interface_module._register_exit_close_hook_once()
    assert state.registered
    assert successful == [stream_interface_module._close_open_stream_interfaces_at_exit]


@pytest.mark.unit
def test_failed_fork_reset_registration_cannot_publish_an_exit_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = stream_interface_module._ExitCloseHookState()
    monkeypatch.setattr(stream_interface_module, "_exit_close_hook_state", state)
    exit_hooks: list[object] = []

    def refuse_fork(**kwargs: object) -> None:
        raise RuntimeError("fork reset unavailable")

    monkeypatch.setattr(os, "register_at_fork", refuse_fork, raising=False)
    monkeypatch.setattr(atexit, "register", exit_hooks.append)
    stream_interface_module._register_exit_close_hook_once()
    assert exit_hooks == [], "an inherited hook would lack the parent's registry reset"
    assert not state.registered


@pytest.mark.unit
def test_exit_registration_retry_preserves_fork_reset_and_logs_outside_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = stream_interface_module._ExitCloseHookState()
    monkeypatch.setattr(stream_interface_module, "_exit_close_hook_state", state)
    calls: list[str] = []
    lock_states: list[bool] = []

    def register_fork(**kwargs: object) -> None:
        calls.append("fork")

    def refuse_exit(callback: object) -> None:
        calls.append("exit")
        raise RuntimeError("exit hook unavailable")

    def warning(*args: object, **kwargs: object) -> None:
        def probe_registry_lock() -> None:
            lock = stream_interface_module._open_stream_interfaces_lock
            acquired = lock.acquire(timeout=0.2)
            lock_states.append(not acquired)
            if acquired:
                lock.release()

        probe = threading.Thread(target=probe_registry_lock)
        probe.start()
        probe.join(timeout=2)
        assert not probe.is_alive()

    monkeypatch.setattr(os, "register_at_fork", register_fork, raising=False)
    monkeypatch.setattr(atexit, "register", refuse_exit)
    monkeypatch.setattr(stream_interface_module.logger, "warning", warning)
    stream_interface_module._register_exit_close_hook_once()
    assert lock_states == [False], "host log callbacks ran under the registry lock"
    assert calls == ["fork", "exit"]
    assert not state.registered

    monkeypatch.setattr(atexit, "register", lambda callback: calls.append("exit"))
    stream_interface_module._register_exit_close_hook_once()
    assert calls == ["fork", "exit", "exit"]
    assert state.registered


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_tcp_interface_connect_tracks_and_close_discards() -> None:
    """A real TCPInterface registers on connect and its own close discards it."""
    with (
        patch("socket.socket"),
        patch("meshtastic.tcp_interface.socket.create_connection") as mock_connect,
    ):
        mock_connect.return_value = MagicMock()
        iface = TCPInterface(hostname="localhost", noProto=True, connectNow=True)
        try:
            assert iface in _open_stream_interfaces
        finally:
            iface.close()

    assert iface not in _open_stream_interfaces


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_serial_interface_connect_tracks_and_close_discards() -> None:
    """A real SerialInterface registers on connect and its own close discards it."""
    with (
        patch("os.path.exists", return_value=True),
        patch("time.sleep"),
        patch("meshtastic.serial_interface.SerialInterface._clear_hupcl_on_fd"),
        patch("meshtastic.serial_interface.SerialInterface._set_hupcl_with_termios"),
        patch("builtins.open", new_callable=mock_open, read_data="data"),
        patch("serial.Serial"),
    ):
        iface = SerialInterface(devPath="/dev/ttyUSB0", noProto=True)
        try:
            assert iface in _open_stream_interfaces
        finally:
            iface.close()

    assert iface not in _open_stream_interfaces


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_exit_hook_skips_caller_closed_tcp_interface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TCP interface closed by the caller is not closed again by the exit hook."""
    with (
        patch("socket.socket"),
        patch("meshtastic.tcp_interface.socket.create_connection") as mock_connect,
    ):
        mock_socket = MagicMock()
        mock_connect.return_value = mock_socket
        iface = TCPInterface(hostname="localhost", noProto=True, connectNow=True)
        iface.close()
        assert iface not in _open_stream_interfaces

        close_count_after_caller = mock_socket.close.call_count
        shutdown_count_after_caller = mock_socket.shutdown.call_count
        hook_close_calls: list[TCPInterface] = []
        monkeypatch.setattr(iface, "close", lambda: hook_close_calls.append(iface))

        _close_open_stream_interfaces_at_exit()

    assert hook_close_calls == []
    assert mock_socket.close.call_count == close_count_after_caller
    assert mock_socket.shutdown.call_count == shutdown_count_after_caller


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_exit_hook_survives_worker_start_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A thread-start failure is warned about and never raises out of the hook.

    When every start fails, exactly one warning is produced for the whole
    hook instead of one per interface.
    """
    iface = _connected_test_interface()
    try:

        def exploding_start(self: threading.Thread) -> None:
            raise RuntimeError("cannot start thread")

        monkeypatch.setattr(threading.Thread, "start", exploding_start)
        with caplog.at_level(logging.WARNING, logger="meshtastic.stream_interface"):
            _close_open_stream_interfaces_at_exit()

        assert "Failed to start" in caplog.text
        assert "cannot start thread" in caplog.text
        assert iface in _open_stream_interfaces
        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and r.name == "meshtastic.stream_interface"
        ]
        assert len(warnings) == 1
    finally:
        StreamInterface.close(iface)


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_close_racing_in_flight_connect_leaves_registry_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connect() still in flight when close() finishes must not re-register.

    Deterministic interleaving: connect() is parked inside _start_config on
    an Event while close() runs to completion on the main thread; only then
    is connect() released, so the final tracking decision is made strictly
    after the shutdown intent was published. No timing window is involved.
    """
    iface = StreamInterface(noProto=True, connectNow=False)
    iface.stream = MagicMock()
    iface.stream.read.return_value = b""
    connect_entered_config = threading.Event()
    release_connect = threading.Event()

    def blocking_start_config() -> None:
        connect_entered_config.set()
        release_connect.wait(timeout=10.0)

    monkeypatch.setattr(iface, "_start_config", blocking_start_config)

    connect_thread = threading.Thread(target=iface.connect, daemon=True)
    connect_thread.start()
    assert connect_entered_config.wait(timeout=5.0)

    iface.close()
    release_connect.set()
    connect_thread.join(timeout=10.0)

    assert not connect_thread.is_alive()
    assert iface not in _open_stream_interfaces


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_exit_hook_snapshot_survives_concurrent_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry mutation racing the hook's snapshot cannot break the close.

    Deterministic construction: the instrumented registry iterates the live
    underlying set (the pre-3.14 WeakSet.__iter__ shape; 3.14+ copies
    self.data and hides the race, so the test forces the unsafe form to pin
    the guarantee on every supported interpreter). The snapshot's iterator is
    suspended after its first item - underlying set iterator already live -
    until the main thread releases it, so a mutator thread's discard provably
    lands strictly between two next() calls on the unlocked implementation
    and the hook raises. The fixed implementation holds the registry leaf
    lock for the whole snapshot, so the mutator stays parked on that lock,
    the wait for it times out, and the outcome below is schedule-independent.
    """

    def connected_interface() -> tuple[StreamInterface, MagicMock]:
        iface = StreamInterface(noProto=True, connectNow=False)
        stream = MagicMock()
        stream.read.return_value = b""
        iface.stream = stream
        iface.connect()
        return iface, stream

    iface_one, stream_one = connected_interface()
    iface_two, stream_two = connected_interface()
    iter_started = threading.Event()
    release_iter = threading.Event()
    discard_landed = threading.Event()

    class SuspendedLiveIterationWeakSet(weakref.WeakSet["StreamInterface"]):
        """WeakSet iterating the live data set, parked after the first item."""

        data: set["weakref.ref[StreamInterface]"]

        def __iter__(self) -> Generator["StreamInterface", None, None]:
            def live_items() -> Generator["StreamInterface", None, None]:
                for itemref in self.data:
                    item = itemref()
                    if item is not None:
                        yield item

            inner = live_items()
            iter_started.set()
            first = next(inner)
            yield first
            release_iter.wait(timeout=10.0)
            yield from inner

    instrumented = SuspendedLiveIterationWeakSet([iface_one, iface_two])
    monkeypatch.setattr(
        stream_interface_module, "_open_stream_interfaces", instrumented
    )

    def mutate_registry() -> None:
        _untrack_open_stream_interface(iface_one)
        discard_landed.set()

    errors: list[Exception] = []

    def run_hook() -> None:
        try:
            _close_open_stream_interfaces_at_exit()
        except Exception as exc:  # captured on purpose; re-raised by asserts
            errors.append(exc)

    hook_thread = threading.Thread(target=run_hook, daemon=True)
    mutator_thread = threading.Thread(target=mutate_registry, daemon=True)
    hook_thread.start()
    assert iter_started.wait(timeout=5.0)
    mutator_thread.start()
    discard_landed.wait(timeout=0.5)
    release_iter.set()
    hook_thread.join(timeout=10.0)
    mutator_thread.join(timeout=10.0)

    assert not hook_thread.is_alive()
    assert not mutator_thread.is_alive()
    assert errors == []
    stream_one.close.assert_called()
    stream_two.close.assert_called()


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_untrack_reenters_registry_lock_from_critical_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The registry lock tolerates same-thread re-entry from a critical section.

    An application's signal handler runs on the main thread between
    bytecodes, so it can interrupt a registry critical section (WeakSet.add
    and WeakSet.discard are Python code) and call interface.close(), whose
    _untrack_open_stream_interface() re-acquires the same lock on the same
    thread. The instrumented registry triggers exactly that re-entry from
    inside discard() on a helper thread. A plain Lock would park the helper
    forever, so the outer call is joined with a timeout and the test fails
    instead of hanging the run.
    """
    iface_one = StreamInterface(noProto=True, connectNow=False)
    iface_two = StreamInterface(noProto=True, connectNow=False)
    reentered = threading.Event()

    class ReenteringWeakSet(weakref.WeakSet["StreamInterface"]):
        """WeakSet whose discard() re-enters the registry's discard path."""

        def discard(self, item: "StreamInterface") -> None:
            if not reentered.is_set():
                reentered.set()
                _untrack_open_stream_interface(iface_two)
            super().discard(item)

    monkeypatch.setattr(
        stream_interface_module, "_open_stream_interfaces", ReenteringWeakSet()
    )
    outer_finished = threading.Event()

    def outer_untrack() -> None:
        _untrack_open_stream_interface(iface_one)
        outer_finished.set()

    helper = threading.Thread(target=outer_untrack, daemon=True)
    helper.start()
    try:
        assert outer_finished.wait(timeout=10.0)
        assert reentered.is_set()
        assert iface_one not in stream_interface_module._open_stream_interfaces
        assert iface_two not in stream_interface_module._open_stream_interfaces
    finally:
        helper.join(timeout=1.0)

    assert not helper.is_alive()


@pytest.mark.unit
def test_normal_interpreter_exit_sends_disconnect_and_closes_stream() -> None:
    """Exercise the registered hook during real interpreter shutdown."""
    code = textwrap.dedent("""
        import io

        from meshtastic.protobuf import mesh_pb2
        from meshtastic.stream_interface import START1, START2, StreamInterface

        payload = mesh_pb2.ToRadio(disconnect=True).SerializeToString()
        disconnect = bytes([START1, START2, 0, len(payload)]) + payload

        class ProbeStream(io.BytesIO):
            def close(self):
                if not self.closed:
                    if self.getvalue().endswith(disconnect):
                        print('disconnect-written', flush=True)
                    print('stream-closed', flush=True)
                super().close()

        interface = StreamInterface(noProto=True, connectNow=False)
        interface.stream = ProbeStream()
        interface.connect()
        # Skip the protocol handshake, but exercise its real disconnect write.
        interface.noProto = False
        print('body-finished', flush=True)
        """)
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "body-finished",
        "disconnect-written",
        "stream-closed",
    ], result.stderr
    assert "Failed to start" not in result.stderr
    assert "Timed out after" not in result.stderr


FORK_EXIT_PROBE_CODE = textwrap.dedent("""
    import io
    import os
    import sys

    from meshtastic.protobuf import mesh_pb2
    from meshtastic.stream_interface import START1, START2, StreamInterface

    payload = mesh_pb2.ToRadio(disconnect=True).SerializeToString()
    disconnect = bytes([START1, START2, 0, len(payload)]) + payload
    write_fd = int(os.environ['MTJK_EXIT_CLOSE_PROBE_FD'])

    class ProbeStream(io.BytesIO):
        def write(self, data):
            os.write(write_fd, bytes(data))
            return super().write(data)

        def close(self):
            if not self.closed:
                print('probe-close %d' % os.getpid(), flush=True)
            super().close()

    interface = StreamInterface(noProto=True, connectNow=False)
    interface.stream = ProbeStream()
    interface.connect()
    # Skip the protocol handshake, but exercise its real disconnect write.
    interface.noProto = False
    print('parent-pid %d' % os.getpid(), flush=True)
    fork_result = os.fork()
    if fork_result == 0:
        # The child inherits the registry, the registered atexit hook and
        # the parent's stream, then exits normally without touching the
        # interface.
        print('child-exiting', flush=True)
        sys.exit(0)
    os.waitpid(fork_result, 0)
    print('parent-still-open', flush=True)
    """)


@pytest.mark.unit
@pytest.mark.skipif(
    not hasattr(os, "fork") or not hasattr(os, "register_at_fork"),
    reason="requires os.fork and os.register_at_fork",
)
def test_forked_child_does_not_close_parents_interface() -> None:
    """A forked child exiting normally must not close the parent's interface.

    The child inherits the registry, the registered atexit hook, and the
    parent's stream. Without a post-fork registry reset, the child's normal
    exit runs the inherited hook and writes the disconnect frame on the
    shared transport, breaking the parent's session. The probe stream
    mirrors every write onto a pipe shared with this test process, so
    exactly one disconnect frame (the parent's exit close) must arrive, and
    only the parent may close the probe stream.
    """
    from meshtastic.protobuf import mesh_pb2
    from meshtastic.stream_interface import START1, START2

    payload = mesh_pb2.ToRadio(disconnect=True).SerializeToString()
    disconnect = bytes([START1, START2, 0, len(payload)]) + payload
    read_fd, write_fd = os.pipe()
    pipe_data = b""
    result: subprocess.CompletedProcess[str] | None = None
    try:
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-c", FORK_EXIT_PROBE_CODE],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                pass_fds=(write_fd,),
                env={**os.environ, "MTJK_EXIT_CLOSE_PROBE_FD": str(write_fd)},
            )
        finally:
            os.close(write_fd)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(read_fd, 4096)
            if not chunk:
                break
            chunks.append(chunk)
        pipe_data = b"".join(chunks)
    finally:
        os.close(read_fd)

    assert result is not None
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert "child-exiting" in lines, lines
    assert "parent-still-open" in lines, lines
    parent_pid = next(
        line.split()[-1] for line in lines if line.startswith("parent-pid ")
    )
    close_pids = [line.split()[-1] for line in lines if line.startswith("probe-close")]
    assert close_pids == [parent_pid], lines
    assert pipe_data.count(disconnect) == 1, pipe_data
    assert pipe_data.endswith(disconnect), pipe_data


class _RecordingStream:
    """Minimal stream that records writes and the thread that closed it."""

    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.close_threads: list[str] = []
        self.closed = False

    def write(self, data: bytes) -> int:
        if self.closed:
            raise OSError("write on closed stream")
        self.written.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        """Accept the transport flush contract without buffering state."""

    def read(self, length: int) -> bytes:
        """Report an idle device so the reader loop parks in its backoff."""
        return b""

    def close(self) -> None:
        if not self.closed:
            self.close_threads.append(threading.current_thread().name)
            self.closed = True


class _CloseFailsOnceStream:
    """Stream whose first close() raises outside STREAM_CLOSE_EXCEPTIONS."""

    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.close_calls = 0

    def write(self, data: bytes) -> int:
        self.written.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        """Accept the transport flush contract without buffering state."""

    def read(self, length: int) -> bytes:
        """Report an idle device so the reader loop parks in its backoff."""
        return b""

    def close(self) -> None:
        self.close_calls += 1
        if self.close_calls == 1:
            raise RuntimeError("transport close failed")


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_reader_teardown_during_close_keeps_disconnect_frame() -> None:
    """A reader that tears down mid-close must not drop the disconnect frame.

    ``_shared_close()`` publishes the shutdown intent before delegating to
    ``MeshInterface.close()``, so the reader thread can observe ``_wantExit``
    and run ``_disconnected()`` while close() is still preparing the
    disconnect write. Transport teardown belongs to the close path: a reader
    that closes and clears the stream first makes the write raise
    ``StreamClosedError``, which close() swallows at debug level, and the
    radio keeps the session open.
    """
    from ..mesh_interface import MeshInterface
    from ..protobuf import mesh_pb2
    from ..stream_interface import START1, START2

    payload = mesh_pb2.ToRadio(disconnect=True).SerializeToString()
    disconnect = bytes([START1, START2, 0, len(payload)]) + payload

    stream = _RecordingStream()
    iface = StreamInterface(noProto=True, connectNow=False)
    iface.stream = stream
    iface.connect()
    iface.noProto = False
    iface._stable_path = "/dev/serial/by-id/radio"
    reader = iface._rxThread
    assert reader is not None and reader.is_alive()

    original_send_disconnect = MeshInterface._send_disconnect

    def send_disconnect_after_reader_teardown(self: StreamInterface) -> None:
        # Force the race the exit hook can hit: the reader has already seen the
        # published shutdown intent and finishes its teardown before the write.
        thread = getattr(self, "_rxThread", None)
        if thread is not None:
            thread.join(timeout=5)
            # A reader that is still alive has not established the ordering this
            # test exists to exercise; without this the frame would be written
            # before the reader's teardown and the assertions could still pass.
            assert (
                not thread.is_alive()
            ), "reader did not finish its teardown before the disconnect write"
        original_send_disconnect(self)

    try:
        with patch.object(
            MeshInterface, "_send_disconnect", send_disconnect_after_reader_teardown
        ):
            iface.close()
    finally:
        if reader.is_alive():
            reader.join(timeout=5)

    assert b"".join(stream.written).count(disconnect) == 1, stream.written
    assert stream.written[-1] == disconnect, stream.written
    assert iface._stable_path is None
    assert stream.close_threads == [
        threading.current_thread().name
    ], stream.close_threads


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_failed_transport_close_releases_gate_and_stream() -> None:
    """A transport teardown that raises must not wedge the interface.

    ``_shared_close()`` clears the close gate after its teardown call, and
    ``_close_stream_safely()`` clears the handle after the backend close, so an
    error outside ``STREAM_CLOSE_EXCEPTIONS`` skips both resets. A gate that
    stays set turns a later close() into a silent no-op, makes connect() warn
    and ignore, and leaves the transport open on an unexpected disconnect.
    """
    stream = _CloseFailsOnceStream()
    iface = StreamInterface(noProto=True, connectNow=False)
    iface.stream = stream
    iface.connect()
    reader = iface._rxThread

    try:
        with pytest.raises(RuntimeError, match="transport close failed"):
            iface.close()

        assert iface._stream_close_in_progress is False
        assert iface.stream is None
        assert stream.close_calls == 1
    finally:
        if reader is not None and reader.is_alive():
            reader.join(timeout=5)


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_close_after_failed_transport_close_still_runs() -> None:
    """A wedged gate must not turn a later close() into a silent no-op."""
    from ..mesh_interface import MeshInterface

    stream = _CloseFailsOnceStream()
    iface = StreamInterface(noProto=True, connectNow=False)
    iface.stream = stream
    iface.connect()
    reader = iface._rxThread

    try:
        with pytest.raises(RuntimeError, match="transport close failed"):
            iface.close()

        with patch.object(MeshInterface, "close", autospec=True) as super_close:
            iface.close()

        assert super_close.called
    finally:
        if reader is not None and reader.is_alive():
            reader.join(timeout=5)


@pytest.mark.unit
def test_import_does_not_register_exit_hook() -> None:
    """Importing the library in a fresh interpreter registers no atexit hook."""
    code = (
        "import meshtastic.stream_interface as si; "
        "assert not si._exit_close_hook_state.registered, "
        "'hook registered on import'; "
        "print('hook-not-registered')"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "hook-not-registered" in result.stdout
