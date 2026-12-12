"""Meshtastic unit tests for tunnel.py."""

import argparse
import logging
import re
import sys
import threading
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from meshtastic import mt_config

from .. import tunnel as tunnel_module
from ..mesh_interface import MeshInterface
from ..protobuf import mesh_pb2, portnums_pb2
from ..tcp_interface import TCPInterface
from ..tunnel import TUN_MTU, Tunnel, onTunnelReceive

pytestmark = pytest.mark.usefixtures("platform_socket_mocks")

# Custom logging level for trace-level logs
LOG_TRACE = 5

# Generous budget used only to detect a stalled coordinator thread in tests.
_COORDINATION_TIMEOUT_SECONDS = 5.0


@pytest.fixture(autouse=True)
def reset_tunnel_mt_config_state() -> Generator[None, None, None]:
    """Reset mt_config module state before and after each tunnel test."""

    def _close_active_tunnel() -> None:
        tunnel = mt_config.tunnel_instance
        if tunnel is not None:
            tunnel.close()

    _close_active_tunnel()
    mt_config.reset()
    yield
    _close_active_tunnel()
    mt_config.reset()


@contextmanager
def _managed_tunnel(iface: MeshInterface) -> Generator[Tunnel, None, None]:
    """Yield a Tunnel and ensure close() is always called."""
    tun = Tunnel(iface)
    try:
        yield tun
    finally:
        tun.close()


def _lock_is_held(lock: threading.Lock) -> bool:
    """Return whether a non-reentrant lock is currently held by any thread."""
    acquired = lock.acquire(blocking=False)
    if acquired:
        lock.release()
    return not acquired


class _LockAwareNodeMap:
    """Node mapping double that only iterates under the node database lock.

    Iteration walks the live dictionary, so an interleaved insertion raises
    the same RuntimeError the receive path can trigger against the real
    mapping, and every read first requires the database lock the production
    scan must hold.
    """

    def __init__(self, lock: threading.Lock) -> None:
        """Store the database lock the scan is expected to hold."""
        self._lock = lock
        self._entries: dict[str, dict[str, Any]] = {}
        self.iteration_started = threading.Event()

    def seed(self, entries: dict[str, dict[str, Any]]) -> None:
        """Populate the mapping before the tunnel resolves destinations."""
        self._entries = dict(entries)

    def insert(self, key: str, node: dict[str, Any]) -> None:
        """Insert one entry while holding the database lock."""
        with self._lock:
            self._entries[key] = node

    def __bool__(self) -> bool:
        """Report whether the mapping contains node records."""
        return bool(self._entries)

    def values(self) -> Iterator[dict[str, Any]]:
        """Iterate the live mapping, requiring the database lock to be held."""
        if not _lock_is_held(self._lock):
            raise AssertionError(
                "nodes.values() scanned without the node database lock held"
            )
        self.iteration_started.set()
        return iter(self._entries.values())


def _tunnel_iface_with_node_map(
    node_map: _LockAwareNodeMap,
    lock: threading.Lock,
) -> SimpleNamespace:
    """Build a minimal no-proto interface double around a node mapping double."""
    return SimpleNamespace(
        myInfo=SimpleNamespace(my_node_num=1),
        nodes=node_map,
        noProto=True,
        _node_db_lock=lock,
    )


@pytest.mark.unit
def test_Tunnel_on_non_linux_system(
    platform_socket_mocks: tuple[MagicMock, MagicMock],
) -> None:
    """Test that we cannot instantiate a Tunnel on a non Linux system."""
    mock_platform_system, _ = platform_socket_mocks
    mock_platform_system.return_value = "notLinux"
    iface = TCPInterface(hostname="localhost", noProto=True)
    try:
        with pytest.raises(Tunnel.TunnelError) as pytest_wrapped_e:
            Tunnel(iface)
    finally:
        iface.close()
    assert issubclass(pytest_wrapped_e.type, Tunnel.TunnelError)


