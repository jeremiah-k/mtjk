"""Queue and delivery observations through synchronous packet sends."""

import threading
from collections.abc import Callable, Iterator
from unittest.mock import MagicMock, patch

import pytest

from meshtastic.delivery import DeliveryOutcome, DeliveryStatus
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import mesh_pb2, portnums_pb2
from meshtastic.stream_interface import HEADER_LEN
from meshtastic.tcp_interface import TCPInterface
from meshtastic.tests.test_tcp_interface_reconnect_ownership import (
    _frame_script,
    _reader_patches,
    _scripted_socket,
)

pytestmark = pytest.mark.unit
_LOCAL = 42
_REMOTE = 43
# Failure-detection budgets only: the outcomes under test resolve through
# events, never through timed waits.
_OUTCOME_TIMEOUT_SECONDS = 30.0
_GATE_TIMEOUT_SECONDS = 10.0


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


def _make_delivery_test_interface() -> TCPInterface:
    """Build a protocol-capable TCPInterface without touching the network."""
    with patch("socket.socket"):
        iface = TCPInterface(hostname="localhost", noProto=False, connectNow=False)
    iface.localNode.nodeNum = _LOCAL
    iface.myInfo = mesh_pb2.MyNodeInfo(my_node_num=_LOCAL)
    iface.nodes, iface.nodesByNum = {}, {}
    iface.isConnected.set()
    return iface


def _reply_frame(packet_id: int) -> bytes:
    """Build one framed recipient-acknowledgment FromRadio message."""
    reply = mesh_pb2.MeshPacket(to=_LOCAL)
    setattr(reply, "from", _REMOTE)
    reply.ack_proof_status = mesh_pb2.MeshPacket.ACK_PROOF_VALID
    reply.decoded.request_id = packet_id
    reply.decoded.portnum = portnums_pb2.ROUTING_APP
    reply.decoded.payload = mesh_pb2.Routing().SerializeToString()
    return mesh_pb2.FromRadio(packet=reply).SerializeToString()


def _send_outcome_in_thread(
    iface: TCPInterface,
    outcomes: list[DeliveryOutcome | BaseException],
) -> threading.Thread:
    """Run sendTextWithOutcome on a worker thread and record its result."""

    def _run() -> None:
        try:
            outcomes.append(
                iface.sendTextWithOutcome(
                    "hello", _REMOTE, timeout=_OUTCOME_TIMEOUT_SECONDS
                )
            )
        except Exception as exc:  # recorded for assertions on the main thread
            outcomes.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    return worker


def _join_worker(worker: threading.Thread) -> None:
    """Join a worker thread with a generous failure-detection budget."""
    worker.join(_GATE_TIMEOUT_SECONDS)
    assert not worker.is_alive()


def _sole_outcome(
    outcomes: list[DeliveryOutcome | BaseException],
) -> DeliveryOutcome:
    """Return the recorded outcome, failing when the send raised instead."""
    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert isinstance(outcome, DeliveryOutcome)
    return outcome


def _writable_select(
    sock: MagicMock,
) -> Callable[
    [object, object, object, float], tuple[list[object], list[object], list[object]]
]:
    """Return a select stub that reports ``sock`` as writable immediately."""

    def _select(
        _readers: object, _writers: object, _exceptors: object, _timeout: float
    ) -> tuple[list[object], list[object], list[object]]:
        return ([], [sock], [])

    return _select


def test_socket_loss_ends_submitted_delivery_with_connection_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A submitted delivery ends CONNECTION_LOST when its socket is lost.

    The managed send submits through the TCP write seam and the reader observes
    end-of-file on the same fake socket. The pending delivery must finish with
    CONNECTION_LOST while the reader reconnects, instead of waiting for its
    deadline.
    """
    iface = _make_delivery_test_interface()
    outcomes: list[DeliveryOutcome | BaseException] = []
    transmitted = threading.Event()

    def record_send(payload: bytes) -> int:
        transmitted.set()
        return len(payload)

    try:
        dead_socket = _scripted_socket([])
        dead_socket.send.side_effect = record_send
        iface.socket = dead_socket
        monkeypatch.setattr(
            "meshtastic.tcp_interface.select.select", _writable_select(dead_socket)
        )
        replacement_socket = _scripted_socket(
            [], on_eof=lambda: setattr(iface, "_wantExit", True)
        )
        worker = _send_outcome_in_thread(iface, outcomes)
        try:
            assert transmitted.wait(_GATE_TIMEOUT_SECONDS)
            with _reader_patches(iface, replacement_socket):
                iface._reader()
        finally:
            iface._wantExit = True
            _join_worker(worker)
        assert _sole_outcome(outcomes).status is DeliveryStatus.CONNECTION_LOST
        assert not iface.queue
        assert not iface._delivery_runtime._pending
    finally:
        iface.close()


def test_write_failure_ends_submitted_delivery_with_connection_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A submitted delivery ends CONNECTION_LOST when its write fails.

    The fake socket raises on the transport write, which detaches the current
    socket through the write-failure path. The in-flight delivery must record
    CONNECTION_LOST instead of surfacing the raw transport error.
    """
    iface = _make_delivery_test_interface()
    try:
        dead_socket = _scripted_socket([])
        dead_socket.send.side_effect = OSError("connection reset by peer")
        iface.socket = dead_socket
        monkeypatch.setattr(
            "meshtastic.tcp_interface.select.select", _writable_select(dead_socket)
        )
        result = iface.sendTextWithOutcome(
            "hello", _REMOTE, timeout=_OUTCOME_TIMEOUT_SECONDS
        )
        assert result.status is DeliveryStatus.CONNECTION_LOST
        assert not iface.queue
    finally:
        iface.close()


