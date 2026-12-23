"""Request-wait runtime across close -> reopen (Probes C and D).

Promotes the deterministic session probes recorded in ``mtjk-lifecycle.md``
(SS 3/6.3 and the Probe D addendum, the authoritative source for scoped
outcomes) into repo-native pytest. Every state transition is driven through
production-shaped calls only: runtime registration/claim/retire entries and
the ``MeshInterface`` wait wrappers the send pipeline itself uses. No raw
dict writes and no internal direct setter/getter route: the historical Probe
C "C3" observation (a stale scoped error raised into a post-reopen caller)
was an artifact of exactly that internal route through the unscoped fallback
slot, and it is deliberately not enshrined here.

Pinned contract:

- ``close()`` purges response handlers but keeps active scoped waits
  reserved; a waiter parked before close completes from feedback marked
  after the reopen (C1);
- a handler purged by close can never fire from a post-reopen packet (C2);
- an active-wait id survives close and refuses allocator claims and guarded
  re-registration (D1); deliberate same-ID re-registration clears the stale
  keys and lifetime-2 feedback is the only observable outcome (D2);
- a retired id stays quarantined for the 60 s TTL across close and refuses
  re-claim (D4);
- the packet-id allocator counter is not reset by close;
- a routing error for a free id lands in the legacy unscoped slot, which is
  why a scoped key for a free id is unconstructible via production entries;
- the residual legacy-unscoped window is real but one-shot and closed by the
  next scoped activation (Phase 3/3b).
"""

import threading
from collections.abc import Iterator
from typing import Any

import pytest

from ..mesh_interface import PACKET_ID_COUNTER_MASK, MeshInterface
from ..mesh_interface_runtime.request_wait import (
    NO_RESPONSE_FIRMWARE_ERROR,
    UNSCOPED_WAIT_REQUEST_ID,
    WAIT_ATTR_NAK,
    WAIT_ATTR_TRACEROUTE,
)
from ..stream_interface import StreamInterface, _open_stream_interfaces

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("reset_mt_config")]

_WAIT_SECONDS = 10.0


class _IdleStream:
    """Minimal stream that accepts writes and keeps the reader idle."""

    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.closed = False

    @property
    def is_open(self) -> bool:
        """Report whether the stream is still open."""
        return not self.closed

    def write(self, data: bytes) -> int:
        """Record one write; writing to a closed stream is an error."""
        if self.closed:
            raise OSError("write on closed stream")
        self.written.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        """Accept the transport flush contract without buffering state."""

    def read(self, length: int) -> bytes:
        """Report an idle device so the reader loop parks in its backoff."""
        _ = length
        return b""

    def close(self) -> None:
        """Mark the stream closed."""
        self.closed = True


def _connect(iface: StreamInterface) -> None:
    """Attach a fresh idle stream and run the real connect path."""
    iface.stream = _IdleStream()
    iface.connect()


@pytest.fixture(name="stream_iface")
def _stream_iface_fixture() -> Iterator[StreamInterface]:
    """Create a stream interface and always close it after the test."""
    iface = StreamInterface(noProto=True, connectNow=False)
    try:
        yield iface
    finally:
        iface.close()


def test_scoped_wait_survives_close_and_stays_reserved(
    stream_iface: StreamInterface,
) -> None:
    """An active scoped wait survives close() and keeps its id reserved (C1/D1)."""
    iface = stream_iface
    _connect(iface)
    rt = iface._request_wait_runtime
    callbacks: list[dict[str, Any]] = []
    assert rt.add_response_handler(
        101,
        callbacks.append,
        ack_permitted=True,
        wait_attribute=WAIT_ATTR_TRACEROUTE,
    )

    iface.close()
    # Handlers are purged; the active wait itself is untouched.
    assert not rt._get_response_handlers()
    assert rt.has_active_wait_request(WAIT_ATTR_TRACEROUTE, 101)

    _connect(iface)
    try:
        # D1: the allocator claim and guarded re-registration are both
        # refused while the pre-close scoped wait is still active.
        assert rt._try_activate_wait_request(WAIT_ATTR_TRACEROUTE, 101) is False
        assert (
            rt.add_response_handler(
                101,
                lambda _packet: None,
                ack_permitted=False,
                wait_attribute=WAIT_ATTR_TRACEROUTE,
                reject_if_registered=True,
            )
            is False
        )
    finally:
        rt.retire_wait_request(WAIT_ATTR_TRACEROUTE, request_id=101)
    iface.close()


