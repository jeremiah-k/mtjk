"""Deterministic tests for the BLE reconnect worker's success-to-exit handoff.

Contract under test (one reconnection owner per generation):

An accepted current-generation disconnect that lands while the
``auto_reconnect=True`` reconnect worker is between its successful dial and
its exit must be handed to exactly one successor reconnect generation — never
left ``open + disconnected + workerless``. This is the repo-native red for the
W1 finding (``mtjk-recovery-liveness.md`` §8.1): the scheduling refusal in
``ReconnectScheduler._schedule_reconnect`` (worker alive) combined with the
worker's self-clearing exit used to swallow the loss.

The scenario window is production-legal: disconnects proceed during BLE I/O
(``connection.py`` sanctioned window around notification registration), and
the publication commit's post-commit ownership probe is exactly where a slow
transport parks the worker. The tests translate the disclosed harness barrier
pattern (§4.3/§4.6) to repo seams: the gated ownership status provider parks
the worker's real post-commit probe on a semaphore, and the loss is delivered
through the real disconnect coordinator only once the worker is provably held
at that probe. No sleeps, no timing guesses: every wait terminates on an
explicit event/semaphore barrier or a bounded ``Thread.join``.

Real product code driven per test: ``ReconnectScheduler`` (real threads via
``ThreadCoordinator``), ``ReconnectWorker._attempt_reconnect_loop``,
``BLEDisconnectLifecycleCoordinator.handle_disconnect`` (accept decision,
side effects, ``schedule_auto_reconnect``), ``schedule_auto_reconnect``, and
the real verified-connection publication commit
(``BLEConnectionOwnershipLifecycleCoordinator._verify_and_publish_connected``,
including its compensating-disconnect path). Test-local doubles exist only for
the BLE transport, the interface surface those collaborators bind to, and the
gated status probe — the production-legal boundary seam.
"""

import queue
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Generator, cast

import pytest

from meshtastic.interfaces.ble.coordination import ThreadCoordinator, ThreadLike
from meshtastic.interfaces.ble.errors import MeshtasticBLEError
from meshtastic.interfaces.ble.gating import _addr_key, _clear_all_registries
from meshtastic.interfaces.ble.lifecycle_disconnect_runtime import (
    BLEDisconnectLifecycleCoordinator,
)
from meshtastic.interfaces.ble.lifecycle_ownership_runtime import (
    BLEConnectionOwnershipLifecycleCoordinator,
)
from meshtastic.interfaces.ble.policies import ReconnectPolicy
from meshtastic.interfaces.ble.reconnection import ReconnectScheduler, ReconnectWorker
from meshtastic.interfaces.ble.session_state import BLESessionState
from meshtastic.interfaces.ble.state import BLEStateManager, ConnectionState

if TYPE_CHECKING:
    from bleak import BleakClient as BleakRootClient

    from meshtastic.interfaces.ble.client import BLEClient
    from meshtastic.interfaces.ble.interface import BLEInterface

_ADDRESS = "AA:BB:CC:DD:EE:FF"

# Generous upper bounds only: every join/wait returns as soon as the awaited
# barrier actually fires, so these never shape the timing of a passing run.
_JOIN_TIMEOUT_SEC = 10.0
_BARRIER_TIMEOUT_SEC = 10.0


@pytest.fixture(autouse=True)
def clear_gating_registry() -> Generator[None, None, None]:
    """Keep the process-wide gating registries isolated per test."""
    _clear_all_registries()
    yield
    _clear_all_registries()


class _HandoffClient:
    """Minimal BLE client double bound to a specific session."""

    def __init__(self, address: str) -> None:
        self.address = address
        self.bleak_client = SimpleNamespace(address=address)