def test_queued_delivery_does_not_transmit_on_the_replacement_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queued delivery is retired on socket loss instead of retrying later.

    The managed send is registered but not yet transmitted when the read seam
    reports a dead socket. Neither the current lifetime nor a bumped successor
    lifetime may transmit it.
    """
    iface = _make_delivery_test_interface()
    try:
        packet = mesh_pb2.MeshPacket(id=901, to=_REMOTE)
        pending = iface._delivery_runtime._begin(_LOCAL, generation=0)
        assert iface._delivery_runtime._register(pending, packet)
        sent: list[mesh_pb2.ToRadio] = []

        def send_impl(message: mesh_pb2.ToRadio) -> None:
            sent.append(message)

        transmit = iface._delivery_runtime._managed_send(
            mesh_pb2.ToRadio(packet=packet),
            send_impl,
            lambda: iface._connection_generation,
        )
        assert transmit is not None
        iface.socket = _scripted_socket([])
        with patch.object(iface, "_attempt_reconnect"):
            assert iface._read_bytes(1) == b""
        assert pending.status is DeliveryStatus.CONNECTION_LOST
        assert pending.done.is_set()
        assert transmit() is False
        assert not sent
        iface._bump_connection_generation()
        assert transmit() is False
        assert not sent
    finally:
        iface.close()


def test_ack_before_socket_loss_stays_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal acknowledgment recorded before the loss is not rewritten.

    The managed send submits through the TCP write seam, the recipient
    acknowledgment arrives, and only then does the read seam report a dead
    socket. The outcome must stay RECIPIENT_ACK.
    """
    iface = _make_delivery_test_interface()
    outcomes: list[DeliveryOutcome | BaseException] = []
    transmitted = threading.Event()
    sent_payloads: list[bytes] = []

    def record_send(payload: bytes) -> int:
        sent_payloads.append(payload)
        transmitted.set()
        return len(payload)

    try:
        dead_socket = _scripted_socket([])
        dead_socket.send.side_effect = record_send
        iface.socket = dead_socket
        monkeypatch.setattr(
            "meshtastic.tcp_interface.select.select", _writable_select(dead_socket)
        )
        worker = _send_outcome_in_thread(iface, outcomes)
        try:
            assert transmitted.wait(_GATE_TIMEOUT_SECONDS)
            wire = mesh_pb2.ToRadio.FromString(sent_payloads[0][HEADER_LEN:])
            iface._handle_from_radio(_reply_frame(wire.packet.id))
        finally:
            _join_worker(worker)
        outcome = _sole_outcome(outcomes)
        assert outcome.status is DeliveryStatus.RECIPIENT_ACK
        assert outcome.recipient_ack_proof_status == (
            mesh_pb2.MeshPacket.ACK_PROOF_VALID
        )
        with patch.object(iface, "_attempt_reconnect"):
            assert iface._read_bytes(1) == b""
        assert outcome.status is DeliveryStatus.RECIPIENT_ACK
        assert not iface._delivery_runtime._pending
    finally:
        iface.close()


