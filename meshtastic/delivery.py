"""Structured observations for a packet sent through the connected radio."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import Enum

from meshtastic._core_constants import BROADCAST_NUM, DECODE_ERROR_KEY
from meshtastic.admin_response import _routing_rejection_reason
from meshtastic.protobuf import mesh_pb2

__all__ = ["DeliveryOutcome", "DeliveryStatus"]


class DeliveryStatus(str, Enum):
    """Why waiting for a packet outcome ended."""

    RECIPIENT_ACK = "recipient_ack"
    RELAY_ACK = "relay_ack"
    ROUTING_REJECTED = "routing_rejected"
    QUEUE_REJECTED = "queue_rejected"
    TIMED_OUT = "timed_out"
    CONNECTION_LOST = "connection_lost"


@dataclass(frozen=True, slots=True)
class DeliveryOutcome:
    """Firmware observations for one outgoing packet.

    A queue result of zero is queue feedback. Routing success is independent
    of queue feedback and cannot verify an application-level change.
    """

    packet_id: int
    destination: int
    status: DeliveryStatus
    queue_result: int | None = None
    relay_ack_received: bool = False
    routing_error: str | int | None = None
    recipient_ack_proof_status: mesh_pb2.MeshPacket.AckProofStatus.ValueType | None = (
        None
    )


class _PendingDelivery:  # pylint: disable=too-many-instance-attributes
    def __init__(self, origin: int, epoch: int = 0) -> None:
        self.origin = origin
        self.epoch = epoch
        self.packet: mesh_pb2.MeshPacket | None = None
        self.done = threading.Event()
        self.status: DeliveryStatus | None = None
        self.queue_result: int | None = None
        self.relay_ack_received = False
        self.routing_error: str | int | None = None
        self.recipient_ack_proof_status: (
            mesh_pb2.MeshPacket.AckProofStatus.ValueType | None
        ) = None


class _DeliveryRuntime:
    """Track queue and routing feedback while callers own their packet IDs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[int, _PendingDelivery] = {}
        self._epoch = 0

    def _begin(self, origin: int) -> _PendingDelivery:
        with self._lock:
            return _PendingDelivery(origin, self._epoch)

    def _register(self, pending: _PendingDelivery, packet: mesh_pb2.MeshPacket) -> bool:
        with self._lock:
            if pending.epoch != self._epoch or packet.id in self._pending:
                return False
            pending.packet = packet
            self._pending[packet.id] = pending
            return True

    def _record_queue_result(self, status: mesh_pb2.QueueStatus) -> None:
        with self._lock:
            pending = self._pending.get(status.mesh_packet_id)
            if pending is None:
                return
            if pending.status is not None:
                return
            pending.queue_result = status.res
            if status.res:
                pending.status = DeliveryStatus.QUEUE_REJECTED
                pending.done.set()

    def _record_routing(self, request_id: int, packet: dict[str, object]) -> None:
        decoded = packet.get("decoded")
        if not isinstance(decoded, dict):
            return
        routing = decoded.get("routing")
        if not isinstance(routing, dict) or DECODE_ERROR_KEY in routing:
            return
        sender = packet.get("from")
        if not isinstance(sender, int) or isinstance(sender, bool):
            return
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None or pending.status is not None or pending.packet is None:
                return
            destination = pending.packet.to
            if not destination or sender not in (pending.origin, destination):
                return
            error = _routing_rejection_reason(decoded)
            if error is not None:
                pending.routing_error = error
                pending.status = DeliveryStatus.ROUTING_REJECTED
            elif not (
                routing.get("errorReason") is None
                or routing.get("errorReason") == "NONE"
                or (
                    isinstance(routing.get("errorReason"), int)
                    and not isinstance(routing.get("errorReason"), bool)
                    and routing["errorReason"] == 0
                )
            ):
                return
            elif sender == destination and destination != BROADCAST_NUM:
                pending.status = DeliveryStatus.RECIPIENT_ACK
                raw = packet.get("raw")
                if isinstance(raw, mesh_pb2.MeshPacket):
                    pending.recipient_ack_proof_status = raw.ack_proof_status
            else:
                pending.relay_ack_received = True
                if destination == BROADCAST_NUM:
                    pending.status = DeliveryStatus.RELAY_ACK
            if pending.status is not None:
                pending.done.set()

    def _disconnect(self) -> None:
        with self._lock:
            self._epoch += 1
            for pending in self._pending.values():
                if pending.status is None:
                    pending.status = DeliveryStatus.CONNECTION_LOST
                    pending.done.set()

    def _finish(self, pending: _PendingDelivery) -> DeliveryOutcome | None:
        with self._lock:
            packet = pending.packet
            if packet is None:
                return None
            if self._pending.get(packet.id) is pending:
                del self._pending[packet.id]
            return DeliveryOutcome(
                packet_id=packet.id,
                destination=packet.to,
                status=pending.status or DeliveryStatus.TIMED_OUT,
                queue_result=pending.queue_result,
                relay_ack_received=pending.relay_ack_received,
                routing_error=pending.routing_error,
                recipient_ack_proof_status=pending.recipient_ack_proof_status,
            )