class _RecordingThreadCoordinator(ThreadCoordinator):
    """Production thread coordinator that records each worker generation."""

    def __init__(self) -> None:
        super().__init__()
        self.created: list[ThreadLike] = []
        self.exit_callbacks: list[Callable[[], None]] = []

    def _create_thread(
        self,
        target: Callable[..., Any],
        name: str,
        *,
        daemon: bool = True,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
    ) -> ThreadLike:
        thread = super()._create_thread(
            target, name, daemon=daemon, args=args, kwargs=kwargs
        )
        self.created.append(thread)
        if kwargs is not None and callable(kwargs.get("on_exit")):
            self.exit_callbacks.append(cast("Callable[[], None]", kwargs["on_exit"]))
        return thread


class _StartFailureCoordinator(_RecordingThreadCoordinator):
    """Thread coordinator whose Nth ``_start_thread`` call raises."""

    def __init__(self, fail_on_call: int) -> None:
        super().__init__()
        self._fail_on_call = fail_on_call
        self.start_calls = 0

    def _start_thread(self, thread: ThreadLike) -> None:
        self.start_calls += 1
        if self.start_calls == self._fail_on_call:
            raise OSError("simulated thread start failure")
        super()._start_thread(thread)


class _CreateFailureCoordinator(_RecordingThreadCoordinator):
    """Thread coordinator whose Nth ``_create_thread`` call raises."""

    def __init__(self, fail_on_call: int) -> None:
        super().__init__()
        self._fail_on_call = fail_on_call
        self.create_calls = 0

    def _create_thread(
        self,
        target: Callable[..., Any],
        name: str,
        *,
        daemon: bool = True,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
    ) -> ThreadLike:
        self.create_calls += 1
        if self.create_calls == self._fail_on_call:
            raise OSError("simulated thread creation failure")
        return super()._create_thread(
            target, name, daemon=daemon, args=args, kwargs=kwargs
        )


class _NoStartCoordinator(_RecordingThreadCoordinator):
    """Thread coordinator whose Nth ``_start_thread`` call silently does nothing."""

    def __init__(self, no_start_on: int) -> None:
        super().__init__()
        self._no_start_on = no_start_on
        self.start_calls = 0

    def _start_thread(self, thread: ThreadLike) -> None:
        self.start_calls += 1
        if self.start_calls == self._no_start_on:
            return
        super()._start_thread(thread)