def test_late_reply_on_replacement_cannot_revive_retired_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply arriving after the replacement cannot complete a retired delivery.

    The pending delivery is started, the current socket reports end-of-file and
    the delivery is retired, and the replacement socket then delivers a valid
    recipient acknowledgment for the retired request. The delivery must stay
    CONNECTION_LOST.
    """
    iface = _make_delivery_test_interface()
    try:
        packet = mesh_pb2.MeshPacket(id=902, to=_REMOTE)
        pending = iface._delivery_runtime._begin(_LOCAL, generation=0)
        assert iface._delivery_runtime._register(pending, packet)
        transmit = iface._delivery_runtime._managed_send(
            mesh_pb2.ToRadio(packet=packet),
            lambda _message: None,
            lambda: iface._connection_generation,
        )
        assert transmit is not None and transmit()
        iface.socket = _scripted_socket([])
        replacement_socket = _scripted_socket(
            _frame_script(_reply_frame(902)),
            on_eof=lambda: setattr(iface, "_wantExit", True),
        )
        with _reader_patches(iface, replacement_socket):
            iface._reader()
        assert pending.status is DeliveryStatus.CONNECTION_LOST
        assert pending.done.is_set()
    finally:
        iface.close()


def test_failed_dial_still_retires_pending_deliveries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending delivery is retired even when the replacement dial fails.

    The read seam reports a dead socket and the reconnect dial raises before a
    replacement exists. The retirement must already have completed.
    """
    iface = _make_delivery_test_interface()
    try:
        packet = mesh_pb2.MeshPacket(id=903, to=_REMOTE)
        pending = iface._delivery_runtime._begin(_LOCAL, generation=0)
        assert iface._delivery_runtime._register(pending, packet)
        transmit = iface._delivery_runtime._managed_send(
            mesh_pb2.ToRadio(packet=packet),
            lambda _message: None,
            lambda: iface._connection_generation,
        )
        assert transmit is not None and transmit()
        iface.socket = _scripted_socket([])
        with patch(
            "socket.create_connection", side_effect=OSError("dial refused")
        ) as dial:
            assert iface._read_bytes(1) == b""
        dial.assert_called_once()
        assert pending.status is DeliveryStatus.CONNECTION_LOST
        assert pending.done.is_set()
    finally:
        iface.close()


