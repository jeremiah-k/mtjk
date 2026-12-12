"""Hardware-free interface proxy framing, gateway and BLE GATT contracts."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import socket
import ssl
import sys
import threading
import types
from collections.abc import Iterator
from enum import IntFlag
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from bleak.exc import BleakError

from meshtastic.cli import bootstrap
from meshtastic.cli import parser as cli_parser
from meshtastic.interface_proxy import channels as channels_mod
from meshtastic.interface_proxy.channels import BLECentralChannel, connect_upstream
from meshtastic.interface_proxy.endpoints import (
    BLEMailbox,
    BLEPeripheralChannel,
    PTYChannel,
)
from meshtastic.interface_proxy.server import ProxyOptions, bridge, run_tcp_proxy
from meshtastic.interface_proxy.wire import FrameDecoder, ProxyProtocolError, frame
from meshtastic.interfaces.ble import gating
from meshtastic.interfaces.ble import interface as ble_interface_mod
from meshtastic.interfaces.ble.constants import (
    FROMNUM_UUID,
    FROMRADIO_UUID,
    SERVICE_UUID,
    TORADIO_UUID,
)
from meshtastic.interfaces.ble.interface import BLEInterface
from meshtastic.interfaces.ble.state import BLEStateManager
from meshtastic.stream_interface import START2, WAKE_BYTE_COUNT


@pytest.fixture(autouse=True)
def _no_host_ble_clearance(monkeypatch: pytest.MonkeyPatch) -> None:
    """BLE transport doubles must never query or disconnect a host radio."""
    monkeypatch.setattr(
        channels_mod, "_clear_stale_connection", AsyncMock(return_value=False)
    )


def test_fragmented_and_multiple_frames() -> None:
    """Framing survives fragmentation and multiple envelopes per chunk."""
    decoder = FrameDecoder()
    first, second = frame(b"\x08\x01"), frame(b"\x10\x03")
    assert decoder.feed(b"noise\x94") == []
    assert decoder.feed(first[1:3]) == []
    assert decoder.feed(first[3:] + second) == [b"\x08\x01", b"\x10\x03"]


def test_invalid_frame_lengths_rejected() -> None:
    """Invalid envelope lengths resynchronize instead of failing the stream."""
    for length in (0, 513, 65535):
        assert FrameDecoder().feed(b"\x94\xc3" + length.to_bytes(2, "big")) == []
    with pytest.raises(ProxyProtocolError):
        frame(b"x" * 513)


def test_decoder_resynchronizes_after_invalid_length() -> None:
    """Stream noise before a valid header cannot poison the next frame."""
    assert FrameDecoder().feed(b"\x94\xc3\xff\xff" + frame(b"\x08\x01")) == [
        b"\x08\x01"
    ]


@pytest.mark.parametrize(
    "upstream,downstream,allowed",
    [
        ("serial:/dev/ttyUSB0", "tcp:127.0.0.1:4403", True),
        ("tcp:localhost:4403", "pty", True),
        ("ble:AB:CD:EF:01:02:03", "ble-peripheral", False),
        ("serial:/dev/ttyUSB0", "tcp:0.0.0.0:4403", False),
        ("wss://radio.example", "tcp:127.0.0.1:4403", True),
        ("ws://127.0.0.1:9080", "pty", True),
    ],
)
def test_proxy_options(upstream: str, downstream: str, allowed: bool) -> None:
    """Validate directions and refuse unauthenticated public listeners by default."""
    options = ProxyOptions(upstream, downstream)
    if allowed:
        options.validate()
    else:
        with pytest.raises(ValueError, match="allow-public"):
            options.validate()


def test_public_bind_opt_in() -> None:
    """Allow a consciously exposed TCP bind, including IPv6 endpoints."""
    ProxyOptions("serial:/dev/null", "tcp:0.0.0.0:4403", allow_public=True).validate()
    ProxyOptions("tcp:[::1]:4403", "tcp:[::1]:4404").validate()
    ProxyOptions(
        "ble:AA:BB:CC:DD:EE:FF", "ble-peripheral", allow_public=True
    ).validate()


class MemoryChannel:
    """In-memory packet channel for bidirectional bridge tests."""

    def __init__(self) -> None:
        self.incoming: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.outgoing: asyncio.Queue[bytes] = asyncio.Queue()
        self.closed = False

    async def recv(self) -> bytes | None:
        return await self.incoming.get()

    async def send(self, payload: bytes) -> None:
        await self.outgoing.put(payload)

    async def close(self) -> None:
        self.closed = True


def test_bridge_keeps_message_bytes_in_both_directions() -> None:
    """Admin/MQTT/raw protobuf bytes pass through without reserialization."""

    async def scenario() -> None:
        upstream, downstream = MemoryChannel(), MemoryChannel()
        bridge_task = asyncio.create_task(bridge(upstream, downstream))
        radio_packet, app_packet = b"\x08\x90\x01", b"\x12\xff\x00\x99"
        await upstream.incoming.put(radio_packet)
        await downstream.incoming.put(app_packet)
        assert await asyncio.wait_for(downstream.outgoing.get(), 1) == radio_packet
        assert await asyncio.wait_for(upstream.outgoing.get(), 1) == app_packet
        await downstream.incoming.put(None)
        await asyncio.wait_for(bridge_task, 1)

    asyncio.run(scenario())


def test_tcp_proxy_forwards_and_rejects_second_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only one TCP client can claim a given radio session."""

    async def scenario() -> None:
        from meshtastic.interface_proxy import server as module

        upstream = MemoryChannel()
        claimed = asyncio.Event()

        async def fake_connect(_uri: str) -> MemoryChannel:
            claimed.set()
            return upstream

        monkeypatch.setattr(module, "connect_upstream", fake_connect)
        # Acquire an ephemeral port without requiring a hard-coded test port.
        import socket

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = int(probe.getsockname()[1])
        task = asyncio.create_task(
            run_tcp_proxy(ProxyOptions("serial:/ignored", f"tcp:127.0.0.1:{port}"))
        )
        try:
            for _ in range(50):
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    break
                except ConnectionRefusedError:
                    await asyncio.sleep(0.01)
            else:
                pytest.fail("TCP listener did not start")
            await asyncio.wait_for(claimed.wait(), 1)
            second_reader, second_writer = await asyncio.open_connection(
                "127.0.0.1", port
            )
            assert await asyncio.wait_for(second_reader.read(1), 1) == b""
            second_writer.close()
            await second_writer.wait_closed()
            writer.write(frame(b"\x08\x03"))
            await writer.drain()
            assert await asyncio.wait_for(upstream.outgoing.get(), 1) == b"\x08\x03"
            await upstream.incoming.put(b"\x10\x06")
            result = await asyncio.wait_for(reader.readexactly(6), 1)
            assert result == frame(b"\x10\x06")
            # Stopping the listener must also finish the active radio session.
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert upstream.closed
            assert await asyncio.wait_for(reader.read(1), 1) == b""
            writer.close()
            await writer.wait_closed()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_localhost_tcp_proxy_binds_literal_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An overridden localhost resolver must never expose raw radio access."""
    from unittest.mock import AsyncMock

    async def scenario() -> None:
        listening = asyncio.Event()
        observed: list[tuple[str, int]] = []

        async def start_server(_handler: Any, host: str, port: int) -> Any:
            observed.append((host, port))
            listening.set()
            return types.SimpleNamespace(close=lambda: None, wait_closed=AsyncMock())

        monkeypatch.setattr(asyncio, "start_server", start_server)
        task = asyncio.create_task(
            run_tcp_proxy(ProxyOptions("serial:/ignored", "tcp:localhost:4403"))
        )
        try:
            await asyncio.wait_for(listening.wait(), 1)
            assert observed == [("127.0.0.1", 4403)]
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_direct_tcp_proxy_entrypoint_checks_public_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct run_tcp_proxy callers cannot bypass serve() exposure checks."""
    called = False

    async def start_server(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("must not bind")

    monkeypatch.setattr(asyncio, "start_server", start_server)
    with pytest.raises(ValueError, match="allow-public"):
        asyncio.run(run_tcp_proxy(ProxyOptions("serial:/ignored", "tcp:0.0.0.0:4403")))
    assert not called


@pytest.mark.skipif(os.name != "posix", reason="PTY is available on POSIX")
def test_pty_virtual_serial_roundtrip() -> None:
    """A real PTY slave exposes the same framed Meshtastic wire protocol."""

    async def scenario() -> None:
        channel = PTYChannel.create()
        slave = os.open(channel.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            os.write(slave, frame(b"\x08\x07"))
            assert await asyncio.wait_for(channel.recv(), 1) == b"\x08\x07"
            await channel.send(b"\x10\x08")
            assert os.read(slave, 256) == frame(b"\x10\x08")
        finally:
            os.close(slave)
            await channel.close()

    asyncio.run(scenario())


def test_ble_mailbox_preserves_fifo_and_tracks_fromnum() -> None:
    """BLE FROMRADIO reads consume queued packets with 32-bit FROMNUM counters."""
    mailbox = BLEMailbox(capacity=2)
    assert mailbox.push(b"\x08\x01") == b"\x01\x00\x00\x00"
    assert mailbox.push(b"\x10\x01") == b"\x02\x00\x00\x00"
    with pytest.raises(OverflowError):
        mailbox.push(b"\x20\x01")
    assert mailbox.pop() == b"\x08\x01"
    assert mailbox.pop() == b"\x10\x01"
    assert mailbox.pop() == b""
    mailbox.reset()
    assert mailbox.current_counter() == b"\x02\x00\x00\x00"


def test_ble_upstream_drains_buffer_after_disconnect() -> None:
    """Do not drop already-received packets when the BLE central disconnects."""

    async def scenario() -> None:
        channel = BLECentralChannel(MagicMock())
        channel._pending.put_nowait(b"\x08\x07")
        channel._disconnected.set()
        assert await channel.recv() == b"\x08\x07"
        assert await channel.recv() is None

    asyncio.run(scenario())


def test_ble_peripheral_gatt_shape_and_mailbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fake Bless enforces Meshtastic UUID, raw read/write, FROMNUM contract."""

    class Flags(IntFlag):
        read = 1
        write = 2
        write_without_response = 4
        notify = 8
        readable = 16
        writeable = 32

    servers: list[Any] = []

    async def scenario() -> None:
        class Char:
            def __init__(self, uuid: str) -> None:
                self.uuid = uuid
                self.value = bytearray()

        class FakeServer:
            def __init__(self, *, name: str) -> None:
                self.name = name
                self.characteristics: dict[str, Char] = {}
                self.service: str | None = None
                self.notified: list[tuple[str, str]] = []
                self.stopped = False

            async def add_new_service(self, uuid: str) -> None:
                self.service = uuid

            async def add_new_characteristic(
                self, _service: str, uuid: str, *_args: Any
            ) -> None:
                self.characteristics[uuid] = Char(uuid)

            def get_characteristic(self, uuid: str) -> Char:
                return self.characteristics[uuid]

            def update_value(self, service: str, uuid: str) -> None:
                self.notified.append((service, uuid))

            async def start(self) -> None:
                pass

            async def stop(self) -> None:
                self.stopped = True

            async def is_connected(self) -> bool:
                return True

        monkeypatch.setitem(
            sys.modules,
            "bless",
            types.SimpleNamespace(
                BlessServer=FakeServer,
                GATTAttributePermissions=Flags,
                GATTCharacteristicProperties=Flags,
            ),
        )
        proxy = await BLEPeripheralChannel.start("Meshtastic_0123")
        try:
            server = proxy.server
            servers.append(server)
            assert server.service == SERVICE_UUID
            assert set(server.characteristics) == {
                TORADIO_UUID,
                FROMRADIO_UUID,
                FROMNUM_UUID,
            }
            server.write_request_func(
                server.get_characteristic(TORADIO_UUID), b"\x08\x07", object()
            )
            await asyncio.sleep(0)
            # The central may write before wait_for_central notices connection.
            await proxy.wait_for_central()
            assert await asyncio.wait_for(proxy.recv(), 1) == b"\x08\x07"
            await proxy.send(b"\x10\x04")
            assert (
                server.read_request_func(
                    server.get_characteristic(FROMRADIO_UUID), object()
                )
                == b"\x10\x04"
            )
            assert (
                server.read_request_func(server.get_characteristic(FROMRADIO_UUID))
                == b""
            )
            assert (
                server.read_request_func(server.get_characteristic(FROMNUM_UUID))
                == b"\x01\x00\x00\x00"
            )
            assert server.notified == [(SERVICE_UUID, FROMNUM_UUID)]
        finally:
            await proxy.close()
            assert server.stopped

    asyncio.run(scenario())
    # Native BLE backends can invoke callbacks after asyncio.run closed its loop.
    # Late valid and invalid writes must be ignored rather than crashing D-Bus.
    server = servers[0]
    characteristic = server.get_characteristic(TORADIO_UUID)
    server.write_request_func(characteristic, b"\x08\x02")
    server.write_request_func(characteristic, b"")


def test_proxy_cli_routes_without_normal_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI proxy mode bypasses normal MeshInterface construction and callbacks."""
    arg_parser = __import__("argparse").ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        arg_parser,
        version="test",
        argv=[
            "--interface-proxy-in",
            "serial:/dev/ttyUSB0",
            "--interface-proxy-out",
            "tcp:127.0.0.1:4403",
        ],
    )
    launched: list[ProxyOptions] = []

    async def fake_serve(options: ProxyOptions) -> None:
        launched.append(options)

    from meshtastic.interface_proxy import server

    monkeypatch.setattr(server, "serve", fake_serve)
    bootstrap.run_common(
        args, arg_parser, MagicMock(), argv=["mtjk", "--interface-proxy-in"]
    )
    assert len(launched) == 1
    assert launched[0].upstream == "serial:/dev/ttyUSB0"


def test_serial_upstream_wakes_device_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw serial bridging sends the normal 32-byte startup wake sequence."""

    async def scenario() -> None:
        import serial  # type: ignore[import-untyped]

        class FakeSerial:
            def __init__(self, *_args: Any, **kwargs: Any) -> None:
                assert kwargs["port"] is None
                self.writes: list[bytes] = []
                self.closed = False
                self.port: str | None = None
                self.dtr = False
                self.rts = True

            def open(self) -> None:
                assert self.port == "/dev/fake"
                assert self.dtr is True
                assert self.rts is False

            def write(self, data: bytes) -> int:
                self.writes.append(data)
                return len(data)

            def close(self) -> None:
                self.closed = True

        opened: list[FakeSerial] = []

        def create_serial(*args: Any, **kwargs: Any) -> FakeSerial:
            fake = FakeSerial(*args, **kwargs)
            opened.append(fake)
            return fake

        monkeypatch.setattr(serial, "Serial", create_serial)
        from meshtastic.interface_proxy.channels import SerialChannel

        channel = await SerialChannel.open("/dev/fake")
        fake = opened[0]
        try:
            assert fake.writes == [bytes([0xC3]) * 32]
            await channel.send(b"\x08\x01")
            assert fake.writes[-1] == frame(b"\x08\x01")
        finally:
            await channel.close()
        assert fake.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("wake_written", [0, WAKE_BYTE_COUNT - 1])
def test_serial_wake_short_write_fails_open_and_closes_port(
    monkeypatch: pytest.MonkeyPatch, wake_written: int
) -> None:
    """A partially reported wake sequence fails the open without resending."""

    async def scenario() -> None:
        import serial

        class FakeSerial:
            def __init__(self, *_args: Any, **kwargs: Any) -> None:
                assert kwargs["port"] is None
                self.writes: list[bytes] = []
                self.close_count = 0
                self.port: str | None = None
                self.dtr = False
                self.rts = True

            def open(self) -> None:
                assert self.port == "/dev/fake"
                assert self.dtr is True
                assert self.rts is False

            def write(self, data: bytes) -> int:
                assert len(self.writes) == 0, "wake write must not be retried"
                self.writes.append(data)
                return min(wake_written, len(data))

            def close(self) -> None:
                self.close_count += 1

        opened: list[FakeSerial] = []

        def create_serial(*args: Any, **kwargs: Any) -> FakeSerial:
            fake = FakeSerial(*args, **kwargs)
            opened.append(fake)
            return fake

        monkeypatch.setattr(serial, "Serial", create_serial)
        from meshtastic.interface_proxy.channels import SerialChannel

        wake_bytes = bytes([START2]) * WAKE_BYTE_COUNT
        with pytest.raises(
            OSError,
            match=rf"serial proxy short write: {wake_written}/{len(wake_bytes)}",
        ):
            await SerialChannel.open("/dev/fake")
        fake = opened[0]
        assert fake.writes == [wake_bytes]
        assert fake.close_count == 1

    asyncio.run(scenario())


def test_serial_wake_write_error_fails_open_and_closes_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wake write that raises fails the open with exactly one close."""

    async def scenario() -> None:
        import serial

        class FakeSerial:
            def __init__(self, *_args: Any, **kwargs: Any) -> None:
                assert kwargs["port"] is None
                self.writes: list[bytes] = []
                self.close_count = 0
                self.port: str | None = None
                self.dtr = False
                self.rts = True

            def open(self) -> None:
                assert self.port == "/dev/fake"
                assert self.dtr is True
                assert self.rts is False

            def write(self, data: bytes) -> int:
                self.writes.append(data)
                raise OSError("device gone")

            def close(self) -> None:
                self.close_count += 1

        opened: list[FakeSerial] = []

        def create_serial(*args: Any, **kwargs: Any) -> FakeSerial:
            fake = FakeSerial(*args, **kwargs)
            opened.append(fake)
            return fake

        monkeypatch.setattr(serial, "Serial", create_serial)
        from meshtastic.interface_proxy.channels import SerialChannel

        with pytest.raises(OSError, match="device gone"):
            await SerialChannel.open("/dev/fake")
        fake = opened[0]
        assert fake.writes == [bytes([START2]) * WAKE_BYTE_COUNT]
        assert fake.close_count == 1

    asyncio.run(scenario())


def test_serial_frame_short_write_raises_without_retry() -> None:
    """A short frame write raises the shared short-write error exactly once."""
    from meshtastic.interface_proxy.channels import SerialChannel

    async def scenario() -> None:
        port = MagicMock()
        port.write.side_effect = lambda data: len(data) - 1
        channel = SerialChannel(port)
        frame_bytes = frame(b"\x08\x01")
        with pytest.raises(
            OSError,
            match=rf"serial proxy short write: {len(frame_bytes) - 1}/{len(frame_bytes)}",
        ):
            await channel.send(b"\x08\x01")
        assert port.write.call_count == 1
        port.write.assert_called_once_with(frame(b"\x08\x01"))

    asyncio.run(scenario())


def test_proxy_cli_refuses_mixed_normal_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A proxy request must not silently ignore ordinary device mutations."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        parser,
        version="test",
        argv=[
            "--interface-proxy-in",
            "serial:/dev/ttyUSB0",
            "--interface-proxy-out",
            "pty",
            "--sendtext",
            "dangerous-mixed-command",
        ],
    )
    from meshtastic.interface_proxy import server

    launch = MagicMock()
    monkeypatch.setattr(server, "serve", launch)
    with pytest.raises(SystemExit) as exit_info:
        bootstrap.run_common(
            args, parser, MagicMock(), argv=["mtjk", "--interface-proxy-in"]
        )
    assert exit_info.value.code == 2
    launch.assert_not_called()


