"""Queue and delivery observations through synchronous packet sends."""

from collections.abc import Callable, Iterator

import pytest

from meshtastic.delivery import DeliveryStatus
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import mesh_pb2, portnums_pb2

pytestmark = pytest.mark.unit
_LOCAL = 42
_REMOTE = 43


@pytest.fixture
def radio(monkeypatch: pytest.MonkeyPatch) -> Iterator[MeshInterface]:
    with MeshInterface() as iface:
        iface.localNode.nodeNum = _LOCAL
        iface.myInfo = mesh_pb2.MyNodeInfo(my_node_num=_LOCAL)
        iface.nodes, iface.nodesByNum = {}, {}
        iface.isConnected.set()
        monkeypatch.setattr(iface, "_send_to_radio_impl", lambda _msg: None)
        yield iface


def _program_send(
    radio: MeshInterface,
    monkeypatch: pytest.MonkeyPatch,
    *,
    queue_result: int | None,
    replies: tuple[tuple[int, mesh_pb2.Routing.Error.ValueType], ...] = (),
    after: Callable[[], None] | None = None,
) -> None:
    def send(message: mesh_pb2.ToRadio) -> None:
        if not message.HasField("packet"):
            return
        assert message.packet.want_ack
        assert message.packet.decoded.payload == b"hello"
        packet_id = message.packet.id
        if queue_result is not None:
            queue_status = mesh_pb2.QueueStatus(
                res=queue_result, free=4, maxlen=4, mesh_packet_id=packet_id
            )
            frame = mesh_pb2.FromRadio(queueStatus=queue_status)
            radio._handle_from_radio(frame.SerializeToString())
        for source, error in replies:
            reply = mesh_pb2.MeshPacket(to=_LOCAL)
            if source == _REMOTE and error == mesh_pb2.Routing.NONE:
                reply.ack_proof_status = mesh_pb2.MeshPacket.ACK_PROOF_VALID
            setattr(reply, "from", source)
            reply.decoded.request_id = packet_id
            reply.decoded.portnum = portnums_pb2.ROUTING_APP
            reply.decoded.payload = mesh_pb2.Routing(
                error_reason=error
            ).SerializeToString()
            frame = mesh_pb2.FromRadio(packet=reply)
            radio._handle_from_radio(frame.SerializeToString())
        if after is not None:
            after()

    monkeypatch.setattr(radio, "_send_to_radio_impl", send)


def test_reports_queue_and_both_routing_observations(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    _program_send(
        radio,
        monkeypatch,
        queue_result=0,
        replies=((_LOCAL, mesh_pb2.Routing.NONE), (_REMOTE, mesh_pb2.Routing.NONE)),
    )
    result = radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.2)
    assert result.status is DeliveryStatus.RECIPIENT_ACK
    assert result.destination == _REMOTE
    assert result.queue_result == 0
    assert result.relay_ack_received
    assert result.recipient_ack_proof_status == mesh_pb2.MeshPacket.ACK_PROOF_VALID


def test_relay_and_unrelated_ack_cannot_confirm_directed_delivery(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    _program_send(
        radio,
        monkeypatch,
        queue_result=0,
        replies=((_LOCAL, mesh_pb2.Routing.NONE), (44, mesh_pb2.Routing.NONE)),
    )
    result = radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.05)
    assert result.status is DeliveryStatus.TIMED_OUT
    assert result.queue_result == 0
    assert result.relay_ack_received


def test_broadcast_can_report_rebroadcast(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    _program_send(
        radio,
        monkeypatch,
        queue_result=None,
        replies=((_LOCAL, mesh_pb2.Routing.NONE),),
    )
    result = radio.sendTextWithOutcome("hello", timeout=0.1)
    assert result.status is DeliveryStatus.RELAY_ACK
    assert result.queue_result is None


def test_zero_queue_status_does_not_hide_a_routing_refusal(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    _program_send(
        radio,
        monkeypatch,
        queue_result=0,
        replies=((_LOCAL, mesh_pb2.Routing.RATE_LIMIT_EXCEEDED),),
    )
    result = radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.1)
    assert result.status is DeliveryStatus.ROUTING_REJECTED
    assert result.queue_result == 0
    assert result.routing_error == "RATE_LIMIT_EXCEEDED"


def test_queue_rejection_and_connection_loss_are_distinct(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    _program_send(radio, monkeypatch, queue_result=-1)
    refused = radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.1)
    assert refused.status is DeliveryStatus.QUEUE_REJECTED
    assert refused.queue_result == -1

    _program_send(radio, monkeypatch, queue_result=None, after=radio._disconnected)
    interrupted = radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.1)
    assert interrupted.status is DeliveryStatus.CONNECTION_LOST


