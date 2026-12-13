"""Observe delivery outcomes without a radio.

Purpose: record what a caller sees from ``sendTextWithOutcome`` for a
recipient ACK and for non-ACK terminations, as
``docs/guides/send-outcomes.md`` describes them.
Transport scope: none. The example is device-free and network-free: it builds
a ``MeshInterface`` stand-in whose radio sink answers each transmission with
synthetic ``FromRadio`` frames (queue status and routing feedback), the same
device-free pattern the repository's delivery tests use.
Behavior: for each scenario, program the stand-in with one firmware outcome,
send one directed text, and assert the observed ``DeliveryOutcome`` fields —
``DeliveryStatus``, ``packet_id``, ``relay_ack_received``,
``routing_error``, and ``queue_result``.
Expected output: one ``OK ...`` line per recorded outcome and a final
``PASS delivery_outcomes`` line. Any mismatch raises ``AssertionError`` and
exits non-zero.

The timeout is a failure-detection budget only: every recorded outcome
resolves through an event the moment the stand-in replies.
"""

from __future__ import annotations

from collections.abc import Sequence

from meshtastic.delivery import DeliveryOutcome, DeliveryStatus
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import mesh_pb2, portnums_pb2

LOCAL_NODE_NUM = 42
REMOTE_NODE_NUM = 43
# Failure-detection budget only; outcomes resolve through events.
OUTCOME_TIMEOUT_SECONDS = 5.0
SENT_TEXT = "status check"


def _reply_packet(
    source: int, packet_id: int, error: mesh_pb2.Routing.Error.ValueType
) -> mesh_pb2.MeshPacket:
    """Build one routing-feedback packet the way firmware answers a send."""
    reply = mesh_pb2.MeshPacket(to=LOCAL_NODE_NUM)
    if source == REMOTE_NODE_NUM and error == mesh_pb2.Routing.NONE:
        # A destination ACK carries the radio's proof verdict.
        reply.ack_proof_status = mesh_pb2.MeshPacket.ACK_PROOF_VALID
    setattr(reply, "from", source)
    reply.decoded.request_id = packet_id
    reply.decoded.portnum = portnums_pb2.ROUTING_APP
    reply.decoded.payload = mesh_pb2.Routing(error_reason=error).SerializeToString()
    return reply


def _program_send(
    radio: MeshInterface,
    *,
    queue_result: int | None,
    replies: Sequence[tuple[int, mesh_pb2.Routing.Error.ValueType]] = (),
) -> list[int]:
    """Replace the radio sink with one that answers, and return sent ids."""
    sent_ids: list[int] = []

    def send(message: mesh_pb2.ToRadio) -> None:
        """Feed the observed firmware responses for one transmission."""
        if not message.HasField("packet"):
            return
        packet_id = message.packet.id
        sent_ids.append(packet_id)
        if queue_result is not None:
            status = mesh_pb2.QueueStatus(
                res=queue_result, free=4, maxlen=4, mesh_packet_id=packet_id
            )
            frame = mesh_pb2.FromRadio(queueStatus=status)
            radio._handle_from_radio(frame.SerializeToString())
        for source, error in replies:
            frame = mesh_pb2.FromRadio(packet=_reply_packet(source, packet_id, error))
            radio._handle_from_radio(frame.SerializeToString())

    radio._send_to_radio_impl = send  # type: ignore[assignment]
    return sent_ids


def _assert_recipient_ack(radio: MeshInterface) -> None:
    """Assert that a destination ACK ends the wait and carries the proof verdict."""
    sent_ids = _program_send(
        radio,
        queue_result=0,
        replies=(
            (LOCAL_NODE_NUM, mesh_pb2.Routing.NONE),
            (REMOTE_NODE_NUM, mesh_pb2.Routing.NONE),
        ),
    )
    result = radio.sendTextWithOutcome(
        SENT_TEXT, REMOTE_NODE_NUM, timeout=OUTCOME_TIMEOUT_SECONDS
    )
    assert isinstance(result, DeliveryOutcome)
    assert result.status is DeliveryStatus.RECIPIENT_ACK, result.status
    assert result.destination == REMOTE_NODE_NUM, result.destination
    assert result.packet_id == sent_ids[0], (result.packet_id, sent_ids)
    assert result.queue_result == 0, result.queue_result
    assert result.relay_ack_received, result.relay_ack_received
    assert result.recipient_ack_proof_status == mesh_pb2.MeshPacket.ACK_PROOF_VALID
    print("OK recipient ACK: packet_id, queue_result, relay ACK, proof verdict")


def _assert_routing_rejected(radio: MeshInterface) -> None:
    """Assert that a firmware routing error names the reason and is not an ACK."""
    sent_ids = _program_send(
        radio,
        queue_result=0,
        replies=((LOCAL_NODE_NUM, mesh_pb2.Routing.RATE_LIMIT_EXCEEDED),),
    )
    result = radio.sendTextWithOutcome(
        SENT_TEXT, REMOTE_NODE_NUM, timeout=OUTCOME_TIMEOUT_SECONDS
    )
    assert result.status is DeliveryStatus.ROUTING_REJECTED, result.status
    assert result.routing_error == "RATE_LIMIT_EXCEEDED", result.routing_error
    assert result.queue_result == 0, result.queue_result
    assert not result.relay_ack_received, result.relay_ack_received
    assert result.packet_id == sent_ids[0], (result.packet_id, sent_ids)
    print("OK routing rejection: routing_error names the firmware reason")


def _assert_queue_rejected(radio: MeshInterface) -> None:
    """Assert that a nonzero firmware queue result ends the wait before transmission."""
    sent_ids = _program_send(radio, queue_result=-1)
    result = radio.sendTextWithOutcome(
        SENT_TEXT, REMOTE_NODE_NUM, timeout=OUTCOME_TIMEOUT_SECONDS
    )
    assert result.status is DeliveryStatus.QUEUE_REJECTED, result.status
    assert result.queue_result == -1, result.queue_result
    assert result.routing_error is None, result.routing_error
    assert result.packet_id == sent_ids[0], (result.packet_id, sent_ids)
    print("OK queue rejection: queue_result carries the firmware value")


def _stand_in_radio() -> MeshInterface:
    """Build the in-process radio stand-in with real protocol state."""
    radio = MeshInterface()
    radio.localNode.nodeNum = LOCAL_NODE_NUM
    radio.myInfo = mesh_pb2.MyNodeInfo(my_node_num=LOCAL_NODE_NUM)
    radio.nodes = {}
    radio.nodesByNum = {}
    radio.isConnected.set()
    return radio


def main() -> int:
    """Assert every recorded delivery outcome contract."""
    if not __debug__:
        raise RuntimeError("Contract examples require assertions to be enabled")
    with _stand_in_radio() as radio:
        _assert_recipient_ack(radio)
        _assert_routing_rejected(radio)
        _assert_queue_rejected(radio)
    print("PASS delivery_outcomes")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:  # pragma: no cover - interactive interrupt
        raise SystemExit(130) from None