def test_proxy_cli_refuses_dry_run_combination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry-run preview must never start a real blocking proxy listener."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        parser,
        version="test",
        argv=[
            "--interface-proxy-in",
            "serial:/dev/ttyUSB0",
            "--interface-proxy-out",
            "pty",
            "--dry-run",
        ],
    )
    from meshtastic.interface_proxy import server

    launch = MagicMock()
    monkeypatch.setattr(server, "serve", launch)
    with pytest.raises(SystemExit) as exit_info:
        bootstrap.run_common(
            args, parser, MagicMock(), argv=["mtjk", "--interface-proxy-in"]
        )
    assert exit_info.value.code == 2
    launch.assert_not_called()


def test_ble_mailbox_rejects_invalid_payloads() -> None:
    """BLE GATT reads must not queue invalid or unbounded protobuf blobs."""
    mailbox = BLEMailbox(capacity=1)
    for payload in (b"", b"x" * 513):
        with pytest.raises(ProxyProtocolError):
            mailbox.push(payload)
    assert mailbox.pop() == b""


def test_proxy_cli_rejects_ordinary_transport_selector() -> None:
    """Proxy endpoint URIs cannot be combined with normal --ble connection."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        parser,
        version="test",
        argv=[
            "--interface-proxy-in",
            "serial:/dev/ttyUSB0",
            "--interface-proxy-out",
            "tcp:127.0.0.1:4403",
            "--ble",
            "any",
        ],
    )
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.run_common(args, parser, MagicMock())
    assert exc_info.value.code == 2


def test_proxy_cli_rejects_bare_proxy_only_options() -> None:
    """Proxy-only options without both --interface-proxy-in/out are refused."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        parser,
        version="test",
        argv=["--interface-proxy-allow-public", "--info"],
    )
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.run_common(args, parser, MagicMock())
    assert exc_info.value.code == 2


def test_ble_upstream_backpressure_preserves_full_queue() -> None:
    """A slow client pauses GATT reads rather than disconnecting at 256 packets."""

    async def scenario() -> None:
        from unittest.mock import AsyncMock

        read_257 = asyncio.Event()
        read_258 = asyncio.Event()
        reads = 0

        async def read_gatt(_uuid: str) -> bytes:
            nonlocal reads
            reads += 1
            if reads == 257:
                read_257.set()
            elif reads == 258:
                read_258.set()
            return b"\x08\x01" if reads <= 257 else b""

        client = MagicMock()
        client.read_gatt_char = AsyncMock(side_effect=read_gatt)
        client.disconnect = AsyncMock()
        channel = BLECentralChannel(client)
        channel._wake.set()
        channel._receive_task = asyncio.create_task(channel._poll_radio())
        try:
            await asyncio.wait_for(read_257.wait(), 1)
            assert channel._pending.qsize() == 256
            assert not channel._disconnected.is_set()
            assert await channel.recv() == b"\x08\x01"
            # The blocked 257th write must complete before the next GATT read.
            await asyncio.wait_for(read_258.wait(), 1)
            assert channel._pending.qsize() == 256
            assert not channel._disconnected.is_set()
        finally:
            await channel.close()

    asyncio.run(scenario())