@pytest.mark.unit
def test_tunnel_mtu_tracks_mesh_data_payload_contract() -> None:
    """Tunnel MTU should use the generated maximum Data.payload size."""
    assert TUN_MTU == mesh_pb2.Constants.DATA_PAYLOAD_LEN == 233


@pytest.mark.unit
def test_tunnel_sends_full_mtu_payload_without_extra_framing(
    iface_with_nodes: MeshInterface,
) -> None:
    """A maximum-MTU IP packet should be passed unchanged as Data.payload."""
    iface = iface_with_nodes
    iface.noProto = True
    iface.sendData = MagicMock()  # type: ignore[method-assign]
    payload = bytes(TUN_MTU)

    with _managed_tunnel(iface) as tun:
        tun._send_packet(b"\x00\x00\xff\xff", payload)

    iface.sendData.assert_called_once_with(
        payload,
        "^all",
        portnums_pb2.IP_TUNNEL_APP,
        wantAck=False,
    )


@pytest.mark.unit
def test_Tunnel_without_interface() -> None:
    """Test that we can not instantiate a Tunnel without a valid interface."""
    with pytest.raises(Tunnel.TunnelError) as pytest_wrapped_e:
        Tunnel(None)
    assert pytest_wrapped_e.type == Tunnel.TunnelError


