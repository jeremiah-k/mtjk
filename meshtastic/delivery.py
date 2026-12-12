"""Structured observations for a packet sent through the connected radio."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from meshtastic._core_constants import BROADCAST_NUM, DECODE_ERROR_KEY
from meshtastic._deadline import _remaining_timeout, _use_deadline
from meshtastic.admin_response import _routing_rejection_reason
from meshtastic.mesh_interface_runtime.connection_fence import (
    _connection_fence_begin,
    _connection_fence_end,
    _connection_fence_expected,
    _connection_fence_strict,
    _ConnectionFenceExpired,
)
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
    def __init__(
        self,
        origin: int,
        deadline: float | None = None,
        generation: int = 0,
    ) -> None:
        self.origin = origin
        self.deadline = deadline
        self.generation = generation
        self.started = False
        self.submitted = False
        self.finished = False
        self.send_error: Exception | None = None
        self.packet: mesh_pb2.MeshPacket | None = None
        self.done = threading.Event()
        self.status: DeliveryStatus | None = None
        self.queue_result: int | None = None
        self.relay_ack_received = False
        self.routing_error: str | int | None = None
        self.recipient_ack_proof_status: (
            mesh_pb2.MeshPacket.AckProofStatus.ValueType | None
        ) = None


@dataclass(frozen=True, slots=True)
class _ManagedSend:
    """Bind a queued transmission and its wakeup to one pending delivery."""

    transmit: Callable[[], bool]
    done: threading.Event

    def __call__(self) -> bool:
        return self.transmit()

    def wait_for_progress(self, delay: float) -> None:
        """Wake a capacity wait early when this delivery ends."""
        self.done.wait(delay)


class _DeliveryRuntime:
    """Track queue and routing feedback while callers own their packet IDs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[int, _PendingDelivery] = {}
        self._retired_generation = -1

    def _begin(
        self, origin: int, deadline: float | None = None, generation: int = 0
    ) -> _PendingDelivery:
        return _PendingDelivery(origin, deadline, generation)

    @staticmethod
    def _expire_locked(pending: _PendingDelivery) -> None:
        if (
            pending.status is None
            and pending.deadline is not None
            and time.monotonic() >= pending.deadline
        ):
            pending.status = DeliveryStatus.TIMED_OUT
            pending.done.set()

    def _managed_send(
        self,
        envelope: mesh_pb2.ToRadio,
        send_impl: Callable[[mesh_pb2.ToRadio], None],
        generation: Callable[[], int],
    ) -> _ManagedSend | None:
        """Bind queue work to the exact delivery, even if another thread drains it."""
        if not envelope.HasField("packet"):
            return None
        with self._lock:
            pending = self._pending.get(envelope.packet.id)
        if pending is None:
            return None

        def transmit() -> bool:
            with self._lock:
                self._expire_locked(pending)
                if pending.finished or pending.status is not None:
                    return False
                if (
                    pending.generation <= self._retired_generation
                    or pending.generation != generation()
                ):
                    pending.status = DeliveryStatus.CONNECTION_LOST
                    pending.done.set()
                    return False
                pending.started = True
            previous = _connection_fence_expected()
            previous_strict = _connection_fence_strict()
            _connection_fence_begin(pending.generation, strict=True)
            try:
                with _use_deadline(pending.deadline):
                    _remaining_timeout(float("inf"))
                    send_impl(envelope)
            except Exception as exc:
                with self._lock:
                    if not pending.finished:
                        pending.send_error = exc
                        if isinstance(exc, _ConnectionFenceExpired):
                            pending.started = False
                        pending.done.set()
                raise
            finally:
                if previous is None:
                    _connection_fence_end()
                else:
                    _connection_fence_begin(previous, strict=previous_strict)
            with self._lock:
                if not pending.finished:
                    pending.submitted = True
            return True

        return _ManagedSend(transmit, pending.done)

    def _submission_state(
        self, pending: _PendingDelivery
    ) -> tuple[bool, bool, DeliveryStatus | None, Exception | None]:
        with self._lock:
            self._expire_locked(pending)
            return (
                pending.started,
                pending.submitted,
                pending.status,
                pending.send_error,
            )

    def _register(self, pending: _PendingDelivery, packet: mesh_pb2.MeshPacket) -> bool:
        with self._lock:
            if (
                pending.finished
                or pending.generation <= self._retired_generation
                or packet.id in self._pending
            ):
                return False
            pending.packet = packet
            self._pending[packet.id] = pending
            return True

    def _record_queue_result(self, status: mesh_pb2.QueueStatus) -> None:
        with self._lock:
            pending = self._pending.get(status.mesh_packet_id)
            if pending is None:
                return
            self._expire_locked(pending)
            if (
                pending.status is not None
                or pending.send_error is not None
                or not pending.started
            ):
                return
            pending.submitted = True
            pending.queue_result = status.res
            if status.res:
                pending.status = DeliveryStatus.QUEUE_REJECTED
                pending.done.set()

    def _record_routing(self, request_id: int, packet: dict[str, object]) -> None:
        decoded = packet.get("decoded")
        routing = decoded.get("routing") if isinstance(decoded, dict) else None
        sender = packet.get("from")
        if (
            not isinstance(decoded, dict)
            or not isinstance(routing, dict)
            or DECODE_ERROR_KEY in routing
            or not isinstance(sender, int)
            or isinstance(sender, bool)
        ):
            return
        raw = packet.get("raw")
        if (
            isinstance(raw, mesh_pb2.MeshPacket)
            and raw.ack_proof_status == mesh_pb2.MeshPacket.ACK_PROOF_INVALID
        ):
            return
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None:
                return
            self._expire_locked(pending)
            if (
                pending.status is not None
                or pending.send_error is not None
                or pending.packet is None
                or not pending.started
            ):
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
                if isinstance(raw, mesh_pb2.MeshPacket):
                    pending.recipient_ack_proof_status = raw.ack_proof_status
            else:
                pending.relay_ack_received = True
                if destination == BROADCAST_NUM:
                    pending.status = DeliveryStatus.RELAY_ACK
            pending.submitted = True
            if pending.status is not None:
                pending.done.set()

    def _disconnect(self, generation: int) -> None:
        with self._lock:
            self._retired_generation = max(self._retired_generation, generation)
            for pending in self._pending.values():
                if pending.generation <= self._retired_generation:
                    self._expire_locked(pending)
                    if pending.status is None:
                        pending.status = DeliveryStatus.CONNECTION_LOST
                        pending.done.set()

    def _finish(self, pending: _PendingDelivery) -> DeliveryOutcome | None:
        with self._lock:
            pending.finished = True
            self._expire_locked(pending)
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