def test_ble_upstream_recv_wakes_without_polling_and_drains_on_error() -> None:
    """An awaiting recv wakes on packets/disconnect and reports invalid GATT data."""

    async def scenario() -> None:
        channel = BLECentralChannel(MagicMock())
        waiter = asyncio.create_task(channel.recv())
        await channel._pending.put(b"\x08\x02")
        assert await asyncio.wait_for(waiter, 1) == b"\x08\x02"

        # An in-flight waiter must complete immediately after clean disconnect.
        waiter = asyncio.create_task(channel.recv())
        channel._disconnected.set()
        assert await asyncio.wait_for(waiter, 1) is None

        # A GATT read error is not a normal EOF, even after buffered packets.
        failed = BLECentralChannel(MagicMock())
        await failed._pending.put(b"\x10\x02")
        failed._receive_error = ProxyProtocolError("invalid GATT length")
        failed._disconnected.set()
        assert await failed.recv() == b"\x10\x02"
        with pytest.raises(RuntimeError, match="BLE upstream receive failed") as exc:
            await failed.recv()
        assert isinstance(exc.value.__cause__, ProxyProtocolError)

    asyncio.run(scenario())


def test_ble_upstream_invalid_read_reports_failure() -> None:
    """An oversized GATT response is surfaced rather than disguised as EOF."""

    async def scenario() -> None:
        from unittest.mock import AsyncMock

        client = MagicMock()
        client.read_gatt_char = AsyncMock(return_value=b"x" * 513)
        channel = BLECentralChannel(client)
        channel._wake.set()
        await asyncio.wait_for(channel._poll_radio(), 1)
        with pytest.raises(RuntimeError, match="BLE upstream receive failed") as exc:
            await channel.recv()
        assert isinstance(exc.value.__cause__, ProxyProtocolError)

    asyncio.run(scenario())


def test_ble_peripheral_does_not_discard_writes_on_repeated_session_wait() -> None:
    """One GATT server is single-use; a second wait must never erase early writes."""

    async def scenario() -> None:
        from unittest.mock import AsyncMock

        server = MagicMock()
        server.is_connected = AsyncMock(return_value=True)
        channel = BLEPeripheralChannel(server, BLEMailbox())
        # BLE write can arrive before is_connected() reports the connection.
        channel._incoming.put_nowait(b"\x08\x07")
        await channel.wait_for_central()
        assert await channel.recv() == b"\x08\x07"

        # A second central can write before an accidental repeat wait call.
        # Without a portable identity we refuse reuse, rather than discard data
        # or silently mix the previous central's session with a new one.
        channel._incoming.put_nowait(b"\x10\x07")
        channel.mailbox.push(b"\x12\x07")
        with pytest.raises(RuntimeError, match="single-session"):
            await channel.wait_for_central()
        assert await channel.recv() == b"\x10\x07"
        assert channel.mailbox.pop() == b"\x12\x07"
        server.is_connected.assert_awaited_once()

    asyncio.run(scenario())


def test_ble_upstream_idle_timeout_keeps_connection_alive() -> None:
    """An ordinary polling timeout is not a radio disconnect."""

    async def scenario() -> None:
        from unittest.mock import AsyncMock

        client = MagicMock()
        second_read = asyncio.Event()
        reads = 0

        async def empty_read(_uuid: str) -> bytes:
            nonlocal reads
            reads += 1
            if reads == 2:
                second_read.set()
            return b""

        client.read_gatt_char = AsyncMock(side_effect=empty_read)
        client.disconnect = AsyncMock()
        channel = BLECentralChannel(client)
        channel._wake.set()
        channel._receive_task = asyncio.create_task(channel._poll_radio())
        try:
            # Prove a second idle polling cycle, not merely that a timer
            # happened to fire within a narrow scheduling margin.
            await asyncio.wait_for(second_read.wait(), 2)
            assert not channel._disconnected.is_set()
            assert channel._receive_error is None
            assert client.read_gatt_char.await_count >= 2
        finally:
            await channel.close()

    asyncio.run(scenario())


def test_stream_close_suppresses_asyncio_timeout() -> None:
    """Slow close does not overwrite the underlying session outcome."""
    from unittest.mock import AsyncMock

    from meshtastic.interface_proxy.channels import StreamChannel

    async def scenario() -> None:
        writer = MagicMock()
        writer.wait_closed = AsyncMock(side_effect=asyncio.TimeoutError())
        await StreamChannel(asyncio.StreamReader(), writer).close()
        writer.close.assert_called_once()

    asyncio.run(scenario())


def test_proxy_ctrl_c_logs_and_reraises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Ctrl+C logs the proxy shutdown, then unwinds for the entrypoint's 130 exit."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        parser,
        version="test",
        argv=[
            "--interface-proxy-in",
            "serial:/dev/ttyUSB0",
            "--interface-proxy-out",
            "tcp:127.0.0.1:4403",
        ],
    )

    def interrupt_proxy(coroutine: Any) -> None:
        # asyncio.run normally closes its coroutine during Ctrl+C teardown.
        coroutine.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(asyncio, "run", interrupt_proxy)
    with caplog.at_level("INFO", logger=bootstrap.logger.name):
        with pytest.raises(KeyboardInterrupt):
            bootstrap.run_common(
                args, parser, MagicMock(), argv=["mtjk", "--interface-proxy-in"]
            )
    assert "Exiting interface proxy due to keyboard interrupt" in caplog.text


def test_ble_central_disconnect_callback_during_connect_is_thread_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backend callback during connect makes open refuse the link, off-loop."""
    from threading import Thread
    from unittest.mock import AsyncMock

    async def scenario() -> None:
        class FakeBleakClient:
            def __init__(self, _address: str, *, disconnected_callback: Any) -> None:
                self._callback = disconnected_callback
                self.read_gatt_char = AsyncMock(return_value=b"")
                self.disconnect = AsyncMock()

            async def connect(self, *, timeout: float) -> None:
                assert timeout == 20
                worker = Thread(target=lambda: self._callback(self))
                worker.start()
                worker.join()

            async def start_notify(self, _uuid: str, _callback: Any) -> None:
                pass

        monkeypatch.setitem(
            sys.modules, "bleak", types.SimpleNamespace(BleakClient=FakeBleakClient)
        )
        with pytest.raises(RuntimeError, match="disconnected during connection setup"):
            await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")

    asyncio.run(scenario())


def test_ble_central_failed_connect_disconnects_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed connection attempt must not leak an opened backend link."""
    from unittest.mock import AsyncMock

    async def scenario() -> None:
        client = MagicMock()
        client.connect = AsyncMock(side_effect=OSError("failed to pair"))
        client.disconnect = AsyncMock()
        monkeypatch.setitem(
            sys.modules,
            "bleak",
            types.SimpleNamespace(BleakClient=lambda *a, **kw: client),
        )
        with pytest.raises(OSError, match="failed to pair"):
            await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        client.disconnect.assert_awaited_once()

    asyncio.run(scenario())


def test_ble_central_open_refuses_when_clearance_cannot_retire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unconfirmed stale-link clearance makes open refuse and still clean up."""
    from meshtastic.interfaces.ble import stale_connection as stale_connection_mod

    async def _abandoned(address: str, *, adapter: str | None = None) -> bool:
        raise stale_connection_mod._ClearanceAbandonedError(
            "stale-connection clearance did not retire within the D-Bus budget"
        )

    async def scenario() -> None:
        client = MagicMock()
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        monkeypatch.setitem(
            sys.modules,
            "bleak",
            types.SimpleNamespace(BleakClient=lambda *a, **kw: client),
        )
        monkeypatch.setattr(channels_mod, "_clear_stale_connection", _abandoned)
        with pytest.raises(RuntimeError, match="did not retire"):
            await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        # The refusal still cleans up: the native disconnect runs and the
        # process-local claim retires so a successor can own the address.
        client.disconnect.assert_awaited_once()
        assert not gating._is_currently_connected_elsewhere(
            "AA:BB:CC:DD:EE:FF", owner=object()
        )

    asyncio.run(scenario())


def test_ble_central_open_refuses_when_owned_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The proxy channel refuses an address another in-process owner holds."""
    from unittest.mock import AsyncMock

    cleared: list[str] = []

    async def _no_clear(address: str, *, adapter: str | None = None) -> bool:
        cleared.append(address)
        return False

    async def scenario() -> None:
        client = MagicMock()
        client.connect = AsyncMock()
        client.start_notify = AsyncMock()
        client.read_gatt_char = AsyncMock(return_value=b"")
        client.disconnect = AsyncMock()
        monkeypatch.setitem(
            sys.modules,
            "bleak",
            types.SimpleNamespace(BleakClient=lambda *a, **kw: client),
        )
        monkeypatch.setattr(
            channels_mod,
            "_is_currently_connected_elsewhere",
            lambda _addr, owner=None: True,
        )
        monkeypatch.setattr(channels_mod, "_clear_stale_connection", _no_clear)
        with pytest.raises(RuntimeError, match="AA:BB:CC:DD:EE:FF"):
            await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")

    asyncio.run(scenario())
    assert cleared == []


@pytest.fixture
def clear_ble_registry() -> Iterator[None]:
    """Reset the shared BLE ownership registry around registry-gated tests."""
    gating._clear_all_registries()
    yield
    gating._clear_all_registries()


def _central_bleak_client(connect: Any = None) -> MagicMock:
    """Build a fake connected BleakClient for BLECentralChannel scenarios."""
    client = MagicMock()
    client.is_connected = True
    client.connect = connect if connect is not None else AsyncMock()
    client.start_notify = AsyncMock()
    client.read_gatt_char = AsyncMock(return_value=b"")
    client.disconnect = AsyncMock()
    return client


def _patch_bleak_client(monkeypatch: pytest.MonkeyPatch, client: Any) -> None:
    """Route BLECentralChannel.open to a fake BleakClient."""
    monkeypatch.setitem(
        sys.modules,
        "bleak",
        types.SimpleNamespace(BleakClient=lambda *a, **kw: client),
    )


def _gate_interface() -> Any:
    """Build a minimal BLEInterface that exercises the real registry gates."""
    interface = BLEInterface.__new__(BLEInterface)
    state_manager = BLEStateManager()
    interface._state_manager = state_manager
    interface._state_lock = state_manager.lock
    interface.client = None
    interface._adapter = None
    return interface