@pytest.mark.unitslow
def test_Tunnel_with_interface(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """Test that Tunnel initializes with a valid interface and registers itself."""
    iface = iface_with_nodes
    assert iface.myInfo is not None
    iface.myInfo.my_node_num = 2475227164
    with caplog.at_level(logging.WARNING):
        with _managed_tunnel(iface) as tun:
            assert tun == mt_config.tunnel_instance
    assert re.search(r"Not creating a TUN device", caplog.text, re.MULTILINE)
    assert re.search(r"Not starting TUN reader", caplog.text, re.MULTILINE)


@pytest.mark.unit
def test_tunnel_creates_tun_device_when_proto_enabled(
    platform_socket_mocks: tuple[MagicMock, MagicMock],
    iface_with_nodes: MeshInterface,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tunnel should create and configure the TUN device when protocol handling is enabled."""
    mock_platform_system, _ = platform_socket_mocks
    mock_platform_system.return_value = "Linux"
    iface = iface_with_nodes
    assert iface.myInfo is not None
    iface.myInfo.my_node_num = 2475227164
    iface.noProto = False
    events: list[tuple[object, ...]] = []

    class _FakeTunDevice:
        def __init__(self, *, name: str) -> None:
            """Record TUN device construction."""
            events.append(("init", name))

        def up(self) -> None:
            """Record interface bring-up."""
            events.append(("up",))

        def ifconfig(self, *, address: str, netmask: str, mtu: int) -> None:
            """Record interface configuration arguments."""
            events.append(("ifconfig", address, netmask, mtu))

        def close(self) -> None:
            """Record device close calls."""
            events.append(("close",))

    class _FakeThread:
        def start(self) -> None:
            """Record thread start without launching target code."""
            events.append(("thread-start",))

        def join(self, timeout: float | None = None) -> None:
            """Accept join calls from tunnel shutdown."""
            _ = timeout

        def is_alive(self) -> bool:
            """Report the fake thread as already stopped."""
            return False

    monkeypatch.setattr("meshtastic.tunnel.LinuxTunDevice", _FakeTunDevice)
    monkeypatch.setattr(
        "meshtastic.tunnel.threading.Thread",
        lambda *_args, **_kwargs: _FakeThread(),
    )
    monkeypatch.setattr(
        "meshtastic.tunnel.pub.unsubscribe",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "meshtastic.tunnel.pub.subscribe", lambda *_args, **_kwargs: None
    )

    with _managed_tunnel(iface) as tun:
        assert tun.tun is not None

    assert ("init", "mesh") in events
    assert ("up",) in events
    assert ("ifconfig", "10.115.248.28", "255.255.0.0", TUN_MTU) in events
    assert ("thread-start",) in events
    assert ("close",) in events


@pytest.mark.unitslow
def test_onTunnelReceive_from_ourselves(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test onTunnelReceive."""
    iface = iface_with_nodes
    assert iface.myInfo is not None
    iface.myInfo.my_node_num = 2475227164
    monkeypatch.setattr(sys, "argv", [""])
    monkeypatch.setattr(mt_config, "args", argparse.Namespace())
    packet = {"decoded": {"payload": "foo"}, "from": 2475227164}
    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface):
            onTunnelReceive(packet, iface)
    assert re.search(r"in onTunnelReceive", caplog.text, re.MULTILINE)
    assert re.search(r"Ignoring message we sent", caplog.text, re.MULTILINE)


@pytest.mark.unit
def test_onTunnelReceive_from_someone_else(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test onTunnelReceive."""
    iface = iface_with_nodes
    assert iface.myInfo is not None
    iface.myInfo.my_node_num = 2475227164
    monkeypatch.setattr(sys, "argv", [""])
    monkeypatch.setattr(mt_config, "args", argparse.Namespace())
    packet = {"decoded": {"payload": "foo"}, "from": 123}
    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface):
            onTunnelReceive(packet, iface)
    assert re.search(r"in onTunnelReceive", caplog.text, re.MULTILINE)


@pytest.mark.unit
def test_onTunnelReceive_ignores_packet_when_myinfo_unavailable(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """Tunnel receive should safely ignore packets until iface.myInfo is available."""
    iface = iface_with_nodes
    packet = {"decoded": {"payload": b"abc"}, "from": 123}

    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            iface.myInfo = None
            tun.onReceive(packet)

    assert "Ignoring tunnel packet because iface.myInfo is unavailable" in caplog.text


@pytest.mark.unit
def test_onTunnelReceive_ignores_invalid_decoded_or_payload(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """Tunnel receive should reject malformed decoded/payload packet shapes."""
    iface = iface_with_nodes
    assert iface.myInfo is not None
    iface.myInfo.my_node_num = 2475227164

    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            tun.onReceive({"decoded": "not-a-dict", "from": 123})
            tun.onReceive({"decoded": {"payload": "not-bytes"}, "from": 123})

    assert "missing/invalid decoded field" in caplog.text
    assert "missing/invalid payload field" in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize(
    ("error", "expected_log"),
    [
        (OSError("device error"), "TUN write failed"),
        (BlockingIOError("queue full"), "TUN write skipped: kernel queue is full"),
    ],
)
def test_onTunnelReceive_logs_failed_tun_writes(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
    error: OSError,
    expected_log: str,
) -> None:
    """Tunnel receive distinguishes kernel backpressure from other write errors."""
    iface = iface_with_nodes
    assert iface.myInfo is not None
    iface.myInfo.my_node_num = 2475227164

    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            tun.iface.noProto = False
            tun.tun = MagicMock()
            tun.tun.write.side_effect = error
            tun._should_filter_packet = MagicMock(return_value=False)  # type: ignore[method-assign]
            tun.onReceive({"decoded": {"payload": b"\x45" * 20}, "from": 123})

    assert expected_log in caplog.text


@pytest.mark.unitslow
def test_should_filter_packet_random(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_should_filter_packet should allow unrecognized protocols by default."""
    iface = iface_with_nodes
    iface.noProto = True
    # random packet
    packet = b"1234567890123456789012345678901234567890"
    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            ignore = tun._should_filter_packet(packet)
            assert not ignore


@pytest.mark.unit
def test_should_filter_packet_short_header(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """Packets shorter than an IPv4 header should be dropped safely."""
    iface = iface_with_nodes
    iface.noProto = True
    packet = b"\x00" * 10
    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            ignore = tun._should_filter_packet(packet)
            assert ignore
    assert re.search(r"Ignoring short IP packet", caplog.text, re.MULTILINE)


@pytest.mark.unitslow
def test_should_filter_packet_in_blacklist(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_should_filter_packet should drop packets with blacklisted protocols."""
    iface = iface_with_nodes
    iface.noProto = True
    # faked IGMP
    packet = b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            ignore = tun._should_filter_packet(packet)
            assert ignore


@pytest.mark.unitslow
def test_should_filter_packet_icmp(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_should_filter_packet should allow ICMP packets and log forwarding details."""
    iface = iface_with_nodes
    iface.noProto = True
    # faked ICMP
    packet = b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            ignore = tun._should_filter_packet(packet)
            assert re.search(r"forwarding ICMP message", caplog.text, re.MULTILINE)
            assert not ignore


@pytest.mark.unit
def test_should_filter_packet_udp(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_should_filter_packet should allow non-blacklisted UDP packets."""
    iface = iface_with_nodes
    iface.noProto = True
    # faked UDP
    packet = b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x11\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            ignore = tun._should_filter_packet(packet)
            assert re.search(r"forwarding udp", caplog.text, re.MULTILINE)
            assert not ignore


@pytest.mark.unitslow
def test_should_filter_packet_udp_blacklisted(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_should_filter_packet should drop UDP packets targeting blocked ports."""
    iface = iface_with_nodes
    iface.noProto = True
    # faked UDP
    packet = b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x11\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x07\x6c\x07\x6c\x00\x00\x00"
    with caplog.at_level(LOG_TRACE):
        with _managed_tunnel(iface) as tun:
            ignore = tun._should_filter_packet(packet)
            assert re.search(r"ignoring blacklisted UDP", caplog.text, re.MULTILINE)
            assert ignore


@pytest.mark.unit
def test_should_filter_packet_tcp(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_should_filter_packet should allow non-blacklisted TCP packets."""
    iface = iface_with_nodes
    iface.noProto = True
    # faked TCP
    packet = b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x06\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            ignore = tun._should_filter_packet(packet)
            assert re.search(r"forwarding tcp", caplog.text, re.MULTILINE)
            assert not ignore


@pytest.mark.unitslow
def test_should_filter_packet_tcp_blacklisted(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_should_filter_packet should drop TCP packets targeting blocked ports."""
    iface = iface_with_nodes
    iface.noProto = True
    # faked TCP
    packet = b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x06\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x17\x0c\x17\x0c\x00\x00\x00"
    with caplog.at_level(LOG_TRACE):
        with _managed_tunnel(iface) as tun:
            ignore = tun._should_filter_packet(packet)
            assert re.search(r"ignoring blacklisted TCP", caplog.text, re.MULTILINE)
            assert ignore


@pytest.mark.unitslow
def test_ip_to_node_id_none(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_ip_to_node_id should return None for all-zero addresses."""
    iface = iface_with_nodes
    iface.noProto = True
    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            nodeid = tun._ip_to_node_id(b"\x00\x00\x00\x00")
            assert nodeid is None


@pytest.mark.unitslow
def test_ip_to_node_id_all(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_ip_to_node_id should map broadcast-style suffixes to '^all'."""
    iface = iface_with_nodes
    iface.noProto = True
    with caplog.at_level(logging.DEBUG):
        with _managed_tunnel(iface) as tun:
            nodeid = tun._ip_to_node_id(b"\x00\x00\xff\xff")
            assert nodeid == "^all"


@pytest.mark.unit
def test_tun_reader_forwards_unfiltered_packets(
    iface_with_nodes: MeshInterface,
) -> None:
    """_tun_reader should forward packets when filtering says they are allowed."""
    iface = iface_with_nodes
    iface.noProto = True
    with _managed_tunnel(iface) as tun:
        packet = b"\x45\x00\x00\x28\x00\x00\x00\x00\x40\x11\x00\x00\x0a\x73\x01\x01\x0a\x73\x02\x02"
        tap = MagicMock()
        tap.read.return_value = packet
        tun.tun = tap
        tun._should_filter_packet = MagicMock(return_value=False)  # type: ignore[method-assign]

        def _capture_and_stop(dest_addr: bytes, payload: bytes) -> None:
            assert payload == packet
            assert dest_addr == packet[16:20]
            tun._stop_event.set()

        tun._send_packet = MagicMock(side_effect=_capture_and_stop)  # type: ignore[method-assign]
        tun._tun_reader()
        tun._send_packet.assert_called_once()


@pytest.mark.unit
def test_tun_reader_stops_on_read_failure(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_tun_reader should log and stop when tap.read raises unexpectedly."""
    iface = iface_with_nodes
    iface.noProto = True
    with _managed_tunnel(iface) as tun:
        tap = MagicMock()
        tap.read.side_effect = OSError("read failed")
        tun.tun = tap
        with caplog.at_level(logging.ERROR):
            tun._tun_reader()
        assert "TUN reader terminating due to read failure" in caplog.text


@pytest.mark.unit
def test_tun_reader_exits_when_tun_is_unavailable(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_tun_reader should exit immediately when no active TUN device is present."""
    iface = iface_with_nodes
    iface.noProto = True
    with _managed_tunnel(iface) as tun:
        tun.tun = None
        with caplog.at_level(logging.DEBUG):
            tun._tun_reader()
        assert "TUN reader exiting: no active TUN device" in caplog.text


@pytest.mark.unit
def test_tun_reader_stops_quietly_when_stop_requested_during_read_error(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_tun_reader should break without error logging when stop was already requested."""
    iface = iface_with_nodes
    iface.noProto = True
    with _managed_tunnel(iface) as tun:
        tap = MagicMock()
        tap.read.side_effect = OSError("read failed while stopping")
        tun.tun = tap
        tun._stop_event.set()
        with caplog.at_level(logging.ERROR):
            tun._tun_reader()
        assert "TUN reader terminating due to read failure" not in caplog.text


@pytest.mark.unit
def test_ip_to_node_id_returns_none_when_nodes_unavailable(
    iface_with_nodes: MeshInterface,
) -> None:
    """_ip_to_node_id should return None when iface.nodes is missing/empty."""
    iface = iface_with_nodes
    iface.noProto = True
    iface.nodes = None
    with _managed_tunnel(iface) as tun:
        assert tun._ip_to_node_id(b"\x00\x00\x12\x34") is None


@pytest.mark.unit
def test_ip_to_node_id_short_destination_is_ignored(
    caplog: pytest.LogCaptureFixture,
    iface_with_nodes: MeshInterface,
) -> None:
    """_ip_to_node_id should ignore short destination addresses."""
    iface = iface_with_nodes
    iface.noProto = True
    with _managed_tunnel(iface) as tun:
        with caplog.at_level(logging.DEBUG):
            assert tun._ip_to_node_id(b"\x00\x01\x02") is None
        assert "Ignoring short destination address" in caplog.text


@pytest.mark.unit
def test_ip_to_node_id_returns_matching_user_id(
    iface_with_nodes: MeshInterface,
) -> None:
    """_ip_to_node_id should return user.id for matching node-number low bits."""
    iface = iface_with_nodes
    iface.noProto = True
    iface.nodes = {
        "!candidate": {"num": 0xABCD1234, "user": {"id": "!candidate"}},
        "!ignored": {"num": 0xABCD1111, "user": {"id": "!ignored"}},
    }
    with _managed_tunnel(iface) as tun:
        assert tun._ip_to_node_id(b"\x00\x00\x12\x34") == "!candidate"


@pytest.mark.unit
def test_ip_to_node_id_skips_nodes_without_integer_num(
    iface_with_nodes: MeshInterface,
) -> None:
    """_ip_to_node_id should ignore node entries that do not expose integer num values."""
    iface = iface_with_nodes
    iface.noProto = True
    with _managed_tunnel(iface) as tun:
        iface.nodes = {"!bad": {"num": "not-an-int", "user": {"id": "!bad"}}}
        assert tun._ip_to_node_id(b"\x00\x00\x12\x34") is None


@pytest.mark.unit
def test_tunnel_startup_snapshots_valid_addresses_before_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup and adapter lookup skip malformed records and log outside the lock."""
    lock = threading.Lock()
    nodes = _LockAwareNodeMap(lock)
    nodes.seed(
        {
            "missing": {"num": 0x1234},
            "invalid": {"num": 0x1234, "user": None},
            "boolean": {"num": True, "user": {"id": "!bad"}},
            "negative": {"num": -0xEDCC, "user": {"id": "!negative"}},
            "overflow": {"num": 0x100001234, "user": {"id": "!overflow"}},
            "valid": {"num": 0x1234, "user": {"id": "!valid"}},
        }
    )
    iface = _tunnel_iface_with_node_map(nodes, lock)
    logged: list[tuple[object, ...]] = []

    def record(message: str, *args: object) -> None:
        """Capture member logs and require lock-free logging."""
        assert not _lock_is_held(lock)
        if message.startswith("Node "):
            logged.append(args)

    monkeypatch.setattr(tunnel_module.logger, "info", record)
    tun = Tunnel(iface)
    try:
        assert logged == [("!valid", "10.115.18.52")]
        assert tun._ip_to_node_id(bytes([10, 115, 18, 52])) == "!valid"
    finally:
        tun.close()


@pytest.mark.unit
def test_tunnel_accepts_static_adapter_without_database_lock() -> None:
    """An adapter with a static map needs no private MeshInterface methods."""
    iface = SimpleNamespace(
        myInfo=SimpleNamespace(my_node_num=1),
        nodes={"peer": {"num": 42, "user": {"id": "!peer"}}},
        noProto=True,
    )
    tun = Tunnel(iface)
    try:
        assert tun._ip_to_node_id(bytes([10, 115, 0, 42])) == "!peer"
    finally:
        tun.close()


@pytest.mark.unit
def test_ip_to_node_id_scans_nodes_under_database_lock(
    iface_with_nodes: MeshInterface,
) -> None:
    """Destination resolution must scan the node mapping under the database lock."""
    iface = iface_with_nodes
    iface.noProto = True
    lock = threading.Lock()
    node_map = _LockAwareNodeMap(lock)
    cast(Any, iface).nodes = node_map
    cast(Any, iface)._node_db_lock = lock
    tun = Tunnel(iface)
    try:
        node_map.seed({"!first": {"num": 0xABCD1234, "user": {"id": "!first"}}})
        assert tun._ip_to_node_id(b"\x00\x00\x12\x34") == "!first"
    finally:
        tun.close()


@pytest.mark.unit
def test_ip_to_node_id_resolves_from_snapshot_under_concurrent_insert(
    iface_with_nodes: MeshInterface,
) -> None:
    """Resolution reflects the snapshot taken during the locked database scan."""
    iface = iface_with_nodes
    iface.noProto = True
    lock = threading.Lock()
    node_map = _LockAwareNodeMap(lock)
    cast(Any, iface).nodes = node_map
    cast(Any, iface)._node_db_lock = lock
    tun = Tunnel(iface)
    update_applied = threading.Event()

    def _insert_colliding_node() -> None:
        """Insert a same-suffix node once the scan has released the lock."""
        if node_map.iteration_started.wait(timeout=_COORDINATION_TIMEOUT_SECONDS):
            node_map.insert("!second", {"num": 0xFEED1234, "user": {"id": "!second"}})
            update_applied.set()

    coordinator = threading.Thread(target=_insert_colliding_node)
    try:
        node_map.seed({"!first": {"num": 0xABCD1234, "user": {"id": "!first"}}})
        coordinator.start()
        resolved = tun._ip_to_node_id(b"\x00\x00\x12\x34")
        assert update_applied.wait(
            timeout=_COORDINATION_TIMEOUT_SECONDS
        ), "coordinated insert never completed"
        assert resolved == "!first"
    finally:
        coordinator.join(timeout=_COORDINATION_TIMEOUT_SECONDS)
        tun.close()


@pytest.mark.unit
def test_ip_to_node_id_first_matching_suffix_wins(
    iface_with_nodes: MeshInterface,
) -> None:
    """The first inserted node wins when low 16 address bits collide."""
    iface = iface_with_nodes
    iface.noProto = True
    with _managed_tunnel(iface) as tun:
        iface.nodes = {
            "!earlier": {"num": 0x00001234, "user": {"id": "!earlier"}},
            "!later": {"num": 0xFFFF1234, "user": {"id": "!later"}},
        }
        assert tun._ip_to_node_id(b"\x00\x00\x12\x34") == "!earlier"


@pytest.mark.unit
def test_ip_to_node_id_continues_past_match_without_valid_user_id(
    iface_with_nodes: MeshInterface,
) -> None:
    """A matching node without a usable user payload does not hide later matches."""
    iface = iface_with_nodes
    iface.noProto = True
    with _managed_tunnel(iface) as tun:
        iface.nodes = {
            "!no_user": {"num": 0x00003344},
            "!valid": {"num": 0xAABB3344, "user": {"id": "!valid"}},
        }
        assert tun._ip_to_node_id(b"\x00\x00\x33\x44") == "!valid"


@pytest.mark.unit
def test_send_packet_resolves_and_sends_outside_both_locks() -> None:
    """Database resolution and sendData must run with both tunnel locks free."""
    database_lock = threading.Lock()
    lookup_lock_states: list[bool] = []
    send_lock_states: list[tuple[bool, bool]] = []

    def _fake_node_id_for_num_suffix(suffix: int) -> str | None:
        """Record the tunnel lock state visible while resolving the destination."""
        _ = suffix
        lookup_lock_states.append(_lock_is_held(database_lock))
        return "!resolved"

    def _recording_send(*args: Any, **kwargs: Any) -> None:
        """Record both lock states visible while the transport send runs."""
        _ = (args, kwargs)
        send_lock_states.append(
            (_lock_is_held(database_lock), _lock_is_held(tunnel_module._tunnel_lock))
        )

    node_map = _LockAwareNodeMap(database_lock)
    iface = _tunnel_iface_with_node_map(node_map, database_lock)
    iface._node_id_for_num_suffix = _fake_node_id_for_num_suffix
    iface.sendData = _recording_send
    tun = Tunnel(iface)
    try:
        tun._send_packet(b"\x00\x00\x12\x34", b"payload")
    finally:
        tun.close()

    assert lookup_lock_states == [False]
    assert send_lock_states == [(False, False)]


@pytest.mark.unit
def test_should_filter_packet_alias_delegates(
    iface_with_nodes: MeshInterface,
) -> None:
    """_shouldFilterPacket should delegate to _should_filter_packet."""
    iface = iface_with_nodes
    iface.noProto = True
    with _managed_tunnel(iface) as tun:
        tun._should_filter_packet = MagicMock(return_value=True)  # type: ignore[method-assign]
        assert tun._shouldFilterPacket(b"\x00" * 20) is True
        tun._should_filter_packet.assert_called_once_with(b"\x00" * 20)


@pytest.mark.unit
def test_documented_tunnel_compat_aliases(
    iface_with_nodes: MeshInterface,
) -> None:
    """Documented compatibility aliases stay callable and delegate."""
    iface = iface_with_nodes
    iface.noProto = True
    with _managed_tunnel(iface) as tun:
        assert tun.udpBlacklist is tun.UDP_BLACKLIST
        assert tun.tcpBlacklist is tun.TCP_BLACKLIST
        assert tun.protocolBlacklist is tun.PROTOCOL_BLACKLIST

        tun._ip_to_node_id = MagicMock(return_value="!candidate")  # type: ignore[method-assign]
        assert tun._ipToNodeId(b"\x00\x00\x12\x34") == "!candidate"
        tun._ip_to_node_id.assert_called_once_with(b"\x00\x00\x12\x34")

        tun._node_num_to_ip = MagicMock(return_value="10.0.0.1")  # type: ignore[method-assign]
        assert tun._nodeNumToIp(0x1234) == "10.0.0.1"
        tun._node_num_to_ip.assert_called_once_with(0x1234)

        tun._send_packet = MagicMock()  # type: ignore[method-assign]
        tun.sendPacket(b"\xaa\xbb\xcc\xdd", b"payload")
        tun._send_packet.assert_called_once_with(b"\xaa\xbb\xcc\xdd", b"payload")