class _HandoffInterface:
    """Interface double hosting the real reconnect and disconnect collaborators.

    Mirrors the production wiring contract: one shared re-entrant state lock
    (``BLEStateManager.lock``) across state manager, session state, and
    reconnect scheduler; ``BLESessionState`` bound to that lock.
    """

    BLEError = MeshtasticBLEError

    def __init__(
        self, *, thread_coordinator: _RecordingThreadCoordinator | None = None
    ) -> None:
        self._state_manager = BLEStateManager()
        self.lock = self._state_manager.lock
        self.session = BLESessionState(lock=self.lock)
        self._disconnect_lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self.address = _ADDRESS
        self.auto_reconnect = True
        self.client: _HandoffClient | None = None
        self._closed = False

        # Real collaborators under test.
        self.thread_coordinator = thread_coordinator or _RecordingThreadCoordinator()
        self._reconnect_scheduler = ReconnectScheduler(
            self._state_manager,
            self.lock,
            self.thread_coordinator,
            cast("BLEInterface", self),
        )
        self._disconnect_coordinator = BLEDisconnectLifecycleCoordinator(
            cast("BLEInterface", self),
            session_state=self.session,
        )
        self._ownership_coordinator = BLEConnectionOwnershipLifecycleCoordinator(
            cast("BLEInterface", self),
            session_state=self.session,
        )

        # Scenario state.
        self.connect_attempts: list[str | None] = []
        self.disconnect_events = 0
        self.marked_disconnected: list[str] = []
        self.fail_attempt_numbers: set[int] = set()
        self.disconnect_attempt_numbers: set[int] = set()
        self._window_armed = False
        self._current_publish_marker: threading.Event | None = None
        self.park_events: queue.Queue[threading.Event] = queue.Queue()
        self.probe_gate = threading.Semaphore(0)

    # -- interface surface consumed by the reconnect worker/scheduler ------

    @property
    def _is_connection_connected(self) -> bool:
        return self._state_manager._is_connected

    @property
    def _is_connection_closing(self) -> bool:
        return self._state_manager._is_closing or self._closed

    @property
    def _can_initiate_connection(self) -> bool:
        return (
            self._state_manager._current_state
            in (
                ConnectionState.DISCONNECTED,
                ConnectionState.RECONNECTING,
                ConnectionState.ERROR,
            )
            and not self._closed
        )

    # -- interface surface consumed by the disconnect coordinator ----------

    @staticmethod
    def _extract_client_address(client: Any) -> str | None:
        if client is None:
            return None
        bleak_address = getattr(getattr(client, "bleak_client", None), "address", None)
        return cast("str | None", bleak_address or getattr(client, "address", None))

    @staticmethod
    def _sorted_address_keys(*keys: str | None) -> list[str]:
        return sorted({key for key in keys if key})

    def _mark_address_keys_disconnected(self, *keys: str | None) -> None:
        self.marked_disconnected.extend(key for key in keys if key)

    def _has_lost_gate_ownership(
        self, device_key: str | None, alias_key: str | None
    ) -> bool:
        _ = device_key, alias_key
        return False

    def _raise_for_invalidated_connect_result(
        self,
        connected_client: Any,
        connected_device_key: str | None,
        connection_alias_key: str | None,
        *,
        is_closing: bool,
        lost_gate_ownership: bool,
        restore_address: str | None,
        restore_last_connection_request: str | None,
    ) -> None:
        _ = (
            connected_client,
            connected_device_key,
            connection_alias_key,
            is_closing,
            lost_gate_ownership,
            restore_address,
            restore_last_connection_request,
        )
        raise MeshtasticBLEError("connect result invalidated before publication")

    def _connected(self, *, expected_session_epoch: int | None = None) -> None:
        """Publish a connected session (epoch-guarded, mirroring production)."""
        with self.lock:
            if (
                expected_session_epoch is not None
                and self.session.connection_session_epoch != expected_session_epoch
            ):
                return
            self._state_manager._transition_to(ConnectionState.CONNECTED)
            self.session.disconnect_notified = False
        marker = self._current_publish_marker
        if marker is not None:
            marker.set()

    def _disconnected(self) -> None:
        self.disconnect_events += 1

    # -- gated publication window ------------------------------------------

    def arm_window_on_next_connect(self) -> None:
        """Park the next connect attempt at its post-commit ownership probe."""
        self._window_armed = True

    def fail_attempt(self, attempt_number: int) -> None:
        """Make the given 1-based connect attempt raise a BLE error."""
        self.fail_attempt_numbers.add(attempt_number)

    def disconnect_attempt(self, attempt_number: int) -> None:
        """Drop the provisional client during the given 1-based connect attempt."""
        self.disconnect_attempt_numbers.add(attempt_number)

    def connect(self, address: str | None) -> _HandoffClient:
        """Dial and run the real verified-connection publication commit.

        The commit (``_verify_and_publish_connected``) is the production code
        path; the window attempt parks at its post-commit ownership status
        probe while ``probe_gate`` is empty, mirroring a transport whose
        status query blocks during BLE I/O.
        """
        self.connect_attempts.append(address)
        if len(self.connect_attempts) in self.fail_attempt_numbers:
            raise MeshtasticBLEError("simulated dial failure")
        client = _HandoffClient(address or self.address)
        window = self._window_armed
        self._window_armed = False
        with self.lock:
            self._current_publish_marker = threading.Event()
            assert self._state_manager._transition_to(ConnectionState.CONNECTING)
            self.client = client
            self.session.disconnect_notified = False
            self.session.connection_session_epoch += 1
        if len(self.connect_attempts) in self.disconnect_attempt_numbers:
            self.deliver_bleak_disconnect(client)
        self._publish_connected_session(client, gated=window)
        return client

    def establish_session(self) -> _HandoffClient:
        """Publish an initial connected session without a connect attempt."""
        client = _HandoffClient(self.address)
        with self.lock:
            self._current_publish_marker = threading.Event()
            assert self._state_manager._transition_to(ConnectionState.CONNECTING)
            self.client = client
            self.session.connection_session_epoch += 1
        self._publish_connected_session(client, gated=False)
        return client

    def replace_session(self) -> _HandoffClient:
        """Publish a newer-generation session over the current one.

        Stands in for an external newer owner (e.g. a concurrent connect) that
        publishes a successor session with a higher session epoch.
        """
        client = _HandoffClient(self.address)
        with self.lock:
            self._current_publish_marker = None
            self.client = client
            self.session.client_publish_pending = False
            self.session.connected_publish_inflight_client = None
            self.session.disconnect_notified = False
            self.session.connection_session_epoch += 1
            # Legal replacement path after the accepted loss: the newer owner
            # dials through CONNECTING and republishes CONNECTED.
            assert self._state_manager._transition_to(ConnectionState.CONNECTING)
            assert self._state_manager._transition_to(ConnectionState.CONNECTED)
        return client

    def _publish_connected_session(
        self, client: _HandoffClient, *, gated: bool
    ) -> None:
        provider: Callable[[Any], tuple[bool, bool]] = (
            self._gated_status_provider if gated else self._plain_status_provider
        )
        self._ownership_coordinator._verify_and_publish_connected(
            cast("BLEClient", client),
            _addr_key(client.address),
            None,
            restore_address=None,
            restore_last_connection_request=None,
            get_connected_client_status_locked=provider,
        )

    def _true_status(self, client: Any) -> tuple[bool, bool]:
        """Return the true ownership/closing status for ``client``."""
        with self.lock:
            return self.client is client, self._is_connection_closing

    def _plain_status_provider(self, client: Any) -> tuple[bool, bool]:
        return self._true_status(client)

    def _gated_status_provider(self, client: Any) -> tuple[bool, bool]:
        """Park at the post-commit probe until the harness releases the gate.

        The park happens only once this attempt's publication commit has
        completed (its marker event set), which is exactly the worker's last
        post-commit status probe — the disclosed W1 boundary window.
        """
        marker = self._current_publish_marker
        if marker is not None and marker.is_set():
            parked = threading.Event()
            parked.set()
            self.park_events.put(parked)
            assert self.probe_gate.acquire(timeout=_BARRIER_TIMEOUT_SEC)
        return self._true_status(client)

    # -- harness operations -------------------------------------------------

    def await_park(self) -> None:
        """Wait until the next worker arrives at the gated post-commit probe."""
        event = self.park_events.get(timeout=_BARRIER_TIMEOUT_SEC)
        assert event.is_set()

    def deliver_bleak_disconnect(self, client: _HandoffClient) -> bool:
        """Deliver a Bleak disconnect callback through the real coordinator."""
        return self._disconnect_coordinator.handle_disconnect(
            "bleak_callback",
            bleak_client=cast("BleakRootClient", client.bleak_client),
            close_previous_client_async=lambda _client: None,
            clear_events=lambda *_args: None,
        )

    def close(self) -> None:
        """Apply the close contract: closed session, interface closing."""
        with self.lock:
            self._closed = True
            self.session.closed = True

    def generations(self) -> list[ThreadLike]:
        return list(self.thread_coordinator.created)

    def join_all(self) -> None:
        for thread in self.thread_coordinator.created:
            if getattr(thread, "ident", None) is None and not thread.is_alive():
                continue  # never started (start-failure path): nothing to join
            thread.join(timeout=_JOIN_TIMEOUT_SEC)
            assert not thread.is_alive()