def test_ble_central_open_skips_clearance_for_live_direct_client(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """The proxy never clears an address a live direct BLEClient still holds."""
    proxy_clears: list[str] = []

    async def _record_clear(address: str, *, adapter: str | None = None) -> bool:
        proxy_clears.append(address)
        return False

    async def scenario() -> None:
        _patch_bleak_client(monkeypatch, _central_bleak_client())
        monkeypatch.setattr(channels_mod, "_clear_stale_connection", _record_clear)
        monkeypatch.setattr(
            channels_mod,
            "_live_ble_client_owns_address",
            lambda _addr: True,
        )
        channel = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        try:
            assert proxy_clears == []
        finally:
            await channel.close()

    asyncio.run(scenario())


def test_ble_central_open_registers_owner_and_blocks_interface_clearance(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """A live proxy link is a registry claim the interface never clears."""
    proxy_clears: list[str] = []

    async def _record_proxy_clear(address: str, *, adapter: str | None = None) -> bool:
        proxy_clears.append(address)
        return False

    interface_clears: list[str] = []

    def _record_interface_clear(
        address: str | None, *, adapter: str | None = None
    ) -> bool:
        interface_clears.append(address or "")
        return False

    async def scenario() -> None:
        connect_entered = asyncio.Event()
        release_connect = asyncio.Event()

        async def slow_connect(*, timeout: float) -> None:
            connect_entered.set()
            await release_connect.wait()

        _patch_bleak_client(monkeypatch, _central_bleak_client(connect=slow_connect))
        monkeypatch.setattr(
            channels_mod, "_clear_stale_connection", _record_proxy_clear
        )
        monkeypatch.setattr(
            ble_interface_mod,
            "_clear_stale_connection_before_central_connect",
            _record_interface_clear,
        )
        open_task = asyncio.create_task(BLECentralChannel.open("AA:BB:CC:DD:EE:FF"))
        await connect_entered.wait()
        # The connecting claim is already live while the proxy's connect is
        # in flight, before any connected claim exists.
        assert gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")

        # The interface's duplicate gate refuses this address, and its
        # stale-link clearance is never attempted while the proxy lives.
        interface = _gate_interface()
        assert interface._should_suppress_duplicate_connect("AA:BB:CC:DD:EE:FF")
        interface._clear_stale_link_before_establish("AA:BB:CC:DD:EE:FF")
        assert interface_clears == []

        release_connect.set()
        channel = await open_task
        try:
            # The registry reports the live proxy link as owned, excluding
            # the owner itself.
            assert gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")
            assert not gating._is_currently_connected_elsewhere(
                "AA:BB:CC:DD:EE:FF", owner=channel
            )
        finally:
            await channel.close()
        assert not gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")

    asyncio.run(scenario())


def test_ble_central_open_fails_when_backend_disconnects_during_setup(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """A disconnect during setup fails the open and retains cleanup ownership."""

    async def scenario() -> None:
        client = _central_bleak_client()

        def create_client(_address: str, *, disconnected_callback: Any) -> Any:
            client.disconnected_callback = disconnected_callback
            return client

        monkeypatch.setitem(
            sys.modules, "bleak", types.SimpleNamespace(BleakClient=create_client)
        )

        async def disconnect_during_notify(*_args: Any, **_kwargs: Any) -> None:
            await asyncio.to_thread(client.disconnected_callback, client)

        client.start_notify = disconnect_during_notify

        with pytest.raises(RuntimeError, match="disconnected during connection setup"):
            await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")

        client.disconnect.assert_awaited_once()
        assert not gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")

    asyncio.run(scenario())


def test_ble_central_close_releases_claim_for_new_owner(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """close() hands the address back so a fresh owner can claim it."""

    async def scenario() -> None:
        _patch_bleak_client(monkeypatch, _central_bleak_client())
        channel = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        assert gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")
        await channel.close()
        assert not gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")

        successor = _central_bleak_client()
        _patch_bleak_client(monkeypatch, successor)
        fresh = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        try:
            assert not gating._is_currently_connected_elsewhere(
                "AA:BB:CC:DD:EE:FF", owner=fresh
            )
        finally:
            await fresh.close()

    asyncio.run(scenario())


def test_ble_central_close_bounds_stalled_receive_task(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """A read that ignores cancellation cannot keep disconnect from running."""

    async def scenario() -> None:
        client = _central_bleak_client()
        _patch_bleak_client(monkeypatch, client)
        channel = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")

        if channel._receive_task is not None:
            channel._receive_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await channel._receive_task

        async def stalled_receive() -> None:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)

        channel._receive_task = asyncio.create_task(stalled_receive())
        monkeypatch.setattr(channels_mod, "_BLE_RECEIVE_STOP_TIMEOUT_SECONDS", 0.01)

        await channel.close()

        client.disconnect.assert_awaited_once()
        assert not gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")

    asyncio.run(scenario())


def test_ble_central_failed_connect_releases_claim(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """A failed connect clears its claim; a fresh owner can claim again."""

    async def scenario() -> None:
        client = MagicMock()
        client.is_connected = False
        client.connect = AsyncMock(side_effect=OSError("failed to pair"))
        client.disconnect = AsyncMock()
        _patch_bleak_client(monkeypatch, client)
        with pytest.raises(OSError, match="failed to pair"):
            await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        assert not gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")

        _patch_bleak_client(monkeypatch, _central_bleak_client())
        successor = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        await successor.close()

    asyncio.run(scenario())


def test_ble_central_cancelled_connect_releases_claim(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """Cancelling during connect releases the claim for a fresh owner."""

    async def scenario() -> None:
        connect_entered = asyncio.Event()
        release_connect = asyncio.Event()

        async def slow_connect(*, timeout: float) -> None:
            connect_entered.set()
            await release_connect.wait()

        client = MagicMock()
        client.is_connected = False
        client.connect = slow_connect
        client.disconnect = AsyncMock()
        _patch_bleak_client(monkeypatch, client)

        task = asyncio.create_task(BLECentralChannel.open("AA:BB:CC:DD:EE:FF"))
        await connect_entered.wait()
        # The connecting claim is live while the connect is in flight.
        assert gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")

        _patch_bleak_client(monkeypatch, _central_bleak_client())
        successor = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        await successor.close()

    asyncio.run(scenario())


def test_ble_central_backend_disconnect_releases_claim(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """The backend disconnect callback releases the claim off-loop."""

    async def scenario() -> None:
        client = _central_bleak_client()

        def create_client(_address: str, *, disconnected_callback: Any) -> Any:
            client.disconnected_callback = disconnected_callback
            return client

        monkeypatch.setitem(
            sys.modules, "bleak", types.SimpleNamespace(BleakClient=create_client)
        )
        channel = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        try:
            assert gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")
            # Backend callbacks arrive on a foreign thread; the release is a
            # synchronous registry update, so no sleep is needed to observe it.
            await asyncio.to_thread(client.disconnected_callback, client)
            assert not gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")
        finally:
            await channel.close()

        _patch_bleak_client(monkeypatch, _central_bleak_client())
        fresh = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        await fresh.close()

    asyncio.run(scenario())


def test_ble_disconnect_drains_packet_waiting_for_queue_space(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A consumed GATT packet remains deliverable when disconnect races backpressure."""
    from unittest.mock import AsyncMock

    async def scenario() -> None:
        fetched_last = asyncio.Event()
        reads = 0

        async def read_gatt(_uuid: str) -> bytes:
            nonlocal reads
            reads += 1
            if reads == 257:
                fetched_last.set()
            return reads.to_bytes(2, "big")

        client = MagicMock()
        client.connect = AsyncMock()
        client.start_notify = AsyncMock()
        client.disconnect = AsyncMock()
        client.read_gatt_char = AsyncMock(side_effect=read_gatt)

        def create_client(_address: str, *, disconnected_callback: Any) -> Any:
            client.disconnected_callback = disconnected_callback
            return client

        monkeypatch.setitem(
            sys.modules, "bleak", types.SimpleNamespace(BleakClient=create_client)
        )
        channel = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        try:
            await asyncio.wait_for(fetched_last.wait(), 1)
            client.disconnected_callback(client)
            await asyncio.sleep(0)  # Deliver the backend's thread-safe callback.

            async def drain() -> list[bytes]:
                packets = []
                while (packet := await channel.recv()) is not None:
                    packets.append(packet)
                return packets

            assert await asyncio.wait_for(drain(), 1) == [
                n.to_bytes(2, "big") for n in range(1, 258)
            ]
        finally:
            await channel.close()

    asyncio.run(scenario())


def test_ble_central_close_disconnects_when_receive_suppresses_cancellation(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """The receive stop deadline cannot wait for cancellation acknowledgement."""

    async def _no_clear(address: str, *, adapter: str | None = None) -> bool:
        return False

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def stubborn_receive(self: BLECentralChannel) -> None:
            started.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass

        client = _central_bleak_client()
        _patch_bleak_client(monkeypatch, client)
        monkeypatch.setattr(channels_mod, "_clear_stale_connection", _no_clear)
        monkeypatch.setattr(BLECentralChannel, "_poll_radio", stubborn_receive)
        monkeypatch.setattr(channels_mod, "_BLE_RECEIVE_STOP_TIMEOUT_SECONDS", 0.01)
        channel = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        await asyncio.wait_for(started.wait(), 1)
        closing = asyncio.create_task(channel.close())
        try:
            done, _ = await asyncio.wait({closing}, timeout=0.25)
            assert closing in done, "receive cancellation blocked native disconnect"
            await closing
            client.disconnect.assert_awaited_once()
            assert not gating._is_currently_connected_elsewhere("AA:BB:CC:DD:EE:FF")
        finally:
            release.set()
            assert channel._receive_task is not None
            await asyncio.gather(closing, channel._receive_task)

    asyncio.run(scenario())


def test_ble_central_close_stops_poll_loop_woken_as_close_starts(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """close() ends the poll loop even when a wake lands as it cancels.

    A FROMNUM notification, or the wake open() sets itself, can finish the
    poll loop's wait in the same loop step that close() cancels it. Python
    3.11's asyncio.wait_for returned the wait's result there instead of
    raising the cancel, so the loop kept polling and close() never returned.
    """

    async def _no_clear(address: str, *, adapter: str | None = None) -> bool:
        return False

    async def scenario() -> None:
        client = _central_bleak_client()
        _patch_bleak_client(monkeypatch, client)
        monkeypatch.setattr(channels_mod, "_clear_stale_connection", _no_clear)
        channel = await BLECentralChannel.open("AA:BB:CC:DD:EE:FF")
        receive_task = channel._receive_task
        assert receive_task is not None
        # Let the loop drain open()'s wake and park on its next wait.
        await asyncio.sleep(0.05)
        channel._wake.set()  # A notification arrives as close() starts.
        close_task = asyncio.create_task(channel.close())
        done, _ = await asyncio.wait({close_task}, timeout=5)
        assert close_task in done, "close() hung on a poll loop that kept polling"
        assert receive_task.cancelled()
        client.disconnect.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "posix", reason="PTY is available on POSIX")
def test_pty_waits_for_initial_client_but_reports_session_close() -> None:
    """An absent initial slave can attach; closing that slave ends the session."""

    async def scenario() -> None:
        channel = PTYChannel.create()
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(channel.recv(), 0.02)
            slave = os.open(channel.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            try:
                os.write(slave, frame(b"\x08\x07"))
                assert await asyncio.wait_for(channel.recv(), 1) == b"\x08\x07"
            finally:
                os.close(slave)
            assert await asyncio.wait_for(channel.recv(), 1) is None
        finally:
            await channel.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error",
    [
        OSError("port busy"),
        RuntimeError("missing bless"),
        OverflowError("BLE peripheral queue overflow"),
        ValueError("listener address changed during startup"),
        asyncio.TimeoutError("BLE upstream connect timed out"),
        ImportError("No module named 'websockets'"),
    ],
)
def test_proxy_cli_reports_transport_failure(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Expected transport failures use the CLI's error status and message seam."""
    import argparse

    from meshtastic.interface_proxy import server

    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        parser,
        version="test",
        argv=["--interface-proxy-in", "serial:/bad", "--interface-proxy-out", "pty"],
    )

    async def fail(_options: ProxyOptions) -> None:
        raise error

    monkeypatch.setattr(server, "serve", fail)
    hooks = MagicMock()
    hooks.cli_exit.side_effect = SystemExit(1)
    with pytest.raises(SystemExit) as exc:
        bootstrap.run_common(args, parser, hooks)
    assert exc.value.code == 1
    hooks.cli_exit.assert_called_once_with(f"Interface proxy failed: {error}", 1)


def test_tcp_proxy_reports_upstream_failure_concisely(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An expected upstream failure logs one concise line without a traceback."""
    import logging
    import socket

    from websockets.asyncio.server import serve

    async def aborter(websocket: Any) -> None:
        await websocket.recv()
        websocket.transport.abort()

    async def scenario() -> None:
        async with serve(aborter, "127.0.0.1", port=0, ping_interval=None) as server:
            upstream_port = server.sockets[0].getsockname()[1]
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = int(probe.getsockname()[1])
            options = ProxyOptions(
                f"ws://127.0.0.1:{upstream_port}", f"tcp:127.0.0.1:{port}"
            )
            task = asyncio.create_task(run_tcp_proxy(options))
            try:
                for _ in range(50):
                    try:
                        reader, writer = await asyncio.open_connection(
                            "127.0.0.1", port
                        )
                        break
                    except ConnectionRefusedError:
                        await asyncio.sleep(0.01)
                else:
                    pytest.fail("TCP listener did not start")
                writer.write(frame(b"\x08\x03"))
                await writer.drain()
                # The failed session frees the downstream client with a clean
                # close instead of wedging the socket.
                assert await asyncio.wait_for(reader.read(1), 2) == b""
                writer.close()
                await writer.wait_closed()
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())
    session_logs = [
        record
        for record in caplog.records
        if record.name == "meshtastic.interface_proxy.server"
        and record.levelno == logging.ERROR
    ]
    assert len(session_logs) == 1
    record = session_logs[0]
    assert record.exc_info is None
    assert record.getMessage() == (
        "TCP proxy session failed: WebSocket upstream receive failed"
    )


def test_proxy_cli_reports_missing_extra_in_ble_peripheral_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An optional-extra failure exits cleanly with ble-peripheral output too."""
    import argparse

    from meshtastic.interface_proxy import server

    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        parser,
        version="test",
        argv=[
            "--interface-proxy-in",
            "ws://127.0.0.1:1",
            "--interface-proxy-out",
            "ble-peripheral",
            "--interface-proxy-allow-public",
        ],
    )

    async def fail(_options: ProxyOptions) -> None:
        raise ImportError("No module named 'websockets'")

    monkeypatch.setattr(server, "serve", fail)
    hooks = MagicMock()
    hooks.cli_exit.side_effect = SystemExit(1)
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.run_common(args, parser, hooks)
    assert exc_info.value.code == 1
    hooks.cli_exit.assert_called_once_with(
        "Interface proxy failed: No module named 'websockets'", 1
    )


def test_proxy_cli_catches_websocket_exception_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raw WebSocketException still uses the proxy failure seam."""
    import argparse

    from websockets.exceptions import InvalidMessage

    from meshtastic.interface_proxy import server

    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        parser,
        version="test",
        argv=[
            "--interface-proxy-in",
            "serial:/dev/ttyUSB0",
            "--interface-proxy-out",
            "pty",
        ],
    )

    async def fail(_options: ProxyOptions) -> None:
        raise InvalidMessage("simulated handshake failure")

    monkeypatch.setattr(server, "serve", fail)
    hooks = MagicMock()
    hooks.cli_exit.side_effect = SystemExit(1)
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.run_common(args, parser, hooks)
    assert exc_info.value.code == 1
    hooks.cli_exit.assert_called_once_with(
        "Interface proxy failed: simulated handshake failure", 1
    )


def test_serial_cancelled_acquisition_closes_late_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation cannot abandon a serial handle still opening in its worker."""
    import threading

    import serial

    from meshtastic.interface_proxy.channels import SerialChannel

    async def scenario() -> None:
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        port = MagicMock()

        def open_port() -> None:
            loop.call_soon_threadsafe(started.set)
            if not release.wait(2):
                raise TimeoutError("test did not release serial open")

        port.open.side_effect = open_port
        monkeypatch.setattr(serial, "Serial", lambda **_kwargs: port)
        task = asyncio.create_task(SerialChannel.open("/dev/fake"))
        try:
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            port.close.assert_called_once()
        finally:
            release.set()

    asyncio.run(scenario())


def test_ble_peripheral_fatal_error_stops_queued_writes() -> None:
    """A terminal overflow must be reported even while more writes are queued."""

    async def scenario() -> None:
        channel = BLEPeripheralChannel(MagicMock(), BLEMailbox())
        channel._incoming.put_nowait(b"\x08\x01")
        channel._fatal = OverflowError("TORADIO queue overflow")
        with pytest.raises(RuntimeError, match="BLE peripheral session failed") as exc:
            await channel.recv()
        assert isinstance(exc.value.__cause__, OverflowError)

    asyncio.run(scenario())


def test_ble_peripheral_send_waits_for_queue_space() -> None:
    """A slow central reading FROMRADIO applies backpressure, not overflow."""

    async def scenario() -> None:
        channel = BLEPeripheralChannel(MagicMock(), BLEMailbox(capacity=1))
        await channel.send(b"\x08\x01")
        assert channel.mailbox.full()
        blocked = asyncio.create_task(channel.send(b"\x10\x02"))
        await asyncio.sleep(0)
        assert not blocked.done()
        assert channel.mailbox.pop() == b"\x08\x01"
        channel._signal_outgoing_space()
        await asyncio.wait_for(blocked, 1)
        assert channel.mailbox.pop() == b"\x10\x02"

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "posix", reason="PTY is available on POSIX")
def test_pty_silent_client_close_does_not_end_session() -> None:
    """A client that never writes is not treated as an observed, closed client."""

    async def scenario() -> None:
        channel = PTYChannel.create()
        try:
            slave = os.open(channel.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            os.close(slave)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(channel.recv(), 0.05)
        finally:
            await channel.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["recv", "send"])
def test_serial_cancellation_finishes_io_before_close(operation: str) -> None:
    """Port shutdown must wait for a cancelled read/write's worker to finish."""
    import threading

    from meshtastic.interface_proxy.channels import SerialChannel

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        finished = threading.Event()

        def read(_size: int) -> bytes:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(2)
            finished.set()
            return b""

        def write(data: bytes) -> int:
            read(len(data))
            return len(data)

        port = MagicMock()
        port.read.side_effect = read
        port.write.side_effect = write
        port.close.side_effect = lambda: finished.is_set() or pytest.fail(
            "port closed while serial I/O was still running"
        )
        channel = SerialChannel(port)
        task = asyncio.create_task(
            channel.recv() if operation == "recv" else channel.send(b"\x08\x01")
        )
        try:
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            await channel.close()
            port.close.assert_called_once()
        finally:
            release.set()

    asyncio.run(scenario())


def test_ble_peripheral_reports_backend_startup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backend-specific advertising failures become normal CLI transport errors."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "meshtastic.interface_proxy.endpoints._install_advertising",
        lambda _server: None,
    )
    monkeypatch.setattr(
        "meshtastic.interface_proxy.endpoints._install_request_handler",
        lambda _server: None,
    )

    class BackendError(Exception):
        pass

    async def scenario() -> None:
        server = MagicMock()
        server.add_new_service = AsyncMock()
        server.add_new_characteristic = AsyncMock()
        server.start = AsyncMock(side_effect=BackendError("advertisement rejected"))
        server.stop = AsyncMock()
        original_alias = object()
        properties = server.adapter.get_interface.return_value
        properties.call_get = AsyncMock(return_value=original_alias)
        properties.call_set = AsyncMock()
        monkeypatch.setitem(
            sys.modules,
            "bless",
            types.SimpleNamespace(
                BlessServer=lambda **_kwargs: server,
                GATTAttributePermissions=types.SimpleNamespace(writeable=1, readable=2),
                GATTCharacteristicProperties=types.SimpleNamespace(
                    write=1, write_without_response=2, read=4, notify=8
                ),
            ),
        )
        with pytest.raises(RuntimeError, match="advertisement rejected") as exc:
            await BLEPeripheralChannel.start("Meshtastic_FEED")
        assert isinstance(exc.value.__cause__, BackendError)
        # Controller-level registration failures point at the adapter canary.
        assert "bluetoothctl advertise on" in str(exc.value)
        server.stop.assert_awaited_once()
        if sys.platform == "linux":
            properties.call_set.assert_awaited_once_with(
                "org.bluez.Adapter1", "Alias", original_alias
            )

        server.start = AsyncMock(side_effect=BackendError("could not connect bus"))
        with pytest.raises(RuntimeError, match="could not connect bus") as plain:
            await BLEPeripheralChannel.start("Meshtastic_FEED")
        assert "bluetoothctl" not in str(plain.value)

    asyncio.run(scenario())


def test_ble_peripheral_releases_bus_when_unregistering_fails() -> None:
    """A failed advertisement unregister must not retain the GATT application."""
    from unittest.mock import AsyncMock

    async def scenario() -> None:
        server = MagicMock()
        server.stop = AsyncMock(side_effect=Exception("advertisement not registered"))
        channel = BLEPeripheralChannel(server, BLEMailbox())
        with pytest.raises(RuntimeError, match="shutdown failed"):
            await channel.close()
        server.bus.disconnect.assert_called_once()

    asyncio.run(scenario())


@pytest.mark.parametrize("claim_raises", [False, True])
def test_ble_central_double_cancel_during_worker_claim_releases_registry(
    monkeypatch: pytest.MonkeyPatch,
    clear_ble_registry: None,
    claim_raises: bool,
) -> None:
    """Two cancellations cannot strand a claim or mask the original cancellation."""
    address = "AA:BB:CC:DD:EE:FF"
    claimed = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    retired = threading.Event()
    real_claim = channels_mod._try_claim_ble_address
    real_clear = gating._clear_connecting

    def clear(target: str | None, *, owner: object | None = None) -> None:
        real_clear(target, owner=owner)
        retired.set()

    monkeypatch.setattr(channels_mod, "_clear_connecting", clear)

    def gated_claim(
        target: str, owner: object, aborted: threading.Event | None = None
    ) -> bool:
        try:
            result = False if claim_raises else real_claim(target, owner, aborted)
            claimed.set()
            if not release.wait(timeout=5):
                raise AssertionError("test never released the claim worker")
            if claim_raises:
                raise OSError("claim worker failed")
            return result
        finally:
            completed.set()

    async def scenario() -> None:
        _patch_bleak_client(monkeypatch, _central_bleak_client())
        monkeypatch.setattr(channels_mod, "_try_claim_ble_address", gated_claim)
        opening = asyncio.create_task(BLECentralChannel.open(address))
        try:
            assert await asyncio.to_thread(claimed.wait, 2)
            assert gating._is_currently_connected_elsewhere(address) is (
                not claim_raises
            )
            opening.cancel()
            await asyncio.sleep(0)
            opening.cancel()
            with pytest.raises(asyncio.CancelledError) as cancel_info:
                await opening
        finally:
            release.set()
        assert await asyncio.to_thread(completed.wait, 2)
        if not claim_raises:
            assert await asyncio.to_thread(retired.wait, 2)
        # The raised cancellation keeps the aborted link's frames alive, so a
        # stranded claim cannot hide behind dead-owner weakref pruning before
        # this check; an embedder that logs the error holds the same
        # reference for far longer.
        assert isinstance(cancel_info.value, asyncio.CancelledError)
        assert not gating._is_currently_connected_elsewhere(address)

    asyncio.run(scenario())


def test_ble_central_cancelled_claim_release_survives_loop_teardown(
    monkeypatch: pytest.MonkeyPatch, clear_ble_registry: None
) -> None:
    """The claim release cannot depend on the caller's event loop surviving.

    An embedder that closes its loop without joining background claim threads can have the loop
    gone before the claim worker finishes, so the release must run on the
    worker side. The surfaced CancelledError stays referenced because
    embedders log it, keeping the aborted link alive.
    """
    address = "AA:BB:CC:DD:EE:FF"
    claimed = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    retired = threading.Event()
    real_claim = channels_mod._try_claim_ble_address
    real_clear = gating._clear_connecting

    def clear(target: str | None, *, owner: object | None = None) -> None:
        real_clear(target, owner=owner)
        retired.set()

    monkeypatch.setattr(channels_mod, "_clear_connecting", clear)

    def gated_claim(
        target: str, owner: object, aborted: threading.Event | None = None
    ) -> bool:
        try:
            result = real_claim(target, owner, aborted)
            claimed.set()
            if not release.wait(timeout=5):
                raise AssertionError("test never released the claim worker")
            return result
        finally:
            completed.set()

    def scenario() -> list[BaseException]:
        _patch_bleak_client(monkeypatch, _central_bleak_client())
        monkeypatch.setattr(channels_mod, "_try_claim_ble_address", gated_claim)

        async def run() -> list[BaseException]:
            opening = asyncio.create_task(BLECentralChannel.open(address))
            assert await asyncio.to_thread(claimed.wait, 2)
            assert gating._is_currently_connected_elsewhere(address)
            opening.cancel()
            await asyncio.sleep(0)
            opening.cancel()
            surfaced: list[BaseException] = []
            try:
                await opening
            except asyncio.CancelledError as exc:
                surfaced.append(exc)
            return surfaced

        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(run())
        finally:
            loop.close()

    try:
        surfaced = scenario()
    finally:
        release.set()
    assert completed.wait(2)
    assert retired.wait(2)
    # surfaced pins the aborted link exactly like an embedder's error log;
    # the registry must still be clear with no loop running anywhere.
    assert surfaced
    assert not gating._is_currently_connected_elsewhere(address)


def test_proxy_rejects_websocket_output() -> None:
    """A websocket spelling on output names the unsupported direction."""
    for downstream in ("ws://127.0.0.1:4403", "wss:127.0.0.1:4403"):
        with pytest.raises(ValueError, match="WebSocket proxy output is not supported"):
            ProxyOptions("serial:/dev/ttyUSB0", downstream).validate()


def test_proxy_rejects_bare_ws_input_scheme() -> None:
    """A ws: URI without the // authority form lists the accepted inputs."""
    with pytest.raises(ValueError, match="or a ws:// or wss:// URL"):
        ProxyOptions("ws:127.0.0.1:9080", "pty").validate()
    with pytest.raises(ValueError, match="or a ws:// or wss:// URL"):
        asyncio.run(connect_upstream("ws:127.0.0.1:9080"))
    with pytest.raises(ValueError, match="or a ws:// or wss:// URL"):
        asyncio.run(connect_upstream("foo:bar"))


def test_wss_proxy_input_trusts_local_ca(tmp_path: Any) -> None:
    """System trust rejects the self-signed listener; a CA flag file accepts it."""
    import shutil
    import subprocess

    from websockets.asyncio.server import serve

    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("OpenSSL CLI is unavailable")
    certificate = tmp_path / "ca.pem"
    key = tmp_path / "key.pem"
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
        timeout=10,
    )
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(str(certificate), str(key))

    async def echo(websocket: Any) -> None:
        async for message in websocket:
            await websocket.send(message)

    async def scenario() -> None:
        async with serve(
            echo, "127.0.0.1", 0, ssl=server_tls, ping_interval=None
        ) as server:
            port = server.sockets[0].getsockname()[1]
            url = f"wss://127.0.0.1:{port}"
            with pytest.raises(OSError, match="CERTIFICATE_VERIFY_FAILED"):
                await connect_upstream(url)
            channel = await connect_upstream(
                url,
                ws_tls_context=ssl.create_default_context(cafile=str(certificate)),
            )
            try:
                await channel.send(b"\x08\x01")
                assert await asyncio.wait_for(channel.recv(), 2) == b"\x08\x01"
            finally:
                await channel.close()

    asyncio.run(scenario())


def test_websocket_input_channel_round_trips_whole_frames() -> None:
    """Binary frames pass through without stream re-framing in either direction."""
    from websockets.asyncio.server import serve

    received: list[bytes] = []

    async def echo(websocket: Any) -> None:
        async for message in websocket:
            assert isinstance(message, bytes)
            received.append(message)
            await websocket.send(message)

    async def scenario() -> None:
        async with serve(echo, "127.0.0.1", port=0, ping_interval=None) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}/api/v1/ws")
            try:
                for payload in (b"\x08\x01", b"x" * 300):
                    await channel.send(payload)
                    assert await asyncio.wait_for(channel.recv(), 2) == payload
            finally:
                await channel.close()
        assert received == [b"\x08\x01", b"x" * 300]

    asyncio.run(scenario())


def test_websocket_input_channel_skips_empty_binary_frames() -> None:
    """An empty binary message carries no packet and does not end the session."""
    from websockets.asyncio.server import serve

    async def empty_then_real(websocket: Any) -> None:
        await websocket.send(b"")
        await websocket.send(b"\x08\x01")
        async for _message in websocket:
            pass

    async def scenario() -> None:
        async with serve(
            empty_then_real, "127.0.0.1", port=0, ping_interval=None
        ) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}")
            try:
                assert await asyncio.wait_for(channel.recv(), 2) == b"\x08\x01"
            finally:
                await channel.close()

    asyncio.run(scenario())


def test_websocket_input_channel_treats_text_frames_as_protocol_errors() -> None:
    """A text frame raises instead of being forwarded as a packet."""
    from websockets.asyncio.server import serve

    async def text_sender(websocket: Any) -> None:
        await websocket.send("not protobuf")
        async for _message in websocket:
            pass

    async def scenario() -> None:
        async with serve(
            text_sender, "127.0.0.1", port=0, ping_interval=None
        ) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}")
            try:
                with pytest.raises(RuntimeError, match="text frame"):
                    await asyncio.wait_for(channel.recv(), 2)
            finally:
                await channel.close()

    asyncio.run(scenario())


def test_websocket_input_channel_reports_takeover_as_clean_eof() -> None:
    """Another client taking the radio slot ends the bridge without reconnecting."""
    from websockets.asyncio.server import serve

    async def replaced(websocket: Any) -> None:
        await websocket.recv()
        await websocket.close(code=4001, reason="replaced")

    async def scenario() -> None:
        async with serve(replaced, "127.0.0.1", port=0, ping_interval=None) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}")
            try:
                await channel.send(b"\x08\x01")
                assert await asyncio.wait_for(channel.recv(), 2) is None
            finally:
                await channel.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("code", [1000, 1001, 4001])