def test_late_queue_rejection_cannot_rewrite_recipient_ack() -> None:
    from meshtastic.delivery import _DeliveryRuntime, _PendingDelivery

    runtime = _DeliveryRuntime()
    pending = _PendingDelivery(_LOCAL)
    packet = mesh_pb2.MeshPacket(id=1, to=_REMOTE)
    assert runtime._register(pending, packet)
    transmit = runtime._managed_send(
        mesh_pb2.ToRadio(packet=packet), lambda _msg: None, lambda: 0
    )
    assert transmit is not None and transmit()
    runtime._record_routing(1, {"from": _REMOTE, "decoded": {"routing": {}}})
    runtime._record_queue_result(mesh_pb2.QueueStatus(mesh_packet_id=1, res=-1))
    result = runtime._finish(pending)
    assert result is not None
    assert result.status is DeliveryStatus.RECIPIENT_ACK
    assert result.queue_result is None


@pytest.mark.parametrize("reason", [False, 0.0, "UNKNOWN_REASON"])
def test_malformed_routing_does_not_confirm_delivery(reason: object) -> None:
    from meshtastic.delivery import _DeliveryRuntime, _PendingDelivery

    runtime = _DeliveryRuntime()
    pending = _PendingDelivery(_LOCAL)
    packet = mesh_pb2.MeshPacket(id=1, to=_REMOTE)
    assert runtime._register(pending, packet)
    transmit = runtime._managed_send(
        mesh_pb2.ToRadio(packet=packet), lambda _msg: None, lambda: 0
    )
    assert transmit is not None and transmit()
    runtime._record_routing(
        1, {"from": _REMOTE, "decoded": {"routing": {"errorReason": reason}}}
    )
    assert not pending.done.is_set()


def test_disconnect_rejects_only_retired_connection_generations() -> None:
    from meshtastic.delivery import _DeliveryRuntime

    runtime = _DeliveryRuntime()
    previous = runtime._begin(_LOCAL)
    runtime._disconnect(0)
    packet = mesh_pb2.MeshPacket(id=1, to=_REMOTE)
    assert not runtime._register(previous, packet)
    assert runtime._finish(previous) is None
    current = runtime._begin(_LOCAL, generation=1)
    assert runtime._register(current, packet)
    runtime._disconnect(0)
    transmit = runtime._managed_send(
        mesh_pb2.ToRadio(packet=packet), lambda _msg: None, lambda: 1
    )
    assert transmit is not None and transmit()
    runtime._record_routing(1, {"from": _REMOTE, "decoded": {"routing": {}}})
    result = runtime._finish(current)
    assert result is not None and result.status is DeliveryStatus.RECIPIENT_ACK