class TestAcceptedPostCommitLossHandoff:
    """The W1 red: an accepted post-commit loss must reach one successor."""

    @pytest.mark.unit
    def test_accepted_post_commit_loss_is_handed_to_one_successor_generation(
        self,
    ) -> None:
        """A loss accepted in the success-to-exit window reaches a retry generation.

        Scenario (``mtjk-recovery-liveness.md`` §4.3/§8.1): generation 1 dials
        and publishes successfully; while it is held at its last post-commit
        ownership probe, the fresh session's own link drops. The disconnect is
        accepted (current session, publish complete, not yet notified), but
        scheduling is refused because the worker is still alive. The worker
        then logs success and exits. The contract requires the refused loss to
        reach exactly one successor reconnect generation.
        """
        harness = _HandoffInterface()
        initial = harness.establish_session()
        harness.arm_window_on_next_connect()
        # A real accepted loss schedules the worker through the production
        # disconnect side effects (schedule_auto_reconnect).
        assert harness.deliver_bleak_disconnect(initial) is True
        (generation_one,) = harness.generations()

        # Hold the worker at its post-commit probe, then drop the fresh
        # session's link for real through the disconnect coordinator.
        harness.await_park()
        fresh = harness.client
        assert fresh is not None
        assert harness.deliver_bleak_disconnect(fresh) is True
        with harness.lock:
            assert harness.client is None
            assert harness._state_manager._current_state is ConnectionState.DISCONNECTED
            assert harness.session.disconnect_notified is True
        assert harness.disconnect_events >= 1
        # The refusal left the worker generation untouched.
        assert harness._reconnect_scheduler._reconnect_thread is generation_one
        assert len(harness.generations()) == 1

        harness.probe_gate.release()
        generation_one.join(timeout=_JOIN_TIMEOUT_SEC)
        assert not generation_one.is_alive()

        # Contract: the accepted loss is handed to exactly one successor
        # generation, which recovers the connection. On the unfixed base this
        # is the stuck state: open, disconnected, workerless, forever.
        generations = harness.generations()
        assert len(generations) == 2, (
            "accepted post-commit disconnect was never retried: the interface "
            f"is left open, disconnected, and workerless (generations so far: "
            f"{len(generations)}, state="
            f"{harness._state_manager._current_state}, client={harness.client})"
        )
        harness.join_all()
        assert harness._reconnect_scheduler._reconnect_thread is None
        assert harness._reconnect_scheduler._reloss_pending is False
        assert len(harness.connect_attempts) == 2
        assert harness.client is not None
        assert harness._state_manager._current_state is ConnectionState.CONNECTED