def test_waiter_parked_before_close_completes_after_reopen(
    monkeypatch: pytest.MonkeyPatch,
    stream_iface: StreamInterface,
) -> None:
    """Pre-close waiters complete from post-reopen feedback; purged callbacks stay dead (C1/C2)."""
    iface = stream_iface
    _connect(iface)
    rt = iface._request_wait_runtime
    callbacks: list[dict[str, Any]] = []
    assert rt.add_response_handler(
        101,
        callbacks.append,
        ack_permitted=True,
        wait_attribute=WAIT_ATTR_TRACEROUTE,
    )
    waiter_result: list[bool] = []
    waiter = threading.Thread(
        target=lambda: waiter_result.append(
            rt.wait_for_request_ack(
                WAIT_ATTR_TRACEROUTE, 101, timeout_seconds=_WAIT_SECONDS
            )
        ),
        daemon=True,
    )
    polled = threading.Event()
    real_get_wait_acks = rt._get_wait_acks

    def recording_get_wait_acks() -> set[tuple[str, int]]:
        """Signal that the waiter entered its polling loop."""
        polled.set()
        return real_get_wait_acks()

    monkeypatch.setattr(rt, "_get_wait_acks", recording_get_wait_acks)
    waiter.start()
    try:
        assert polled.wait(timeout=_WAIT_SECONDS), "waiter did not poll before close"

        iface.close()
        assert rt.has_active_wait_request(WAIT_ATTR_TRACEROUTE, 101)

        _connect(iface)
        rt.mark_wait_acknowledged(WAIT_ATTR_TRACEROUTE, request_id=101)
        waiter.join(timeout=2 * _WAIT_SECONDS)
        assert waiter_result == [True]
        # The handler purged by close() was never revived by the late ack.
        assert callbacks == []

        # C4: after retire, late duplicate feedback is ignored outright.
        rt.retire_wait_request(WAIT_ATTR_TRACEROUTE, request_id=101)
        rt.mark_wait_acknowledged(WAIT_ATTR_TRACEROUTE, request_id=101)
        assert (WAIT_ATTR_TRACEROUTE, 101) not in rt._get_wait_acks()
        assert not rt.has_active_wait_request(WAIT_ATTR_TRACEROUTE, 101)

        # C2: a callback registered in this lifetime and purged by close can
        # never fire from a packet delivered after that close.
        late_callbacks: list[dict[str, Any]] = []
        assert rt.add_response_handler(202, late_callbacks.append, ack_permitted=False)
        iface.close()
        rt.correlate_inbound_response(
            packet_dict={"id": 202, "decoded": {}},
            skip_response_callback_for_decode_failure=False,
            extract_request_id=lambda packet: packet["id"],
        )
        assert late_callbacks == []
    finally:
        if waiter.is_alive():
            waiter.join(timeout=2 * _WAIT_SECONDS)


def test_same_id_reregistration_clears_stale_error_and_new_feedback_wins(
    stream_iface: StreamInterface,
) -> None:
    """Same-ID re-registration clears stale keys; lifetime-2 feedback is authoritative (D2)."""
    iface = stream_iface
    _connect(iface)
    rt = iface._request_wait_runtime
    assert rt.add_response_handler(
        501,
        lambda _packet: None,
        ack_permitted=False,
        wait_attribute=WAIT_ATTR_TRACEROUTE,
    )
    # Production routing-error writer for the active scoped id (flows.py).
    iface._record_routing_wait_error(
        acknowledgment_attr=WAIT_ATTR_TRACEROUTE,
        routing_error_reason="NO_RESPONSE",
        request_id=501,
    )

    iface.close()
    _connect(iface)

    # Deliberate permissive re-registration succeeds and activation clears
    # the stale lifetime-1 error/ack keys.
    assert (
        rt.add_response_handler(
            501,
            lambda _packet: None,
            ack_permitted=False,
            wait_attribute=WAIT_ATTR_TRACEROUTE,
        )
        is True
    )
    # Must not raise: the stale lifetime-1 key was cleared by activation.
    iface._raise_wait_error_if_present(WAIT_ATTR_TRACEROUTE, request_id=501)

    # New lifetime-2 feedback is consumed and raises only its own message.
    iface._record_routing_wait_error(
        acknowledgment_attr=WAIT_ATTR_TRACEROUTE,
        routing_error_reason="GW_CONFIG",
        request_id=501,
    )
    with pytest.raises(
        MeshInterface.MeshInterfaceError, match="Routing error on response: GW_CONFIG"
    ):
        iface._raise_wait_error_if_present(WAIT_ATTR_TRACEROUTE, request_id=501)
    rt.retire_wait_request(WAIT_ATTR_TRACEROUTE, request_id=501)
    iface.close()


