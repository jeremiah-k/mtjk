"""Offline unit tests for the one-shot TCP connection example.

The example waits a bounded time for the pubsub connection callback, prints
the local radio info once, closes the interface exactly once in the owning
scope, unsubscribes in a ``finally`` block, and reports a missed callback
with a deterministic exit code. These tests drive its ``main`` against a
private pubsub topic tree and a fake interface, so no hardware, network,
``examples`` marker, or process-global topic tree state is involved.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Literal

import pytest
from pubsub.core.publisher import Publisher

_EXAMPLE_PATH = (
    Path(__file__).resolve().parents[2] / "examples" / "tcp_connection_info_once.py"
)
_EXAMPLE_MODULE_NAME = "tests_tcp_connection_info_once_example"
_CONNECTION_TOPIC = "meshtastic.connection.established"

# Generous budget used only to detect a callback that never fires.
_WAIT_BUDGET_SEC = 5.0
# Short probe for timeout paths: the event is never set in those tests, so
# the wait duration is deterministic regardless of machine load.
_TIMEOUT_PROBE_SEC = 0.2

_ANNOUNCE_MODE = Literal["thread", "immediate", "silent"]


class _PrivatePub:
    """Stand-in for the pub module backed by a private topic tree."""

    def __init__(self) -> None:
        self._publisher = Publisher()

    def subscribe(self, listener: Callable[..., None], topic: str) -> None:
        """Subscribe a listener on the private tree."""
        self._publisher.subscribe(listener, topic)

    def unsubscribe(self, listener: Callable[..., None], topic: str) -> None:
        """Unsubscribe a listener from the private tree."""
        self._publisher.unsubscribe(listener, topic)

    def sendMessage(self, topic: str, **payload: Any) -> None:
        """Publish a message on the private tree."""
        self._publisher.sendMessage(topic, **payload)

    def publish_connection(self, interface: object) -> None:
        """Publish the established event the way the runtime does."""
        self.sendMessage(_CONNECTION_TOPIC, interface=interface)

    def listener_count(self, topic: str) -> int:
        """Return the number of listeners on a topic of the private tree."""
        managed = self._publisher.getTopicMgr().getTopic(topic, okIfNone=True)
        if managed is None:
            return 0
        # pubsub's duplicated Topic class definition hides this counter from
        # static analysis.
        return int(managed.getNumListeners())  # type: ignore[attr-defined]


class _FakeTCPInterface:
    """TCPInterface double that records closes and may announce connection."""

    def __init__(
        self,
        hostname: str,
        pub_shim: _PrivatePub,
        announce: _ANNOUNCE_MODE,
    ) -> None:
        """Store identity, radio info, and optionally start the announcer."""
        self.hostname = hostname
        self.myInfo = "fake-radio-info"
        self.close_count = 0
        self._pub_shim = pub_shim
        self._announcer: threading.Thread | None = None
        if announce == "immediate":
            self._pub_shim.publish_connection(self)
        elif announce == "thread":
            self._announcer = threading.Thread(
                target=self._announce, name="fake-connection-publisher"
            )
            self._announcer.start()

    def _announce(self) -> None:
        """Publish the established event for this fake interface."""
        self._pub_shim.publish_connection(self)

    def close(self) -> None:
        """Record the close call."""
        self.close_count += 1

    def join_announcer(self, timeout: float) -> bool:
        """Join the announcer thread and report whether it finished."""
        if self._announcer is None:
            return True
        self._announcer.join(timeout=timeout)
        return not self._announcer.is_alive()


def _load_example() -> ModuleType:
    """Load the one-shot connection example as a module."""
    spec = importlib.util.spec_from_file_location(_EXAMPLE_MODULE_NAME, _EXAMPLE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install_fake(
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    pub_shim: _PrivatePub,
    announce: _ANNOUNCE_MODE,
) -> list[_FakeTCPInterface]:
    """Replace the example's interface class with a recording fake."""
    instances: list[_FakeTCPInterface] = []

    def fake_tcp_interface(hostname: str) -> _FakeTCPInterface:
        """Construct one fake interface and track it."""
        instance = _FakeTCPInterface(hostname, pub_shim, announce)
        instances.append(instance)
        return instance

    monkeypatch.setattr(module, "TCPInterface", fake_tcp_interface)
    monkeypatch.setattr(module, "pub", pub_shim)
    return instances