@pytest.mark.parametrize("late", [False, True])
def test_feedback_obeys_absolute_deadline(
    monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    from types import SimpleNamespace

    from meshtastic import _deadline, delivery

    clock = SimpleNamespace(monotonic=lambda: 1.0)
    monkeypatch.setattr(delivery, "time", clock)
    monkeypatch.setattr(_deadline, "time", clock)
    runtime = delivery._DeliveryRuntime()
    pending = runtime._begin(_LOCAL, deadline=2.0)
    packet = mesh_pb2.MeshPacket(id=1, to=_REMOTE)
    assert runtime._register(pending, packet)
    transmit = runtime._managed_send(
        mesh_pb2.ToRadio(packet=packet), lambda _msg: None, lambda: 0
    )
    assert transmit is not None and transmit()
    clock.monotonic = lambda: 3.0 if late else 1.5
    runtime._record_routing(1, {"from": _REMOTE, "decoded": {"routing": {}}})
    clock.monotonic = lambda: 4.0
    runtime._record_queue_result(mesh_pb2.QueueStatus(mesh_packet_id=1, res=-1))
    result = runtime._finish(pending)
    assert result is not None
    assert result.status is (
        DeliveryStatus.TIMED_OUT if late else DeliveryStatus.RECIPIENT_ACK
    )
    assert result.queue_result is None


def test_queue_deadline_before_submission_raises(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from meshtastic._deadline import _DeadlineExpired

    radio.queueStatus = mesh_pb2.QueueStatus(free=0, maxlen=4)
    send = Mock()
    monkeypatch.setattr(radio, "_send_to_radio_impl", send)
    with pytest.raises(_DeadlineExpired):
        radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.02)
    send.assert_not_called()
    assert not radio.queue
    assert not radio._delivery_runtime._pending
    assert not radio._queue_send_runtime._managed_sends


def test_replacement_between_registration_and_send_is_not_used(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    original = radio._send_packet
    send = Mock()
    monkeypatch.setattr(radio, "_send_to_radio_impl", send)

    def replace(
        packet: mesh_pb2.MeshPacket, *args: object, **kwargs: object
    ) -> mesh_pb2.MeshPacket:
        radio._disconnected()
        radio._bump_connection_generation()
        radio.isConnected.set()
        return original(packet, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(radio, "_send_packet", replace)
    with pytest.raises(radio.MeshInterfaceError, match="before packet submission"):
        radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.2)
    send.assert_not_called()
    assert not radio.queue


def test_connection_loss_during_transport_error_preserves_outcome(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disconnect(_message: mesh_pb2.ToRadio) -> None:
        radio._disconnected()
        raise OSError("transport closed")

    monkeypatch.setattr(radio, "_send_to_radio_impl", disconnect)
    result = radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.2)
    assert result.status is DeliveryStatus.CONNECTION_LOST
    assert not radio.queue


def test_terminal_ack_survives_later_send_error(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail() -> None:
        raise OSError("later transport error")

    _program_send(
        radio,
        monkeypatch,
        queue_result=0,
        replies=((_REMOTE, mesh_pb2.Routing.NONE),),
        after=fail,
    )
    result = radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.2)
    assert result.status is DeliveryStatus.RECIPIENT_ACK
    assert not radio.queue


def test_unacknowledged_transport_error_is_not_an_outcome(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_message: mesh_pb2.ToRadio) -> None:
        raise OSError("write failed")

    monkeypatch.setattr(radio, "_send_to_radio_impl", fail)
    with pytest.raises(OSError, match="write failed"):
        radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.2)
    assert not radio.queue


def test_ack_survives_failure_draining_another_queued_packet(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = mesh_pb2.ToRadio(packet=mesh_pb2.MeshPacket(id=123, to=_REMOTE))
    seen: list[int] = []

    def send(message: mesh_pb2.ToRadio) -> None:
        if not message.HasField("packet"):
            return
        seen.append(message.packet.id)
        if message.packet.id == second.packet.id:
            raise OSError("unrelated queued send failed")
        reply = mesh_pb2.MeshPacket(to=_LOCAL)
        setattr(reply, "from", _REMOTE)
        reply.decoded.request_id = message.packet.id
        reply.decoded.portnum = portnums_pb2.PortNum.ROUTING_APP
        reply.decoded.payload = mesh_pb2.Routing().SerializeToString()
        radio._handle_from_radio(mesh_pb2.FromRadio(packet=reply).SerializeToString())
        with radio._queue_lock:
            radio.queue[second.packet.id] = second

    monkeypatch.setattr(radio, "_send_to_radio_impl", send)
    result = radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.2)
    assert result.status is DeliveryStatus.RECIPIENT_ACK
    assert seen == [result.packet_id, second.packet.id]
    assert radio.queue[second.packet.id] is second
    assert not radio._queue_send_runtime._managed_sends


def test_generation_fence_rejects_replacement_at_transport_binding(
    radio: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    from meshtastic.mesh_interface_runtime.connection_fence import (
        _connection_fence_expected,
        _connection_fence_is_stale,
    )

    def send(message: mesh_pb2.ToRadio) -> None:
        if not message.HasField("packet"):
            return
        radio._bump_connection_generation()
        _connection_fence_is_stale(radio._connection_generation)
        pytest.fail("A retired delivery reached the replacement transport")

    monkeypatch.setattr(radio, "_send_to_radio_impl", send)
    with pytest.raises(ConnectionError, match="before packet submission"):
        radio.sendTextWithOutcome("hello", _REMOTE, timeout=0.2)
    assert _connection_fence_expected() is None
    assert not radio.queue


def test_managed_write_uses_its_own_deadline() -> None:
    from meshtastic._deadline import _current_deadline, _operation_deadline
    from meshtastic.delivery import _DeliveryRuntime

    runtime = _DeliveryRuntime()
    packet = mesh_pb2.MeshPacket(id=1, to=_REMOTE)
    with _operation_deadline(5) as owner_deadline:
        pending = runtime._begin(_LOCAL, deadline=owner_deadline)
    assert runtime._register(pending, packet)

    def send(_message: mesh_pb2.ToRadio) -> None:
        assert _current_deadline() == owner_deadline

    transmit = runtime._managed_send(mesh_pb2.ToRadio(packet=packet), send, lambda: 0)
    assert transmit is not None
    with _operation_deadline(1) as drain_deadline:
        assert transmit()
        assert _current_deadline() == drain_deadline


@pytest.mark.parametrize("reason", ["NONE", "NOT_AUTHORIZED"])
def test_disproved_recipient_feedback_leaves_delivery_pending(reason: str) -> None:
    from meshtastic.delivery import _DeliveryRuntime

    runtime = _DeliveryRuntime()
    packet = mesh_pb2.MeshPacket(id=1, to=_REMOTE)
    pending = runtime._begin(_LOCAL)
    assert runtime._register(pending, packet)
    transmit = runtime._managed_send(
        mesh_pb2.ToRadio(packet=packet), lambda _msg: None, lambda: 0
    )
    assert transmit is not None and transmit()
    runtime._record_routing(
        packet.id,
        {
            "from": _REMOTE,
            "decoded": {"routing": {"errorReason": reason}},
            "raw": mesh_pb2.MeshPacket(
                ack_proof_status=mesh_pb2.MeshPacket.ACK_PROOF_INVALID
            ),
        },
    )
    assert not pending.done.is_set()
