"""Edge coverage tests for tunnel initialization branches.

This module intentionally lives under ``tests/`` (not ``meshtastic/tests``)
to mirror the historical split of tunnel coverage; it verifies Tunnel wiring
against a fake LinuxTunDevice when protocol handling is enabled.
"""

import platform
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from pubsub import pub

from meshtastic import mt_config
from meshtastic import tunnel as tunnel_module


def _lock_is_held(lock: threading.Lock) -> bool:
    """Return whether a non-reentrant lock is currently held by any thread."""
    acquired = lock.acquire(blocking=False)
    if acquired:
        lock.release()
    return not acquired


@pytest.mark.unit
def test_tunnel_receive_writes_tun_device_outside_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The receive path must reach the TUN device with both tunnel locks free."""
    write_lock_states: list[tuple[bool, bool]] = []
    database_lock = threading.Lock()

    class _RecordingTunDevice:
        """Fake TUN adapter that records the lock state during writes."""

        def __init__(self, *, name: str) -> None:
            _ = name

        def up(self) -> None:
            """Bring up the fake device."""

        def ifconfig(self, *, address: str, netmask: str, mtu: int) -> None:
            """Configure the fake device."""
            _ = (address, netmask, mtu)

        def write(self, payload: bytes) -> None:
            """Record both lock states visible while a payload is written."""
            write_lock_states.append(
                (
                    _lock_is_held(database_lock),
                    _lock_is_held(tunnel_module._tunnel_lock),
                )
            )

        def close(self) -> None:
            """Close the fake device."""

    class _FakeThread:
        def start(self) -> None:
            """Record no real reader thread."""

        def join(self, timeout: float | None = None) -> None:
            _ = timeout

        def is_alive(self) -> bool:
            return False

    monkeypatch.setattr(tunnel_module, "LinuxTunDevice", _RecordingTunDevice)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        threading,
        "Thread",
        lambda *_args, **_kwargs: _FakeThread(),
    )
    monkeypatch.setattr(pub, "subscribe", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        pub,
        "unsubscribe",
        lambda *_args, **_kwargs: None,
    )

    iface = SimpleNamespace(
        myInfo=SimpleNamespace(my_node_num=1),
        nodes={},
        noProto=False,
        sendData=lambda *_args, **_kwargs: None,
        _node_db_lock=database_lock,
    )

    tunnel = None
    try:
        tunnel = tunnel_module.Tunnel(iface)
        packet: dict[str, Any] = {
            "from": 999,
            "decoded": {
                "payload": (
                    b"\x45\x00\x00\x28\x00\x00\x00\x00\x40\x01"
                    b"\x00\x00\x0a\x73\x01\x01\x0a\x73\x02\x02\x00\x00\x00\x00"
                )
            },
        }
        tunnel_module.onTunnelReceive(packet, iface)
    finally:
        if tunnel is not None:
            tunnel.close()
        mt_config.reset()

    assert write_lock_states == [(False, False)]


@pytest.mark.unit
def test_tunnel_initialization_creates_tun_device_when_proto_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tunnel should create/configure the TUN device when noProto is disabled."""
    tun_events: list[tuple[object, ...]] = []

    class _FakeTunDevice:
        def __init__(self, *, name: str) -> None:
            tun_events.append(("init", name))

        def up(self) -> None:
            tun_events.append(("up",))

        def ifconfig(self, *, address: str, netmask: str, mtu: int) -> None:
            tun_events.append(("ifconfig", address, netmask, mtu))

        def close(self) -> None:
            tun_events.append(("close",))

    class _FakeThread:
        def start(self) -> None:
            tun_events.append(("thread-start",))

        def join(self, timeout: float | None = None) -> None:
            _ = timeout

        def is_alive(self) -> bool:
            return False

    monkeypatch.setattr(tunnel_module, "LinuxTunDevice", _FakeTunDevice)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        threading,
        "Thread",
        lambda *_args, **_kwargs: _FakeThread(),
    )
    monkeypatch.setattr(pub, "subscribe", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        pub,
        "unsubscribe",
        lambda *_args, **_kwargs: None,
    )

    iface = SimpleNamespace(
        myInfo=SimpleNamespace(my_node_num=2475227164),
        nodes={},
        noProto=False,
        sendData=lambda *_args, **_kwargs: None,
    )

    tunnel = None
    try:
        tunnel = tunnel_module.Tunnel(iface)
        assert ("init", "mesh") in tun_events
        assert ("up",) in tun_events
        assert (
            "ifconfig",
            "10.115.248.28",
            "255.255.0.0",
            tunnel_module.TUN_MTU,
        ) in tun_events
        assert ("thread-start",) in tun_events
    finally:
        if tunnel is not None:
            tunnel.close()
        mt_config.reset()