def test_delayed_callback_prints_once_and_closes_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A callback delivered after main starts waiting prints once and closes once."""
    module = _load_example()
    pub_shim = _PrivatePub()
    monkeypatch.setattr(module, "CONNECTION_WAIT_TIMEOUT_SEC", _WAIT_BUDGET_SEC)
    instances = _install_fake(monkeypatch, module, pub_shim, "thread")
    monkeypatch.setattr(sys, "argv", ["tcp_connection_info_once.py", "radio-host"])

    assert module.main() == 0

    try:
        assert instances[0].join_announcer(_WAIT_BUDGET_SEC)
        assert capsys.readouterr().out.count("fake-radio-info") == 1
        assert instances[0].close_count == 1
        assert pub_shim.listener_count(_CONNECTION_TOPIC) == 0
    finally:
        instances[0].join_announcer(_WAIT_BUDGET_SEC)


def test_absent_callback_times_out_with_deterministic_exit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A callback that never arrives yields the timeout exit code and a stderr line."""
    module = _load_example()
    pub_shim = _PrivatePub()
    monkeypatch.setattr(module, "CONNECTION_WAIT_TIMEOUT_SEC", _TIMEOUT_PROBE_SEC)
    instances = _install_fake(monkeypatch, module, pub_shim, "silent")
    monkeypatch.setattr(sys, "argv", ["tcp_connection_info_once.py", "radio-host"])

    assert module.main() == module.TIMEOUT_EXIT_CODE

    captured = capsys.readouterr()
    assert captured.out.count("fake-radio-info") == 0
    assert "timed out" in captured.err
    assert instances[0].close_count == 1
    assert pub_shim.listener_count(_CONNECTION_TOPIC) == 0


def test_failed_connection_reports_error_and_keeps_single_exit_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed connect reports the error and leaves nothing subscribed."""
    module = _load_example()
    pub_shim = _PrivatePub()

    def failing_tcp_interface(hostname: str) -> _FakeTCPInterface:
        """Reject every connect attempt."""
        raise OSError(f"refused {hostname}")

    monkeypatch.setattr(module, "TCPInterface", failing_tcp_interface)
    monkeypatch.setattr(module, "pub", pub_shim)
    monkeypatch.setattr(sys, "argv", ["tcp_connection_info_once.py", "radio-host"])

    assert module.main() == 1

    assert "Could not connect" in capsys.readouterr().err
    assert pub_shim.listener_count(_CONNECTION_TOPIC) == 0


def test_main_twice_clears_state_between_calls(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A second run neither inherits a stale event nor skips its own wait."""
    module = _load_example()
    pub_shim = _PrivatePub()
    monkeypatch.setattr(module, "CONNECTION_WAIT_TIMEOUT_SEC", _TIMEOUT_PROBE_SEC)
    monkeypatch.setattr(sys, "argv", ["tcp_connection_info_once.py", "radio-host"])

    first_instances = _install_fake(monkeypatch, module, pub_shim, "immediate")
    first_result = module.main()

    second_instances = _install_fake(monkeypatch, module, pub_shim, "silent")
    second_result = module.main()

    assert first_result == 0
    assert second_result == module.TIMEOUT_EXIT_CODE
    captured = capsys.readouterr()
    assert captured.out.count("fake-radio-info") == 1
    assert "timed out" in captured.err
    assert first_instances[0].close_count == 1
    assert second_instances[0].close_count == 1
    assert pub_shim.listener_count(_CONNECTION_TOPIC) == 0


@pytest.mark.parametrize("own_event", [True, False])
def test_constructor_events_match_only_the_owned_interface(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    own_event: bool,
) -> None:
    """Ignore unrelated interfaces and print once for repeated announcements."""
    module = _load_example()
    pub_shim = _PrivatePub()
    radio = _FakeTCPInterface("owned", pub_shim, "silent")

    def connect(_host: str) -> _FakeTCPInterface:
        """Announce connections synchronously before returning the interface."""
        pub_shim.publish_connection(object())
        if own_event:
            pub_shim.publish_connection(radio)
            pub_shim.publish_connection(radio)
        return radio

    monkeypatch.setattr(module, "pub", pub_shim)
    monkeypatch.setattr(module, "TCPInterface", connect)
    monkeypatch.setattr(module, "CONNECTION_WAIT_TIMEOUT_SEC", 0)
    monkeypatch.setattr(sys, "argv", ["tcp_connection_info_once.py", "owned"])

    assert module.main() == (0 if own_event else module.TIMEOUT_EXIT_CODE)
    assert capsys.readouterr().out.splitlines() == (
        ["fake-radio-info"] if own_event else []
    )
    assert radio.close_count == 1
    assert pub_shim.listener_count(_CONNECTION_TOPIC) == 0


def test_close_failure_unsubscribes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed close is reported without retaining a topic listener."""
    module = _load_example()
    pub_shim = _PrivatePub()

    def fail_close(self: _FakeTCPInterface) -> None:
        self.close_count += 1
        raise OSError("close failed")

    monkeypatch.setattr(_FakeTCPInterface, "close", fail_close)
    instances = _install_fake(monkeypatch, module, pub_shim, "immediate")
    monkeypatch.setattr(sys, "argv", ["tcp_connection_info_once.py", "radio-host"])

    assert module.main() == 1
    assert "close failed" in capsys.readouterr().err
    assert instances[0].close_count == 1
    assert pub_shim.listener_count(_CONNECTION_TOPIC) == 0