class TestHandoffBoundaries:
    """Stop/close, disabled, exhausted, stale, and replacement boundaries."""

    @pytest.mark.unit
    def test_close_during_window_starts_no_handoff(self) -> None:
        """A loss latched before close terminates without spawning a worker."""
        harness = _HandoffInterface()
        initial = harness.establish_session()
        harness.arm_window_on_next_connect()
        assert harness.deliver_bleak_disconnect(initial) is True
        (generation_one,) = harness.generations()

        harness.await_park()
        fresh = harness.client
        assert fresh is not None
        assert harness.deliver_bleak_disconnect(fresh) is True
        # Explicit close lands while the worker is still parked in the window.
        harness.close()

        harness.probe_gate.release()
        harness.join_all()
        # No handoff generation, no orphan, and no compensating disconnect for
        # the closing interface.
        assert len(harness.generations()) == 1
        assert harness._reconnect_scheduler._reconnect_thread is None
        assert len(harness.connect_attempts) == 1
        # One public disconnect event per accepted loss; close suppressed the
        # commit's compensating event.
        assert harness.disconnect_events == 2
        assert harness.session.closed is True
        # The owning exit consumed the latch even though it declined to spawn.
        assert harness._reconnect_scheduler._reloss_pending is False

    @pytest.mark.unit
    def test_disabled_retries_mid_window_start_no_handoff(self) -> None:
        """Disabling retries during the window keeps the exit terminal."""
        harness = _HandoffInterface()
        initial = harness.establish_session()
        harness.arm_window_on_next_connect()
        assert harness.deliver_bleak_disconnect(initial) is True
        (generation_one,) = harness.generations()

        harness.await_park()
        fresh = harness.client
        assert fresh is not None
        assert harness.deliver_bleak_disconnect(fresh) is True
        harness.auto_reconnect = False

        harness.probe_gate.release()
        harness.join_all()
        assert len(harness.generations()) == 1
        assert harness._reconnect_scheduler._reconnect_thread is None
        assert len(harness.connect_attempts) == 1
        assert harness._reconnect_scheduler._reloss_pending is False

    @pytest.mark.unit
    def test_disabled_retries_from_the_start_schedule_nothing(self) -> None:
        """With retries disabled an accepted loss never spawns a worker."""
        harness = _HandoffInterface()
        harness.auto_reconnect = False
        initial = harness.establish_session()
        assert harness.deliver_bleak_disconnect(initial) is False
        harness.join_all()
        assert harness.generations() == []
        assert harness._reconnect_scheduler._reconnect_thread is None
        assert harness.client is None
        assert harness._state_manager._current_state is ConnectionState.DISCONNECTED

    @pytest.mark.unit
    def test_exhausted_policy_handoff_is_one_bounded_generation(self) -> None:
        """The handoff generation terminates under an exhausted retry policy."""
        harness = _HandoffInterface()
        # Bound the successor: after one failed attempt the policy refuses
        # further retries — an explained terminal, not an endless owner.
        bounded_policy = ReconnectPolicy(
            initial_delay=0.01,
            max_delay=0.02,
            backoff=2.0,
            jitter_ratio=0.0,
            max_retries=0,
        )
        harness._reconnect_scheduler._reconnect_policy = bounded_policy
        harness._reconnect_scheduler._reconnect_worker = ReconnectWorker(
            cast("BLEInterface", harness), bounded_policy
        )
        initial = harness.establish_session()
        harness.arm_window_on_next_connect()
        harness.fail_attempt(2)
        assert harness.deliver_bleak_disconnect(initial) is True
        (generation_one,) = harness.generations()

        harness.await_park()
        fresh = harness.client
        assert fresh is not None
        assert harness.deliver_bleak_disconnect(fresh) is True
        harness.probe_gate.release()
        harness.join_all()

        # Exactly one successor generation dialed once, hit the exhausted
        # policy, and exited: no orphan workers, no further retries.
        assert len(harness.generations()) == 2
        assert harness._reconnect_scheduler._reconnect_thread is None
        assert harness._reconnect_scheduler._reloss_pending is False
        assert len(harness.connect_attempts) == 2
        assert harness.client is None
        assert harness._state_manager._current_state is ConnectionState.DISCONNECTED

    @pytest.mark.unit
    def test_provisional_disconnect_does_not_restart_exhausted_policy(self) -> None:
        """A provisional loss consumed by a failed attempt does not reset policy."""
        harness = _HandoffInterface()
        bounded_policy = ReconnectPolicy(
            initial_delay=0.01,
            max_delay=0.02,
            backoff=2.0,
            jitter_ratio=0.0,
            max_retries=0,
        )
        harness._reconnect_scheduler._reconnect_policy = bounded_policy
        harness._reconnect_scheduler._reconnect_worker = ReconnectWorker(
            cast("BLEInterface", harness), bounded_policy
        )
        initial = harness.establish_session()
        harness.disconnect_attempt(1)

        assert harness.deliver_bleak_disconnect(initial) is True
        harness.join_all()

        assert len(harness.generations()) == 1
        assert harness._reconnect_scheduler._reconnect_thread is None
        assert harness._reconnect_scheduler._reloss_pending is False
        assert harness._reconnect_scheduler._reloss_retry_timer is None
        assert len(harness.connect_attempts) == 1
        assert harness.client is None
        assert harness._state_manager._current_state is ConnectionState.DISCONNECTED

    @pytest.mark.unit
    def test_stale_and_unowned_disconnects_start_no_retries(self) -> None:
        """Stale or unowned deliveries never schedule or clear sessions."""
        harness = _HandoffInterface()

        # A disconnect for a link nobody owns is ignored entirely.
        unowned = _HandoffClient(_ADDRESS)
        assert harness.deliver_bleak_disconnect(unowned) is True
        assert harness.generations() == []
        assert harness._reconnect_scheduler._reconnect_thread is None
        # Non-accept dispositions never reach scheduling, so no latch is set.
        assert harness._reconnect_scheduler._reloss_pending is False

        # Generation 1 recovers a real loss and exits cleanly.
        initial = harness.establish_session()
        assert harness.deliver_bleak_disconnect(initial) is True
        harness.join_all()
        assert len(harness.generations()) == 1
        recovered = harness.client
        assert recovered is not None
        assert harness._state_manager._current_state is ConnectionState.CONNECTED

        # A stale re-delivery of the consumed generation's link event must not
        # retire the current session nor start another generation.
        assert harness.deliver_bleak_disconnect(initial) is True
        assert harness.client is recovered
        assert harness._state_manager._current_state is ConnectionState.CONNECTED
        assert len(harness.generations()) == 1
        assert len(harness.connect_attempts) == 1
        assert harness._reconnect_scheduler._reconnect_thread is None
        assert harness._reconnect_scheduler._reloss_pending is False

    @pytest.mark.unit
    def test_late_exit_cannot_consume_successor_pending_loss(self) -> None:
        """A stale exit callback cannot consume a live successor's latch.

        Generation chain: gen 1 parks and latches a loss; its exit hands the
        loss to gen 2; gen 2 parks and its fresh session's loss latches while
        gen 2 is alive. A late duplicate exit callback from gen 1 must leave
        that latch for gen 2's own exit, which hands the loss to gen 3.
        """
        harness = _HandoffInterface()
        initial = harness.establish_session()
        exit_callbacks = harness.thread_coordinator.exit_callbacks

        # Gen 1: scheduled by a real loss, parked at its post-commit probe,
        # fresh session's loss latched while it is alive.
        harness.arm_window_on_next_connect()
        assert harness.deliver_bleak_disconnect(initial) is True
        (generation_one,) = harness.generations()
        harness.await_park()
        fresh_one = harness.client
        assert fresh_one is not None
        assert harness.deliver_bleak_disconnect(fresh_one) is True
        assert harness._reconnect_scheduler._reloss_pending is True

        # Arm gen 2's window before gen 1 exits, so gen 2 parks at its own
        # post-commit probe deterministically.
        harness.arm_window_on_next_connect()
        harness.probe_gate.release()
        generation_one.join(timeout=_JOIN_TIMEOUT_SEC)
        assert not generation_one.is_alive()
        # Gen 1's owning exit consumed the latch and spawned gen 2.
        assert harness._reconnect_scheduler._reloss_pending is False
        assert len(harness.generations()) == 2
        generation_two = harness.generations()[1]

        # Gen 2 parks; its fresh session's loss latches while gen 2 is alive.
        harness.await_park()
        fresh_two = harness.client
        assert fresh_two is not None
        assert fresh_two is not fresh_one
        assert harness.deliver_bleak_disconnect(fresh_two) is True
        assert harness._reconnect_scheduler._reloss_pending is True

        # A late duplicate exit callback from generation 1 (its own real exit
        # already ran) must not consume gen 2's pending latch.
        exit_callbacks[0]()
        assert harness._reconnect_scheduler._reloss_pending is True
        assert harness._reconnect_scheduler._reconnect_thread is generation_two

        # Gen 2's own exit hands the latched loss to gen 3, which recovers.
        harness.probe_gate.release()
        harness.join_all()
        assert len(harness.generations()) == 3
        assert harness._reconnect_scheduler._reconnect_thread is None
        assert harness._reconnect_scheduler._reloss_pending is False
        assert len(harness.connect_attempts) == 3
        assert harness.client is not None
        assert harness._state_manager._current_state is ConnectionState.CONNECTED

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("coordinator_factory", "expected_generations"),
        [
            pytest.param(
                lambda: _CreateFailureCoordinator(fail_on_call=2),
                2,
                id="creation-failure",
            ),
            pytest.param(
                lambda: _StartFailureCoordinator(fail_on_call=2),
                3,
                id="start-failure",
            ),
            pytest.param(
                lambda: _NoStartCoordinator(no_start_on=2),
                3,
                id="probe-failure",
            ),
        ],
    )
    def test_handoff_launch_failure_recovers_with_backoff(
        self,
        coordinator_factory: Callable[[], _RecordingThreadCoordinator],
        expected_generations: int,
    ) -> None:
        """A launch failure restores the loss and a delayed retry recovers it."""
        harness = _HandoffInterface(thread_coordinator=coordinator_factory())
        harness._reconnect_scheduler._reloss_retry_delay = 0.01
        initial = harness.establish_session()
        harness.arm_window_on_next_connect()
        assert harness.deliver_bleak_disconnect(initial) is True
        (generation_one,) = harness.generations()
        harness.await_park()
        fresh = harness.client
        assert fresh is not None
        assert harness.deliver_bleak_disconnect(fresh) is True

        harness.probe_gate.release()
        generation_one.join(timeout=_JOIN_TIMEOUT_SEC)
        assert not generation_one.is_alive()

        deadline = time.monotonic() + _JOIN_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if (
                len(harness.generations()) >= expected_generations
                and harness.client is not None
                and harness._state_manager._current_state is ConnectionState.CONNECTED
            ):
                harness.join_all()
                break
            time.sleep(0.01)
        else:
            pytest.fail("handoff did not recover the loss after a launch failure")

        assert len(harness.generations()) == expected_generations
        if expected_generations == 3:
            failed_successor = harness.generations()[1]
            assert getattr(failed_successor, "ident", None) is None
            assert not failed_successor.is_alive()
        assert harness._reconnect_scheduler._reconnect_thread is None
        assert harness._reconnect_scheduler._reloss_pending is False
        assert harness._reconnect_scheduler._reloss_retry_timer is None
        assert len(harness.connect_attempts) == 2
        assert harness.client is not None
        assert harness._state_manager._current_state is ConnectionState.CONNECTED

    @pytest.mark.unit
    def test_newer_generation_replacement_is_never_cleared(self) -> None:
        """A newer session published during the window survives the handoff."""
        harness = _HandoffInterface()
        initial = harness.establish_session()
        harness.arm_window_on_next_connect()
        assert harness.deliver_bleak_disconnect(initial) is True
        (generation_one,) = harness.generations()

        harness.await_park()
        fresh = harness.client
        assert fresh is not None
        assert harness.deliver_bleak_disconnect(fresh) is True
        # A newer-generation owner publishes a replacement session while the
        # worker is still parked in the window (higher session epoch).
        replacement = harness.replace_session()

        harness.probe_gate.release()
        harness.join_all()

        # The latched loss is an explained terminal, not a stuck state: the
        # newer session owns the live link, so the handoff declines to spawn a
        # generation against it. The exiting worker cleared only its own
        # reference; the successor session was never cleared and no dial was
        # started against the live session.
        assert len(harness.generations()) == 1
        assert harness._reconnect_scheduler._reconnect_thread is None
        assert harness.client is replacement
        assert harness._state_manager._current_state is ConnectionState.CONNECTED
        assert len(harness.connect_attempts) == 1
        # No compensating disconnect may fire for a replaced session: one
        # public event per accepted loss only.
        assert harness.disconnect_events == 2
        assert harness._reconnect_scheduler._reloss_pending is False