def test_stale_socket_failure_does_not_retire_successor_deliveries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale observation of a replaced socket retires nothing.

    The read of the retired socket completes after a successor lifetime was
    installed and admitted its own delivery. The stale failure must neither
    reconnect nor touch the successor's pending delivery.
    """
    iface = _make_delivery_test_interface()
    read_entered = threading.Event()
    release_read = threading.Event()

    def stalled_recv(_length: int) -> bytes:
        read_entered.set()
        assert release_read.wait(_GATE_TIMEOUT_SECONDS)
        return b""

    try:
        stale_socket = MagicMock()
        stale_socket.recv.side_effect = stalled_recv
        iface.socket = stale_socket
        reconnect = MagicMock()
        monkeypatch.setattr(iface, "_attempt_reconnect", reconnect)
        worker = threading.Thread(target=lambda: iface._read_bytes(1), daemon=True)
        worker.start()
        try:
            assert read_entered.wait(_GATE_TIMEOUT_SECONDS)
            iface._bump_connection_generation()
            successor_socket = MagicMock()
            iface.socket = successor_socket
            packet = mesh_pb2.MeshPacket(id=904, to=_REMOTE)
            pending = iface._delivery_runtime._begin(_LOCAL, generation=1)
            assert iface._delivery_runtime._register(pending, packet)
            transmit = iface._delivery_runtime._managed_send(
                mesh_pb2.ToRadio(packet=packet),
                lambda _message: None,
                lambda: iface._connection_generation,
            )
            assert transmit is not None and transmit()
            release_read.set()
        finally:
            _join_worker(worker)
        assert iface.socket is successor_socket
        reconnect.assert_not_called()
        assert pending.status is None
        assert not pending.done.is_set()
        iface._delivery_runtime._record_routing(
            904, {"from": _REMOTE, "decoded": {"routing": {}}}
        )
        assert pending.status is DeliveryStatus.RECIPIENT_ACK
    finally:
        iface.close()


def test_close_retires_pending_deliveries_once() -> None:
    """close() retires each pending delivery exactly once.

    The teardown path retires through the delivery runtime alone; the socket
    detach during close must not run a second retirement for the same
    generation.
    """
    iface = _make_delivery_test_interface()
    try:
        packet = mesh_pb2.MeshPacket(id=905, to=_REMOTE)
        pending = iface._delivery_runtime._begin(_LOCAL, generation=0)
        assert iface._delivery_runtime._register(pending, packet)
        transmit = iface._delivery_runtime._managed_send(
            mesh_pb2.ToRadio(packet=packet),
            lambda _message: None,
            lambda: iface._connection_generation,
        )
        assert transmit is not None and transmit()
        iface.socket = MagicMock()
        retirements: list[int] = []
        runtime = iface._delivery_runtime
        original_disconnect = runtime._disconnect
        disconnect_attr = "_disconnect"

        def counting_disconnect(generation: int) -> None:
            retirements.append(generation)
            original_disconnect(generation)

        setattr(runtime, disconnect_attr, counting_disconnect)
        iface.close()
        assert retirements == [0]
        assert pending.status is DeliveryStatus.CONNECTION_LOST
    finally:
        iface.close()


def test_dial_in_progress_cannot_retire_replacement_deliveries() -> None:
    """Pause a dial across old-socket EOF and install its result during native close."""
    iface = _make_delivery_test_interface()
    old = _scripted_socket([])
    replacement = MagicMock()
    iface.socket = old
    runtime = iface._delivery_runtime
    first = runtime._begin(_LOCAL, generation=iface._connection_generation)
    assert runtime._register(first, mesh_pb2.MeshPacket(id=906, to=_REMOTE))
    dialing = threading.Event()
    adopt = threading.Event()
    errors: list[Exception] = []

    def dial(_address: object, **_kwargs: object) -> MagicMock:
        dialing.set()
        assert adopt.wait(_GATE_TIMEOUT_SECONDS)
        return replacement if threading.current_thread() is worker else MagicMock()

    def connect() -> None:
        try:
            iface.myConnect()
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=connect, daemon=True)

    def finish_dial() -> None:
        adopt.set()
        _join_worker(worker)
        runtime._register(
            runtime._begin(_LOCAL, generation=iface._connection_generation),
            mesh_pb2.MeshPacket(id=907, to=_REMOTE),
        )

    old.close.side_effect = finish_dial
    try:
        with (
            patch(
                "meshtastic.tcp_interface.socket.create_connection", side_effect=dial
            ),
            patch.object(iface, "_start_config"),
            patch.object(iface, "_sleep_reconnect_delay", return_value=True),
        ):
            worker.start()
            assert dialing.wait(_GATE_TIMEOUT_SECONDS)
            assert iface._read_bytes(1) == b""
        assert not errors
        assert iface.socket is replacement
        assert first.status is DeliveryStatus.CONNECTION_LOST
        assert runtime._pending[907].status is None
        assert runtime._pending[907].generation == iface._connection_generation
        assert runtime._register(
            runtime._begin(_LOCAL, generation=iface._connection_generation),
            mesh_pb2.MeshPacket(id=908, to=_REMOTE),
        )
    finally:
        adopt.set()
        _join_worker(worker)
        iface.close()


def test_redundant_dial_preserves_active_delivery_generation() -> None:
    """A discarded dial must leave the live socket's generation intact."""
    iface = _make_delivery_test_interface()
    try:
        original = MagicMock()
        iface.socket = original
        generation = iface._connection_generation
        with patch("meshtastic.tcp_interface.socket.create_connection") as dial:
            iface.myConnect()
        assert iface.socket is original
        assert iface._connection_generation == generation
        dial.return_value.close.assert_called_once()
    finally:
        iface.close()


def test_socket_loss_releases_caller_waiting_for_queue_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A managed sender wakes while the failed socket's reconnect is stalled."""
    iface = _make_delivery_test_interface()
    iface.socket = _scripted_socket([])
    iface.queueStatus = mesh_pb2.QueueStatus(free=0, maxlen=4)
    outcomes: list[DeliveryOutcome | BaseException] = []
    waiting = threading.Event()
    queue = iface._queue_send_runtime
    pop = queue._pop_for_send_locked

    def observe_pop() -> tuple[int, mesh_pb2.ToRadio | bool] | None:
        result = pop()
        if result is None:
            waiting.set()
        return result

    monkeypatch.setattr(queue, "_pop_for_send_locked", observe_pop)
    monkeypatch.setattr(queue, "_queue_wait_delay_seconds", _OUTCOME_TIMEOUT_SECONDS)
    worker = _send_outcome_in_thread(iface, outcomes)
    try:
        assert waiting.wait(_GATE_TIMEOUT_SECONDS)
        with patch.object(iface, "_attempt_reconnect"):
            assert iface._read_bytes(1) == b""
        _join_worker(worker)
        assert len(outcomes) == 1
        assert isinstance(outcomes[0], MeshInterface.MeshInterfaceError)
        assert "Connection lost before packet submission" in str(outcomes[0])
        assert not iface.queue
        assert not iface._delivery_runtime._pending
        assert not queue._managed_sends
    finally:
        iface.close()