def test_websocket_input_channel_normal_close_codes_end_session(code: int) -> None:
    """Peer closes with 1000, 1001, and the 4001 slot takeover report EOF."""
    from websockets.asyncio.server import serve

    async def closer(websocket: Any) -> None:
        await websocket.recv()
        await websocket.close(code=code)

    async def scenario() -> None:
        async with serve(closer, "127.0.0.1", port=0, ping_interval=None) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}")
            try:
                await channel.send(b"\x08\x01")
                assert await asyncio.wait_for(channel.recv(), 2) is None
            finally:
                await channel.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("code", [1002, 1009, 1011])
def test_websocket_input_channel_peer_error_closes_raise(code: int) -> None:
    """A peer error close code is a failure, not a clean radio EOF."""
    from websockets.asyncio.server import serve

    async def error_closer(websocket: Any) -> None:
        await websocket.recv()
        await websocket.close(code=code, reason="upstream error")

    async def scenario() -> None:
        async with serve(
            error_closer, "127.0.0.1", port=0, ping_interval=None
        ) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}")
            try:
                await channel.send(b"\x08\x01")
                with pytest.raises(
                    RuntimeError, match="WebSocket upstream receive failed"
                ):
                    await asyncio.wait_for(channel.recv(), 2)
            finally:
                await channel.close()

    asyncio.run(scenario())


