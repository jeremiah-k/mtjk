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
    runtime._register(pending, mesh_pb2.MeshPacket(id=1, to=_REMOTE))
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
    runtime._register(pending, mesh_pb2.MeshPacket(id=1, to=_REMOTE))
    runtime._record_routing(
        1, {"from": _REMOTE, "decoded": {"routing": {"errorReason": reason}}}
    )
    assert not pending.done.is_set()


def test_disconnect_rejects_registration_from_previous_epoch() -> None:
    from meshtastic.delivery import _DeliveryRuntime

    runtime = _DeliveryRuntime()
    previous = runtime._begin(_LOCAL)
    runtime._disconnect()
    packet = mesh_pb2.MeshPacket(id=1, to=_REMOTE)
    assert not runtime._register(previous, packet)
    assert runtime._finish(previous) is None
    current = runtime._begin(_LOCAL)
    assert runtime._register(current, packet)
    runtime._record_routing(1, {"from": _REMOTE, "decoded": {"routing": {}}})
    result = runtime._finish(current)
    assert result is not None and result.status is DeliveryStatus.RECIPIENT_ACK