def test_retired_id_quarantine_refuses_claim_after_reopen(
    stream_iface: StreamInterface,
) -> None:
    """The 60 s retired-id quarantine survives close() and refuses re-claim (D4)."""
    iface = stream_iface
    _connect(iface)
    rt = iface._request_wait_runtime
    assert rt.add_response_handler(
        501,
        lambda _packet: None,
        ack_permitted=False,
        wait_attribute=WAIT_ATTR_TRACEROUTE,
    )
    rt.retire_wait_request(WAIT_ATTR_TRACEROUTE, request_id=501)

    iface.close()
    _connect(iface)

    assert rt._try_activate_wait_request(WAIT_ATTR_TRACEROUTE, 501) is False
    assert 501 in rt._reserved_response_ids()
    iface.close()


def test_packet_id_allocator_counter_continues_across_close(
    stream_iface: StreamInterface,
) -> None:
    """The monotonic packet-id counter is seeded once and not reset by close."""
    iface = stream_iface
    _connect(iface)
    first_id = iface._generate_packet_id()

    iface.close()
    _connect(iface)

    second_id = iface._generate_packet_id()
    assert (second_id & PACKET_ID_COUNTER_MASK) == (
        (first_id & PACKET_ID_COUNTER_MASK) + 1
    ) & PACKET_ID_COUNTER_MASK
    iface.close()


def test_free_id_routing_error_lands_in_unscoped_slot(
    stream_iface: StreamInterface,
) -> None:
    """A production writer on a free id files the unscoped slot, never a scoped key."""
    iface = stream_iface
    _connect(iface)

    iface._record_routing_wait_error(
        acknowledgment_attr=WAIT_ATTR_TRACEROUTE,
        routing_error_reason="NO_RESPONSE",
        request_id=707,
    )
    wait_errors = iface._request_wait_runtime._get_wait_errors()
    # No production entry can create a scoped key for a free id; the resolver
    # routes the outcome to the legacy unscoped slot instead.
    assert wait_errors.get((WAIT_ATTR_TRACEROUTE, 707)) is None
    assert wait_errors.get((WAIT_ATTR_TRACEROUTE, UNSCOPED_WAIT_REQUEST_ID)) == (
        NO_RESPONSE_FIRMWARE_ERROR
    )
    iface._clear_wait_error(WAIT_ATTR_TRACEROUTE, request_id=None)
    iface.close()


def test_legacy_unscoped_window_survives_close_and_activation_closes_it(
    stream_iface: StreamInterface,
) -> None:
    """The legacy unscoped key survives close, is consumed once, and closes on activation (Phase 3/3b)."""
    iface = stream_iface
    _connect(iface)

    # Writer: exactly what admin_wait._set_admin_wait_error does for a
    # requestId-less failure, via the resolver-routed production wrapper.
    iface._record_routing_wait_error(
        acknowledgment_attr=WAIT_ATTR_NAK,
        routing_error_reason="NO_RESPONSE",
        request_id=None,
    )
    iface.close()
    _connect(iface)
    # A legacy unscoped waiter in lifetime 2 consumes the lifetime-1 key.
    with pytest.raises(
        MeshInterface.MeshInterfaceError, match=NO_RESPONSE_FIRMWARE_ERROR
    ):
        iface._raise_wait_error_if_present(WAIT_ATTR_NAK)

    # Phase 3b: the next scoped activation in the attr closes the window.
    iface._record_routing_wait_error(
        acknowledgment_attr=WAIT_ATTR_NAK,
        routing_error_reason="NO_RESPONSE",
        request_id=None,
    )
    rt = iface._request_wait_runtime
    assert rt.add_response_handler(
        808,
        lambda _packet: None,
        ack_permitted=False,
        wait_attribute=WAIT_ATTR_NAK,
    )
    # Must not raise: activation cleared the surviving unscoped key.
    iface._raise_wait_error_if_present(WAIT_ATTR_NAK)
    rt.retire_wait_request(WAIT_ATTR_NAK, request_id=808)
    iface.close()
    assert list(_open_stream_interfaces) == []