def test_websocket_input_channel_reports_oversize_frame_as_failure() -> None:
    """An upstream frame beyond the 512-byte limit raises instead of ending the session."""
    from websockets.asyncio.server import serve

    async def oversize_sender(websocket: Any) -> None:
        await websocket.send(b"x" * 600)
        async for _message in websocket:
            pass

    async def scenario() -> None:
        async with serve(
            oversize_sender, "127.0.0.1", port=0, ping_interval=None
        ) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}")
            try:
                with pytest.raises(
                    RuntimeError, match="WebSocket upstream receive failed"
                ):
                    await asyncio.wait_for(channel.recv(), 2)
            finally:
                await channel.close()

    asyncio.run(scenario())


def test_websocket_input_channel_reports_abrupt_drop_as_failure() -> None:
    """An upstream drop without a close frame raises instead of posing as EOF."""
    from websockets.asyncio.server import serve

    async def aborter(websocket: Any) -> None:
        await websocket.recv()
        websocket.transport.abort()

    async def scenario() -> None:
        async with serve(aborter, "127.0.0.1", port=0, ping_interval=None) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}")
            try:
                await channel.send(b"\x08\x01")
                with pytest.raises(
                    RuntimeError, match="WebSocket upstream receive failed"
                ):
                    await asyncio.wait_for(channel.recv(), 2)
            finally:
                await channel.close()

    asyncio.run(scenario())


def test_websocket_input_channel_reports_send_after_close_as_failure() -> None:
    """A send racing a completed close raises instead of escaping the bridge."""
    from websockets.asyncio.server import serve

    async def one_message_then_close(websocket: Any) -> None:
        await websocket.recv()
        await websocket.close(code=1000)

    async def scenario() -> None:
        async with serve(
            one_message_then_close, "127.0.0.1", port=0, ping_interval=None
        ) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}")
            try:
                await channel.send(b"\x08\x01")
                assert await asyncio.wait_for(channel.recv(), 2) is None
                with pytest.raises(RuntimeError, match="WebSocket upstream send"):
                    await channel.send(b"\x08\x01")
            finally:
                await channel.close()

    asyncio.run(scenario())


def test_websocket_open_reports_rejected_upgrade_without_connection_detail() -> None:
    """A rejected opening handshake reports the HTTP status and no other detail."""
    from meshtastic.interface_proxy.ws_input import WebSocketInputChannel

    async def reject_upgrade(reader: Any, writer: Any) -> None:
        writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def scenario() -> None:
        server = await asyncio.start_server(reject_upgrade, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            with pytest.raises(RuntimeError) as exc_info:
                await asyncio.wait_for(
                    WebSocketInputChannel.open(f"ws://127.0.0.1:{port}"), 2
                )
            assert str(exc_info.value) == (
                "WebSocket upgrade rejected (HTTP 404). "
                "Check the web listener port and PhoneAPI route."
            )
            assert f"127.0.0.1:{port}" not in str(exc_info.value)
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_websocket_input_channel_debug_logging_excludes_frame_payloads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Wire logging cannot emit frame payloads under debug logging."""
    import logging

    from websockets.asyncio.server import serve

    secret = b"\x08\x01proxy-psk-secret"

    async def echo(websocket: Any) -> None:
        async for message in websocket:
            await websocket.send(message)

    async def scenario() -> None:
        async with serve(echo, "127.0.0.1", port=0, ping_interval=None) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}")
            try:
                await channel.send(secret)
                assert await asyncio.wait_for(channel.recv(), 2) == secret
            finally:
                await channel.close()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())
    # The client-side library logger would dump whole binary frames if the
    # wire logger were not installed; the wire logger itself sits at WARNING.
    client_side = ("websockets.client", "meshtastic.websocket_wire")
    assert not [record for record in caplog.records if record.name in client_side]
    # The in-process test server still logs at DEBUG, proving capture worked.
    assert any(record.name == "websockets.server" for record in caplog.records)


def test_websocket_open_refuses_redirect_target_connection() -> None:
    """A 3xx upstream surfaces as an error and the redirect target sees no connection."""
    from meshtastic.interface_proxy.ws_input import WebSocketInputChannel

    async def scenario() -> None:
        target_connections: list[None] = []

        async def count_target(reader: Any, writer: Any) -> None:
            target_connections.append(None)
            writer.close()
            await writer.wait_closed()

        async def redirect_upgrade(reader: Any, writer: Any) -> None:
            writer.write(
                b"HTTP/1.1 302 Found\r\n"
                b"Location: ws://127.0.0.1:1\r\n"
                b"Content-Length: 0\r\n\r\n"
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        redirector = await asyncio.start_server(redirect_upgrade, "127.0.0.1", 0)
        target = await asyncio.start_server(count_target, "127.0.0.1", 0)
        redirect_port = redirector.sockets[0].getsockname()[1]
        try:
            with pytest.raises(
                RuntimeError,
                match="WebSocket upgrade rejected \\(HTTP 302\\)",
            ):
                await asyncio.wait_for(
                    WebSocketInputChannel.open(f"ws://127.0.0.1:{redirect_port}"), 2
                )
            await asyncio.sleep(0.1)
            assert target_connections == []
        finally:
            redirector.close()
            target.close()
            await redirector.wait_closed()
            await target.wait_closed()

    asyncio.run(scenario())


def test_websocket_open_ignores_proxy_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connections reach the configured endpoint while ambient proxy settings exist."""
    from websockets.asyncio.server import serve

    monkeypatch.setenv("WS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")

    async def echo(websocket: Any) -> None:
        async for message in websocket:
            await websocket.send(message)

    async def scenario() -> None:
        async with serve(echo, "127.0.0.1", port=0, ping_interval=None) as server:
            port = server.sockets[0].getsockname()[1]
            channel = await connect_upstream(f"ws://127.0.0.1:{port}")
            try:
                await channel.send(b"\x08\x01")
                assert await asyncio.wait_for(channel.recv(), 2) == b"\x08\x01"
            finally:
                await channel.close()

    asyncio.run(scenario())


def test_websocket_upstream_tcp_proxy_round_trip() -> None:
    """A real client exchanges frames in both directions through the proxy."""
    import socket

    from websockets.asyncio.server import serve

    async def push_and_echo(websocket: Any) -> None:
        await websocket.send(b"\x08\x01")
        async for message in websocket:
            await websocket.send(message)

    async def scenario() -> None:
        async with serve(
            push_and_echo, "127.0.0.1", port=0, ping_interval=None
        ) as server:
            upstream_port = server.sockets[0].getsockname()[1]
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = int(probe.getsockname()[1])
            options = ProxyOptions(
                f"ws://127.0.0.1:{upstream_port}", f"tcp:127.0.0.1:{port}"
            )
            task = asyncio.create_task(run_tcp_proxy(options))
            try:
                for _ in range(50):
                    try:
                        reader, writer = await asyncio.open_connection(
                            "127.0.0.1", port
                        )
                        break
                    except ConnectionRefusedError:
                        await asyncio.sleep(0.01)
                else:
                    pytest.fail("TCP listener did not start")
                # A radio-pushed frame arrives framed for the stream client.
                assert await asyncio.wait_for(reader.readexactly(6), 2) == frame(
                    b"\x08\x01"
                )
                writer.write(frame(b"\x08\x03"))
                await writer.drain()
                assert await asyncio.wait_for(reader.readexactly(6), 2) == frame(
                    b"\x08\x03"
                )
                writer.close()
                await writer.wait_closed()
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    asyncio.run(scenario())


def test_open_upstream_passes_ws_ca_tls_context(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CA flag installs a verifying TLS context built from that CA only."""
    import shutil
    import subprocess

    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("OpenSSL CLI is unavailable")
    certificate = tmp_path / "ca.pem"
    key = tmp_path / "key.pem"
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
            "/CN=proxy-ca-test",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )

    from meshtastic.interface_proxy import server as server_mod

    opened: list[dict[str, Any]] = []

    async def fake_connect_upstream(uri: str, **kwargs: Any) -> MemoryChannel:
        opened.append({"uri": uri, **kwargs})
        return MemoryChannel()

    monkeypatch.setattr(server_mod, "connect_upstream", fake_connect_upstream)
    asyncio.run(
        server_mod._open_upstream(
            ProxyOptions("wss://radio.example", "pty", ws_ca_path=str(certificate))
        )
    )
    assert opened[0]["uri"] == "wss://radio.example"
    context = opened[0]["ws_tls_context"]
    assert isinstance(context, ssl.SSLContext)
    # Certificate and hostname verification stay on with a private CA.
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    # The supplied CA replaces the system trust store instead of joining it.
    assert len(context.get_ca_certs()) == 1


def test_websocket_input_channel_rejects_tls_context_for_cleartext() -> None:
    """A TLS context is refused on ws:// before any connection is attempted."""
    from meshtastic.interface_proxy.ws_input import WebSocketInputChannel

    with pytest.raises(ValueError, match="wss:// endpoint"):
        asyncio.run(
            WebSocketInputChannel.open(
                "ws://127.0.0.1:1", tls_context=ssl.create_default_context()
            )
        )


def test_proxy_ws_ca_requires_wss_upstream_and_nonempty_path() -> None:
    """The proxy CA flag validates like the direct transport's --websocket-ca."""
    for upstream in ("ws://127.0.0.1:9080", "serial:/dev/ttyUSB0"):
        with pytest.raises(ValueError, match="--interface-proxy-ws-ca requires"):
            ProxyOptions(upstream, "tcp:127.0.0.1:4403", ws_ca_path="ca.pem").validate()
    with pytest.raises(ValueError, match="--interface-proxy-ws-ca requires"):
        ProxyOptions("wss://radio.example", "pty", ws_ca_path="").validate()
    ProxyOptions("wss://radio.example", "pty", ws_ca_path="ca.pem").validate()


def test_open_upstream_omits_ws_tls_context_without_ca(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a CA flag the WebSocket open receives no TLS context."""
    from meshtastic.interface_proxy import server as server_mod

    opened: list[dict[str, Any]] = []

    async def fake_connect_upstream(uri: str, **kwargs: Any) -> MemoryChannel:
        opened.append({"uri": uri, **kwargs})
        return MemoryChannel()

    monkeypatch.setattr(server_mod, "connect_upstream", fake_connect_upstream)
    asyncio.run(server_mod._open_upstream(ProxyOptions("serial:/dev/null", "pty")))
    assert opened[0]["uri"] == "serial:/dev/null"
    assert "ws_tls_context" not in opened[0]


def test_proxy_cli_routes_websocket_input(monkeypatch: pytest.MonkeyPatch) -> None:
    """A wss:// proxy input routes through proxy mode with its CA flag."""
    import argparse

    arg_parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        arg_parser,
        version="test",
        argv=[
            "--interface-proxy-in",
            "wss://radio.example",
            "--interface-proxy-out",
            "tcp:127.0.0.1:4403",
            "--interface-proxy-ws-ca",
            "ca.pem",
        ],
    )
    launched: list[ProxyOptions] = []

    async def fake_serve(options: ProxyOptions) -> None:
        launched.append(options)

    from meshtastic.interface_proxy import server

    monkeypatch.setattr(server, "serve", fake_serve)
    bootstrap.run_common(
        args, arg_parser, MagicMock(), argv=["mtjk", "--interface-proxy-in"]
    )
    assert len(launched) == 1
    assert launched[0].upstream == "wss://radio.example"
    assert launched[0].ws_ca_path == "ca.pem"


@pytest.mark.parametrize(
    "argv",
    [
        [
            "--interface-proxy-in",
            "ws://127.0.0.1:9080",
            "--interface-proxy-out",
            "tcp:127.0.0.1:4403",
            "--interface-proxy-ws-ca",
            "ca.pem",
        ],
        [
            "--interface-proxy-in",
            "wss://radio.example",
            "--interface-proxy-out",
            "tcp:127.0.0.1:4403",
            "--interface-proxy-ws-ca",
            "",
        ],
        [
            "--interface-proxy-in",
            "serial:/dev/ttyUSB0",
            "--interface-proxy-out",
            "ws://127.0.0.1:4403",
        ],
        [
            "--interface-proxy-in",
            "ws:127.0.0.1:9080",
            "--interface-proxy-out",
            "tcp:127.0.0.1:4403",
        ],
    ],
)
def test_proxy_cli_rejects_invalid_websocket_options(argv: list[str]) -> None:
    """Invalid websocket input/output options fail CLI validation with status 2."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(parser, version="test", argv=argv)
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.run_common(args, parser, MagicMock())
    assert exc_info.value.code == 2


def test_proxy_cli_rejects_bare_ws_ca_flag() -> None:
    """The proxy CA flag alone is refused like other proxy-only options."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        parser,
        version="test",
        argv=["--interface-proxy-ws-ca", "ca.pem", "--info"],
    )
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.run_common(args, parser, MagicMock())
    assert exc_info.value.code == 2


def _make_ssl_cert_verify_error() -> ssl.SSLCertVerificationError:
    err = ssl.SSLCertVerificationError(
        1,
        "[SSL: CERTIFICATE_VERIFY_FAILED] Hostname mismatch for 'radio.example'",
    )
    err.reason = "CERTIFICATE_VERIFY_FAILED"
    return err


def _unused_loopback_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _wait_for_tcp_client(
    port: int,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    for _ in range(50):
        try:
            return await asyncio.open_connection("127.0.0.1", port)
        except ConnectionRefusedError:
            await asyncio.sleep(0.01)
    pytest.fail("TCP listener did not start")


def test_tcp_proxy_reports_upstream_connection_refused_concisely(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An upstream ConnectionRefusedError logs one concise line without a traceback."""
    import logging

    closed_port = _unused_loopback_port()
    proxy_port = _unused_loopback_port()

    async def scenario() -> None:
        options = ProxyOptions(
            f"ws://127.0.0.1:{closed_port}/api/v1/ws",
            f"tcp:127.0.0.1:{proxy_port}",
        )
        task = asyncio.create_task(run_tcp_proxy(options))
        try:
            reader, writer = await _wait_for_tcp_client(proxy_port)
            # The failed upstream connect still gives the downstream client a clean close.
            assert await asyncio.wait_for(reader.read(1), 2) == b""
            writer.close()
            await writer.wait_closed()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())
    session_logs = [
        record
        for record in caplog.records
        if record.name == "meshtastic.interface_proxy.server"
        and record.levelno == logging.ERROR
    ]
    assert len(session_logs) == 1
    record = session_logs[0]
    assert record.exc_info is None
    message = record.getMessage()
    assert message == (
        "TCP proxy upstream connect failed: "
        "ConnectionRefusedError (Connection refused)"
    )
    for forbidden in ("127.0.0.1", str(closed_port), "ws://", "/api/v1/ws"):
        assert forbidden not in message


def test_tcp_proxy_repeated_upstream_connect_failures_emit_no_tracebacks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Repeated upstream connect failures stay single-line and free the client slot."""
    import logging

    closed_port = _unused_loopback_port()
    proxy_port = _unused_loopback_port()
    attempts = 5

    async def scenario() -> None:
        options = ProxyOptions(
            f"ws://127.0.0.1:{closed_port}/api/v1/ws",
            f"tcp:127.0.0.1:{proxy_port}",
        )
        task = asyncio.create_task(run_tcp_proxy(options))
        try:
            for _ in range(attempts):
                reader, writer = await _wait_for_tcp_client(proxy_port)
                assert await asyncio.wait_for(reader.read(1), 2) == b""
                writer.close()
                await writer.wait_closed()
                await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    error_logs = [
        record
        for record in caplog.records
        if record.name == "meshtastic.interface_proxy.server"
        and record.levelno == logging.ERROR
    ]
    assert len(error_logs) == attempts
    for record in error_logs:
        assert record.exc_info is None
        message = record.getMessage()
        assert "127.0.0.1" not in message
        assert str(closed_port) not in message
        assert "ws://" not in message
    reject_logs = [
        record
        for record in caplog.records
        if "Rejecting additional TCP proxy client" in record.getMessage()
    ]
    assert reject_logs == []


@pytest.mark.parametrize(
    ("error_factory", "expected_message"),
    [
        (
            lambda: ConnectionResetError(
                errno.ECONNRESET, "Connection reset by peer ('127.0.0.1', 4403)"
            ),
            "TCP proxy upstream connect failed: "
            f"ConnectionResetError ({os.strerror(errno.ECONNRESET)})",
        ),
        (
            lambda: BrokenPipeError(errno.EPIPE, "Broken pipe ('127.0.0.1', 4403)"),
            f"TCP proxy upstream connect failed: BrokenPipeError ({os.strerror(errno.EPIPE)})",
        ),
        (
            lambda: asyncio.TimeoutError("connect to 127.0.0.1:4403 timed out"),
            "TCP proxy upstream connect failed: TimeoutError (timed out)",
        ),
        (
            _make_ssl_cert_verify_error,
            "TCP proxy upstream connect failed: "
            "SSLCertVerificationError (CERTIFICATE_VERIFY_FAILED)",
        ),
        (
            lambda: socket.gaierror(
                socket.EAI_NONAME, "Name or service not known: radio.example"
            ),
            "TCP proxy upstream connect failed: gaierror (name resolution failed)",
        ),
        (
            lambda: OSError(
                "Selected interface has no address compatible with 'radio.example'"
            ),
            "TCP proxy upstream connect failed: OSError",
        ),
        (
            lambda: BleakError("Device AA:BB:CC:DD:EE:FF was not found"),
            "TCP proxy upstream connect failed: BleakError",
        ),
    ],
)
def test_tcp_proxy_reports_other_upstream_connect_errors_concisely(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error_factory: Any,
    expected_message: str,
) -> None:
    """Connect-time transport errors log concisely and allow a fresh next session."""
    import logging

    from meshtastic.interface_proxy import server as server_mod

    proxy_port = _unused_loopback_port()
    attempts = 0
    recovered = MemoryChannel()

    async def flaky_connect(_uri: str, **_kwargs: Any) -> MemoryChannel:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise error_factory()
        return recovered

    monkeypatch.setattr(server_mod, "connect_upstream", flaky_connect)

    async def scenario() -> None:
        options = ProxyOptions(
            "ws://radio.example:4403/api/v1/ws", f"tcp:127.0.0.1:{proxy_port}"
        )
        task = asyncio.create_task(run_tcp_proxy(options))
        try:
            # First client triggers the upstream connect failure and gets EOF.
            reader1, writer1 = await _wait_for_tcp_client(proxy_port)
            assert await asyncio.wait_for(reader1.read(1), 2) == b""
            writer1.close()
            await writer1.wait_closed()
            await asyncio.sleep(0.01)

            # A subsequent client connects into a fresh working session.
            reader2, writer2 = await _wait_for_tcp_client(proxy_port)
            await recovered.incoming.put(b"\x08\x01")
            assert await asyncio.wait_for(reader2.readexactly(6), 2) == frame(
                b"\x08\x01"
            )
            writer2.write(frame(b"\x08\x05"))
            await writer2.drain()
            assert await asyncio.wait_for(recovered.outgoing.get(), 2) == b"\x08\x05"
            writer2.close()
            await writer2.wait_closed()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())
    error_logs = [
        record
        for record in caplog.records
        if record.name == "meshtastic.interface_proxy.server"
        and record.levelno == logging.ERROR
    ]
    assert len(error_logs) == 1
    record = error_logs[0]
    assert record.exc_info is None
    message = record.getMessage()
    assert message == expected_message
    for forbidden in (
        "127.0.0.1",
        "4403",
        "radio.example",
        "AA:BB:CC:DD:EE:FF",
        "ws://",
    ):
        assert forbidden not in message


def test_tcp_proxy_tcp_upstream_connection_refused_concisely(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A refused TCP upstream connect also logs one concise line without endpoint info."""
    import logging

    closed_port = _unused_loopback_port()
    proxy_port = _unused_loopback_port()

    async def scenario() -> None:
        options = ProxyOptions(
            f"tcp:127.0.0.1:{closed_port}", f"tcp:127.0.0.1:{proxy_port}"
        )
        task = asyncio.create_task(run_tcp_proxy(options))
        try:
            reader, writer = await _wait_for_tcp_client(proxy_port)
            assert await asyncio.wait_for(reader.read(1), 2) == b""
            writer.close()
            await writer.wait_closed()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())
    error_logs = [
        record
        for record in caplog.records
        if record.name == "meshtastic.interface_proxy.server"
        and record.levelno == logging.ERROR
    ]
    assert len(error_logs) == 1
    record = error_logs[0]
    assert record.exc_info is None
    message = record.getMessage()
    assert message == (
        "TCP proxy upstream connect failed: "
        "ConnectionRefusedError (Connection refused)"
    )
    assert "127.0.0.1" not in message
    assert str(closed_port) not in message


def test_tcp_proxy_keeps_traceback_for_unexpected_internal_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Genuinely unexpected internal errors still emit a diagnostic traceback."""
    import logging

    from meshtastic.interface_proxy import server as server_mod

    proxy_port = _unused_loopback_port()

    async def buggy_connect(_uri: str, **_kwargs: Any) -> MemoryChannel:
        raise KeyError("unexpected-internal-state")

    monkeypatch.setattr(server_mod, "connect_upstream", buggy_connect)

    async def scenario() -> None:
        options = ProxyOptions("serial:/ignored", f"tcp:127.0.0.1:{proxy_port}")
        task = asyncio.create_task(run_tcp_proxy(options))
        try:
            reader, writer = await _wait_for_tcp_client(proxy_port)
            assert await asyncio.wait_for(reader.read(1), 2) == b""
            writer.close()
            await writer.wait_closed()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())
    error_logs = [
        record
        for record in caplog.records
        if record.name == "meshtastic.interface_proxy.server"
        and record.levelno == logging.ERROR
    ]
    assert len(error_logs) == 1
    assert error_logs[0].exc_info is not None


@pytest.mark.skipif(os.name != "posix", reason="PTY is available on POSIX")
def test_proxy_cli_pty_connection_refused_exits_without_traceback() -> None:
    """PTY mode routes an upstream ConnectionRefusedError through cli_exit."""
    import argparse

    closed_port = _unused_loopback_port()
    parser = argparse.ArgumentParser(add_help=False)
    args = cli_parser.parse_cli_args(
        parser,
        version="test",
        argv=[
            "--interface-proxy-in",
            f"ws://127.0.0.1:{closed_port}/api/v1/ws",
            "--interface-proxy-out",
            "pty",
        ],
    )
    hooks = MagicMock()
    hooks.cli_exit.side_effect = SystemExit(1)
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.run_common(args, parser, hooks)
    assert exc_info.value.code == 1
    message = hooks.cli_exit.call_args[0][0]
    assert message.startswith("Interface proxy failed: ")
