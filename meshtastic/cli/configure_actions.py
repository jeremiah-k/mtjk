"""Configure/set execution runtime for the connected Meshtastic CLI.

Owns the configure transaction lifecycle, SetURL stability handling, reconnect
verification, and configure-file dispatch; preference parsing is injected explicitly.
"""

# The configure execution runtime and its dry-run preview rendering share the
# transaction/section helpers in this module; splitting them would fork the
# validation semantics they exist to share.
# pylint: disable=too-many-lines

from __future__ import annotations

import contextvars
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, NamedTuple, NoReturn

from google.protobuf.descriptor import FieldDescriptor

import meshtastic.util
from meshtastic._command_scope import _get_command_scope
from meshtastic._deadline import (
    _DeadlineExpired,
    _operation_deadline,
    _remaining_timeout,
)
from meshtastic.cli import config_io as _config_io
from meshtastic.cli import configure_values
from meshtastic.cli import preference_runtime as cli_preference_runtime
from meshtastic.cli import runtime as cli_runtime
from meshtastic.cli.config_preview import (
    PREVIEW_CURRENT_NOT_SET,
    PREVIEW_NO_CHANGES_MESSAGE,
    ConfigSnapshotCopies,
    preview_requested,
    render_preview_value,
)
from meshtastic.cli.config_readiness import ensure_config_sections_loaded
from meshtastic.cli.context import CliContext, CliExit, _terminate_cli
from meshtastic.configuration import _copy_value

# Verification helpers moved to meshtastic.configure_verify. Historical module
# patch seams in tests and the meshtastic.__main__ compat wrappers address them
# through this module, so rebind them explicitly.
# pylint: disable=unused-import,useless-import-alias
from meshtastic.configure_verify import (  # noqa: F401 - compatibility re-export
    ConfigureReconnectResult as ConfigureReconnectResult,
)
from meshtastic.configure_verify import (
    _channel_url_matches_current_device_state as _channel_url_matches_current_device_state,
)
from meshtastic.configure_verify import _device_lora_config as _device_lora_config
from meshtastic.configure_verify import _flatten_leaf_paths as _flatten_leaf_paths
from meshtastic.configure_verify import _invalidate_requested_config_sections
from meshtastic.configure_verify import _is_repeated_field as _is_repeated_field
from meshtastic.configure_verify import _parse_channel_set as _parse_channel_set
from meshtastic.configure_verify import (
    _refresh_no_disconnect_verify_state as _refresh_no_disconnect_verify_state,
)
from meshtastic.configure_verify import (
    _verify_channel_url_against_state as _verify_channel_url_against_state,
)
from meshtastic.configure_verify import (
    _verify_config_sections as _verify_config_sections,
)
from meshtastic.configure_verify import (
    _verify_post_reconnect_config as _verify_post_reconnect_config,
)
from meshtastic.mesh_interface import MeshInterface
from meshtastic.node import ADMIN_RESPONSE_WAIT_SECONDS
from meshtastic.protobuf import admin_pb2, mesh_pb2

logger = logging.getLogger(__name__)

CONFIG_APPLY_DELAY_SECONDS = 0.5
CONFIG_WRITE_PACE_SECONDS = 0.1
CONFIG_SETURL_DELAY_SECONDS = 2.0
CONFIG_COMMIT_SETTLE_SECONDS = 1.0
CONFIG_RECONNECT_WAIT_SECONDS = 15.0
CONFIG_REBOOT_PROBE_SECONDS = 2.0
CONFIG_POLL_INTERVAL_SECONDS = 0.2
SETURL_STABILITY_TIMEOUT_SECONDS = 30.0
SETURL_STABILITY_MAX_ATTEMPTS = 3
SETURL_STABILITY_WINDOW_SECONDS = 1.5
SETURL_RECONNECT_WAIT_SECONDS = 10.0
SETURL_STABILITY_POLL_SECONDS = 0.1

PREFS_WITH_AVAILABILITY_CHANGES: frozenset[str] = frozenset({"lora.region"})
"""Preference writes that can interrupt local readback without proving an apply.

LoRa settings apply live on firmware 2.8; first-time region provisioning can
also generate a PKI identity. Firmware 2.6/2.7 may reboot for radio changes.
Bounded verification and mismatch detection remain required when the device
responds. Only unavailable readback can be reported as an unverified send.
"""

CONFIGURE_DIRECT_SETTINGS_HEADER = (
    "Applying direct configuration values "
    "(channel URL updates may trigger reconnect/reboot)..."
)
CONFIGURE_PREVIEW_HEADER = (
    "Dry run: previewing --configure document without writing changes."
)
_MIXED_REGION_URL_REFUSAL_MESSAGE = (
    "ERROR: channel_url changes the LoRa region and cannot be combined "
    "with config/module_config writes. Apply the other settings in a "
    "separate --configure invocation before the region-changing URL; "
    "no configuration writes were sent."
)
ALLOWED_CONFIGURE_KEYS = frozenset(
    {
        "owner",
        "owner_short",
        "ownerShort",
        "is_unmessagable",
        "is_licensed",
        "channel_url",
        "channelUrl",
        "canned_messages",
        "ringtone",
        "location",
        "config",
        "module_config",
    }
)


CONFIGURE_RECONNECT_MESSAGES: dict[ConfigureReconnectResult, str] = {
    ConfigureReconnectResult.VERIFIED: (
        "Post-reconnect verification: device reconnected, configuration reloaded, "
        "and all requested settings were verified."
    ),
    ConfigureReconnectResult.VERIFICATION_INCOMPLETE: (
        "Post-reconnect verification: device reconnected and configuration reloaded, "
        "but not all requested settings could be verified."
    ),
    ConfigureReconnectResult.CONFIG_RELOAD_FAILED: (
        "Post-reconnect verification: device reconnected, but configuration reload "
        "failed. Settings may still be applying."
    ),
    ConfigureReconnectResult.RECONNECT_FAILED: (
        "Post-reconnect verification: device did not reconnect within the timeout. "
        "Configuration may still be applying."
    ),
}


def _configure_reconnect_message(result: ConfigureReconnectResult) -> str:
    """Return a fail-soft status message for reconnect verification.

    Parameters
    ----------
    result : ConfigureReconnectResult
        Verification result returned by the reconnect compatibility seam.

    Returns
    -------
    str
        Stable human-readable status, including a conservative fallback for an
        unrecognized future result.
    """
    return CONFIGURE_RECONNECT_MESSAGES.get(
        result,
        "Post-reconnect verification: unrecognized verification result "
        f"{result!r}. Configuration may still be applying.",
    )


def _configure_failure_message(result: ConfigureReconnectResult) -> str:
    """Return a fail-closed error message for a non-verified local configure.

    Parameters
    ----------
    result : ConfigureReconnectResult
        Reconnect/verification outcome that is not ``VERIFIED``.

    Returns
    -------
    str
        Distinct actionable error text embedding the fail-soft status detail.
    """
    detail = _configure_reconnect_message(result)
    if result == ConfigureReconnectResult.RECONNECT_FAILED:
        return (
            "ERROR: configuration was sent, but the device did not reconnect, so "
            f"the requested settings could not be verified. {detail}"
        )
    if result == ConfigureReconnectResult.CONFIG_RELOAD_FAILED:
        return (
            "ERROR: configuration was sent, but the device configuration did not "
            f"reload, so the requested settings could not be verified. {detail}"
        )
    if result == ConfigureReconnectResult.VERIFICATION_INCOMPLETE:
        return (
            "ERROR: configuration was sent, but fresh device state did not confirm "
            f"the requested settings. {detail}"
        )
    return (
        "ERROR: configuration was sent, but post-apply verification could not be "
        f"completed. {detail}"
    )


class _ConfigureCommandResult(tuple[bool, bool]):
    """Two-item compatibility result with internal request-sent metadata.

    The tuple payload intentionally remains ``(settings_transaction_started,
    local_channel_url_applied)`` so existing private compatibility callers can
    continue unpacking or comparing the historical two-item result. Dispatch also
    consumes ``request_sent`` to avoid waiting for an ACK after a true no-op.
    """

    request_sent: bool

    def __new__(
        cls,
        settings_transaction_started: bool,
        local_channel_url_applied: bool,
        *,
        request_sent: bool,
    ) -> _ConfigureCommandResult:
        """Create a compatibility tuple carrying internal lifecycle metadata."""
        result = super().__new__(
            cls, (settings_transaction_started, local_channel_url_applied)
        )
        result.request_sent = request_sent
        return result

    @property
    def settings_transaction_started(self) -> bool:
        """Return whether a firmware settings transaction was started."""
        return self[0]

    @property
    def local_channel_url_applied(self) -> bool:
        """Return whether a local channel URL write was actually sent."""
        return self[1]


class _PreparedConfigureDocument(NamedTuple):
    """Validated YAML document and normalized values ready for device access.

    Attributes
    ----------
    direct_values : configure_values._DirectConfigureValues
        Normalized direct-write values.
    config_sections : dict[str, dict[str, Any]]
        Validated LocalConfig section mappings.
    module_config_sections : dict[str, dict[str, Any]]
        Validated LocalModuleConfig section mappings.
    """

    direct_values: configure_values._DirectConfigureValues
    config_sections: dict[str, dict[str, Any]]
    module_config_sections: dict[str, dict[str, Any]]


@dataclass(frozen=True, slots=True)
class _ConfigureExecutionPlan:
    """Immutable device-independent plan for one configure document.

    Parameters
    ----------
    prepared : _PreparedConfigureDocument
        Validated document with normalized direct and protobuf-section values.
    destination : str
        Destination value from the parsed CLI invocation.
    is_local_target : bool
        Whether the destination resolves to the locally connected node.
    has_config_writes : bool
        Whether a firmware settings transaction is required.
    """

    prepared: _PreparedConfigureDocument
    destination: str
    is_local_target: bool
    has_config_writes: bool


@dataclass(frozen=True, slots=True)
class ConfigureHooks:
    """Entrypoint-owned dependencies used by configure execution.

    Parameters
    ----------
    cli_exit : CliExit
        User-facing exit handler with an optional status code.
    cli_print : Callable[[str], None]
        Quiet-aware reporter.
    traverse_config : Callable[..., bool]
        Preference-tree application compatibility seam.
    preflight_mode : contextvars.ContextVar[bool]
        Context flag shared with preference assignment output suppression.
    is_local_destination : Callable[[Any, str], bool]
        Destination classifier.
    post_seturl_stability_check : Callable[..., bool]
        Transport-stability verifier used after a local channel URL write.
    post_configure_reconnect_and_verify : Callable[..., ConfigureReconnectResult]
        Reconnect and value-verification helper used after transaction commit.
    channel_url_matches_current_device_state : Callable[[Any, str], bool]
        Comparator used to skip redundant channel URL writes.
    pace_configure_write : Callable[..., None]
        Inter-write pacing hook used while applying a transaction.
    """

    cli_exit: CliExit
    cli_print: Callable[[str], None]
    traverse_config: Callable[..., bool]
    preflight_mode: contextvars.ContextVar[bool]
    is_local_destination: Callable[[Any, str], bool]
    post_seturl_stability_check: Callable[..., bool]
    post_configure_reconnect_and_verify: Callable[..., ConfigureReconnectResult]
    channel_url_matches_current_device_state: Callable[[Any, str], bool]
    pace_configure_write: Callable[..., None]


@dataclass(frozen=True, slots=True)
class ConfigureActionHooks:
    """Compatibility seams used by connected configure action dispatch.

    The ``preview_*`` seams are optional dry-run hooks. ``None`` (the default)
    keeps historical construction call sites working; when a dry run is
    requested without the needed seam, dispatch fails closed instead of falling
    through to the mutating handlers.
    """

    handle_set_command: Callable[[MeshInterface, Any, dict[str, Any]], None]
    handle_configure_command: Callable[
        [MeshInterface, Any, dict[str, Any]], tuple[bool, bool]
    ]
    export_config: Callable[[MeshInterface], str]
    cli_exit: CliExit
    # Accepts keyword options (for example ``force``) so forced output such as
    # the dry-run summary can bypass ``--quiet``.
    cli_print: Callable[..., None]
    is_local_destination: Callable[[Any, str], bool]
    export_profile: Callable[[MeshInterface], bytes] = _config_io._export_profile
    preview_set_command: Callable[[MeshInterface, Any, dict[str, Any]], Any] | None = (
        None
    )
    preview_configure_command: (
        Callable[[MeshInterface, Any, dict[str, Any], Any], None] | None
    ) = None


def _post_configure_reconnect_and_verify(
    interface: MeshInterface,
    *,
    timeout: float,
    node_dest: str,
    verify_channel_url: str | None = None,
    verify_config_fields: dict[str, dict[str, Any]] | None = None,
    verify_module_config_fields: dict[str, dict[str, Any]] | None = None,
    verify_channel_url_against_state: Callable[..., bool] = (
        _verify_channel_url_against_state
    ),
) -> ConfigureReconnectResult:
    """Reconnect after a configure commit, reload config, and verify values.

    After ``commitSettingsTransaction()``, the firmware may reboot the device.
    The mesh interface already tracks a generation counter (``configId``) that
    the device echoes back through ``config_complete_id`` when it finishes
    shipping the post-reboot config. ``_handle_from_radio_rebooted`` calls
    ``_start_config()`` on each reboot, which bumps ``configId`` and re-issues
    ``want_config_id`` to the device.

    This helper:

    1. Snapshots the pre-operation ``configId`` (the authoritative generation
       signal) and probes for any reboot indication (disconnect or generation
       bump) for a short window.

    2. If a disconnect was observed, waits for reconnect within the remaining
       timeout budget.

    3. If ``configId`` is still the snapshot value, no reboot was observed on
       the receive side, so the helper bumps it via ``_start_config()`` to ask
       the device for a fresh full config (single, generation-aware refresh).

    4. Calls ``waitForConfig()`` exactly once. A failure here is reported as
       ``CONFIG_RELOAD_FAILED``; success moves to value verification.

    5. If verification targets were provided, runs the value-aware comparator
       once; mismatches become ``VERIFICATION_INCOMPLETE``.

    Parameters
    ----------
    interface : MeshInterface
        Connected interface observed for disconnect/reconnect.
    timeout : float
        Shared reboot-recovery budget in seconds for probing, reconnecting,
        and managed configuration reload waits.
    node_dest : str
        Destination whose configuration is reloaded and verified.
    verify_channel_url : str | None
        Normalized channel URL expected after reload.
    verify_config_fields : dict[str, dict[str, Any]] | None
        Requested local-config sections and fields to compare.
    verify_module_config_fields : dict[str, dict[str, Any]] | None
        Requested module-config sections and fields to compare.
    verify_channel_url_against_state : Callable[..., bool]
        Channel-state comparison seam.

    Returns
    -------
    ConfigureReconnectResult
        Reconnect, reload, and requested-value verification outcome.
    """
    try:
        with _operation_deadline(timeout):
            start_time = time.monotonic()
            deadline = start_time + timeout
            pre_op_config_id = getattr(interface, "configId", None)
            # Full config download does not clear every protobuf section itself. Invalidate
            # the touched sections before any recovery request so a staged value cannot
            # stand in for a device response, even when the initial readback send failed.
            local_node = getattr(interface, "localNode", None)
            if local_node is not None:
                _invalidate_requested_config_sections(
                    local_node,
                    config_fields=verify_config_fields,
                    module_config_fields=verify_module_config_fields,
                )

            probe_deadline = min(start_time + CONFIG_REBOOT_PROBE_SECONDS, deadline)
            logger.debug(
                "Probing for reboot indication up to %.1fs (configId or isConnected)...",
                max(probe_deadline - time.monotonic(), 0.0),
            )
            while time.monotonic() < probe_deadline:
                if not interface.isConnected.is_set():
                    logger.info("Device disconnected (reboot indication received).")
                    break
                if getattr(interface, "configId", None) != pre_op_config_id:
                    logger.info("Device rebooted (generation counter advanced).")
                    break
                time.sleep(_remaining_timeout(CONFIG_POLL_INTERVAL_SECONDS))

            if not interface.isConnected.is_set():
                while time.monotonic() < deadline:
                    if interface.isConnected.is_set():
                        logger.info("Device reconnected.")
                        break
                    # Embedded commands may wait for their owner to reconnect,
                    # but must never reopen the caller-owned transport.
                    if (
                        _get_command_scope(interface) is None
                        and cli_runtime._is_serial_reconnect_client(interface)
                        and cli_runtime._serial_should_reconnect(interface)
                    ):
                        cli_runtime._poll_serial_reconnect(interface)
                    else:
                        time.sleep(_remaining_timeout(CONFIG_POLL_INTERVAL_SECONDS))

            if not interface.isConnected.is_set():
                logger.warning(
                    "Device did not reconnect within %.1fs after configure commit. "
                    "Configuration may still be applying.",
                    timeout,
                )
                return ConfigureReconnectResult.RECONNECT_FAILED

            if getattr(interface, "configId", None) == pre_op_config_id:
                start_config = getattr(interface, "_start_config", None)
                if callable(start_config):
                    try:
                        start_config()
                    except Exception:
                        logger.warning(
                            "Failed to request a fresh config generation after reconnect; "
                            "waiting for config completion anyway.",
                            exc_info=True,
                        )
                    else:
                        logger.debug(
                            "No reboot observed via generation counter; "
                            "requested fresh full config via want_config_id."
                        )

            try:
                _remaining_timeout(timeout)
                interface.waitForConfig()
                _remaining_timeout(timeout)
                logger.info("Device config reloaded after reboot.")
            except Exception:
                logger.warning(
                    "Device reconnected but config reload failed; "
                    "configuration may still be applying.",
                    exc_info=True,
                )
                return ConfigureReconnectResult.CONFIG_RELOAD_FAILED

            has_verification = (
                verify_channel_url
                or verify_config_fields
                or verify_module_config_fields
            )
            if not has_verification:
                return ConfigureReconnectResult.VERIFIED

            try:
                result = _verify_post_reconnect_config(
                    interface,
                    node_dest,
                    verify_channel_url=verify_channel_url,
                    verify_config_fields=verify_config_fields,
                    verify_module_config_fields=verify_module_config_fields,
                    verify_channel_url_against_state=verify_channel_url_against_state,
                )
            except Exception:
                logger.warning(
                    "Post-reconnect verification failed unexpectedly.",
                    exc_info=True,
                )
                return ConfigureReconnectResult.VERIFICATION_INCOMPLETE

            _remaining_timeout(timeout)
            return result
    except _DeadlineExpired:
        return (
            ConfigureReconnectResult.CONFIG_RELOAD_FAILED
            if interface.isConnected.is_set()
            else ConfigureReconnectResult.RECONNECT_FAILED
        )


def _post_seturl_stability_check(
    interface: MeshInterface,
    *,
    timeout: float = SETURL_STABILITY_TIMEOUT_SECONDS,
) -> bool:
    """Confirm that the transport stabilizes after a local ``setURL`` write.

    Parameters
    ----------
    interface : MeshInterface
        Connected interface whose transport and config reload are observed.
    timeout : float
        Total reconnect/stability budget in seconds.

    Returns
    -------
    bool
        ``True`` when the transport remains connected through a stability window
        and ``waitForConfig()`` succeeds; otherwise ``False``.
    """
    deadline = time.monotonic() + timeout

    is_connected_event = getattr(interface, "isConnected", None)

    def _event_is_set() -> bool:
        """Return whether the interface exposes a currently-set connection event."""
        return bool(
            is_connected_event is not None
            and hasattr(is_connected_event, "is_set")
            and is_connected_event.is_set()
        )

    def _event_wait(timeout_seconds: float) -> bool:
        """Wait on the interface connection event when that seam is available.

        Parameters
        ----------
        timeout_seconds : float
            Maximum wait in seconds.

        Returns
        -------
        bool
            Event wait result, or ``False`` when no compatible event exists.
        """
        return bool(
            is_connected_event is not None
            and hasattr(is_connected_event, "wait")
            and is_connected_event.wait(timeout_seconds)
        )

    def _trigger_reconnect() -> bool:
        """Best-effort trigger one reconnect attempt and report connected state.

        Returns
        -------
        bool
            ``True`` when the interface is connected after the reconnect trigger.
        """
        reconnect = getattr(interface, "_attempt_reconnect", None)
        if callable(reconnect):
            try:
                if reconnect():
                    return _event_is_set()
            except Exception as exc:
                logger.warning(
                    "post-setURL reconnect hook failed (exception=%s)",
                    type(exc).__name__,
                )
        connect = getattr(interface, "connect", None)
        if callable(connect):
            try:
                connect()
            except Exception as exc:
                logger.warning(
                    "post-setURL connect() trigger failed (exception=%s)",
                    type(exc).__name__,
                )
        return _event_is_set()

    for _attempt in range(SETURL_STABILITY_MAX_ATTEMPTS):
        if time.monotonic() >= deadline:
            return False

        if not _event_is_set():
            _trigger_reconnect()
            remaining = deadline - time.monotonic()
            if remaining > 0:
                _event_wait(min(SETURL_RECONNECT_WAIT_SECONDS, remaining))

        if not _event_is_set():
            logger.warning(
                "Transport not connected after setURL (attempt %d/%d)",
                _attempt + 1,
                SETURL_STABILITY_MAX_ATTEMPTS,
            )
            continue

        stability_end = time.monotonic() + SETURL_STABILITY_WINDOW_SECONDS
        stable = True
        while time.monotonic() < stability_end:
            if not _event_is_set():
                stable = False
                break
            time.sleep(SETURL_STABILITY_POLL_SECONDS)

        if not stable:
            logger.warning(
                "Transport dropped during stability window (attempt %d/%d)",
                _attempt + 1,
                SETURL_STABILITY_MAX_ATTEMPTS,
            )
            continue

        try:
            interface.waitForConfig()
            return True
        except Exception:
            logger.warning(
                "Config reload failed after setURL (attempt %d/%d)",
                _attempt + 1,
                SETURL_STABILITY_MAX_ATTEMPTS,
                exc_info=True,
            )
            continue

    return False


def _validate_mapping_sections(
    hooks: ConfigureHooks,
    *,
    top_level_key: str,
    section_mapping: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Validate that each section payload is a mapping.

    Parameters
    ----------
    hooks : ConfigureHooks
        CLI exit/reporting hooks used for validation failures.
    top_level_key : str
        Parent YAML key used to build diagnostics.
    section_mapping : dict[str, Any]
        Section names and their raw YAML payloads.

    Returns
    -------
    dict[str, dict[str, Any]]
        The same section mapping narrowed to mapping-valued payloads. Empty
        mappings (for example ``audio: {}``) are valid because exports use them
        to represent protobuf default values.
    """
    _validate_string_mapping_keys(
        hooks,
        section_mapping,
        path=top_level_key,
    )
    validated_sections: dict[str, dict[str, Any]] = {}
    for section_name, section_value in section_mapping.items():
        if not isinstance(section_value, dict):
            _terminate_cli(
                hooks.cli_exit,
                f"ERROR: '{top_level_key}.{section_name}' must be a mapping, got "
                f"{type(section_value).__name__}",
            )
        validated_sections[section_name] = section_value
    return validated_sections


def _validate_string_mapping_keys(
    hooks: ConfigureHooks,
    mapping: dict[Any, Any],
    *,
    path: str,
) -> None:
    """Reject YAML mapping keys that cannot name configuration fields."""
    for key, value in mapping.items():
        if not isinstance(key, str):
            _terminate_cli(
                hooks.cli_exit,
                f"ERROR: {path} keys must be strings, got {key!r} "
                f"({type(key).__name__}).",
            )
        if isinstance(value, dict):
            _validate_string_mapping_keys(
                hooks,
                value,
                path=f"{path}.{key}",
            )


def _validate_sections_against_roots(
    hooks: ConfigureHooks,
    roots: Iterable[tuple[str, Any, dict[str, dict[str, Any]]]],
) -> dict[str, Any]:
    """Traverse validated sections onto protobuf copies before any device write.

    Shared by the real apply preflight and the dry-run preview so both enforce
    identical traversal, descriptor, and metadata semantics. Traversal failures
    terminate with the same structural-error message the apply path uses.

    Parameters
    ----------
    hooks : ConfigureHooks
        Traversal, preflight-mode, and exit hooks used for validation.
    roots : Iterable[tuple[str, Any, dict[str, dict[str, Any]]]]
        ``(label, protobuf root, section mappings)`` groups in apply order.

    Returns
    -------
    dict[str, Any]
        Mutated candidate copies keyed by group label, holding the state the
        traversed assignments would produce. The real preflight discards them;
        the dry-run preview reads previewed values back from them.
    """
    validated_roots: dict[str, Any] = {}
    token = hooks.preflight_mode.set(True)
    try:
        for top_level_key, source_message, sections in roots:
            if not sections:
                continue
            candidate = type(source_message)()
            candidate.CopyFrom(source_message)
            for section, section_values in sections.items():
                failed_fields: list[str] = []
                applied = hooks.traverse_config(
                    section,
                    section_values,
                    candidate,
                    failed_fields=failed_fields,
                )
                if applied:
                    continue
                field_suffix = (
                    f" Invalid field: {failed_fields[0]}." if failed_fields else ""
                )
                _terminate_cli(
                    hooks.cli_exit,
                    f"Failed to apply {top_level_key} section {section!r} "
                    f"due to structural errors.{field_suffix}",
                )
            validated_roots[top_level_key] = candidate
    finally:
        hooks.preflight_mode.reset(token)
    return validated_roots


def _preflight_configure_sections(
    hooks: ConfigureHooks,
    target_node: Any,
    *,
    config_sections: dict[str, dict[str, Any]],
    module_config_sections: dict[str, dict[str, Any]],
) -> None:
    """Validate configuration values on protobuf copies before device mutation."""
    _validate_sections_against_roots(
        hooks,
        (
            ("config", target_node.localConfig, config_sections),
            ("module_config", target_node.moduleConfig, module_config_sections),
        ),
    )


def _pace_configure_write(
    remaining_writes: int,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Yield briefly between section writes while keeping transactions short."""
    if remaining_writes > 0:
        sleep_fn(CONFIG_WRITE_PACE_SECONDS)


def _apply_configure_channel_url(
    hooks: ConfigureHooks,
    target_node: Any,
    raw_channel_url: Any,
    *,
    config_key: str,
) -> bool:
    """Validate and apply one configured channel URL without exposing it."""
    if not isinstance(raw_channel_url, str):
        _terminate_cli(hooks.cli_exit, f"ERROR: {config_key} must be a string.")
    requested_channel_url = raw_channel_url.strip()
    if not requested_channel_url:
        _terminate_cli(hooks.cli_exit, f"ERROR: {config_key} must not be blank.")

    if hooks.channel_url_matches_current_device_state(
        target_node, requested_channel_url
    ):
        hooks.cli_print("Channel url already matches device state; skipping apply.")
        logger.info("Skipping setURL apply because channel URL already matches.")
        return False

    hooks.cli_print("Setting channel url to <redacted>")
    target_node.setURL(requested_channel_url)
    time.sleep(CONFIG_SETURL_DELAY_SECONDS)
    return True


def _close_failed_settings_transaction(
    target_node: Any,
    *,
    commit_attempted: bool,
    cli_print: Callable[[str], None],
) -> None:
    """Best-effort close an open settings transaction after a configuration failure.

    Parameters
    ----------
    cli_print : Callable[[str], None]
        Reporter used to surface partial-application risk.
    target_node : Any
        Node whose settings transaction was opened.
    commit_attempted : bool
        Whether the normal commit call was already attempted.

    Notes
    -----
    Firmware exposes begin/commit but no rollback/cancel operation. When a
    configuration transaction fails before commit is attempted, committing is the
    only available way to close the transaction; writes already accepted may therefore
    be applied. If
    the normal commit itself failed, final device-side state is unknown and a
    second commit is intentionally not sent.
    """

    def warn(message: str) -> None:
        # An application output sink may itself be the reason for the failure.
        # It must not prevent the best-effort device-side cleanup.
        try:
            cli_print(f"WARNING: {message}")
        except Exception:
            logger.warning(
                "Could not report settings transaction failure", exc_info=True
            )

    if commit_attempted:
        message = (
            "Settings transaction commit failed; device transaction state is unknown "
            "and configuration may be partially applied."
        )
        logger.warning(message)
        warn(message)
        return

    message = (
        "Configuration failed before the settings transaction completed; attempting "
        "to close it. Any writes already accepted may be committed."
    )
    logger.warning(message)
    try:
        warn(message)
    finally:
        try:
            target_node.commitSettingsTransaction()
        except Exception:
            logger.warning(
                "Failed to close settings transaction after configure failure; "
                "device transaction may remain open.",
                exc_info=True,
            )
            warn(
                "Could not close the failed settings transaction; the device "
                "may still have an open transaction."
            )


def _decode_configure_document(
    hooks: ConfigureHooks, raw_bytes: bytes | str, path: str
) -> dict[str, Any] | None:
    """Decode one configure document through the configuration I/O runtime."""
    return _config_io._decode_configure_document(  # noqa: SLF001
        raw_bytes, path, cli_exit=hooks.cli_exit
    )


def _profile_scaled_coordinates(
    configuration: dict[str, Any],
) -> tuple[int, int] | None:
    """Return the scaled coordinate pair carried by a binary profile decode.

    The binary DeviceProfile decoder attaches its exact wire-unit integers to
    the decoded location mapping; YAML documents carry no such provenance.
    """
    location = configuration.get("location")
    if isinstance(location, _config_io._ProfileFixedPositionLocation):  # noqa: SLF001
        return location.scaled_coordinates
    return None


def _load_and_validate_configure_document(
    hooks: ConfigureHooks,
    path: str,
) -> _PreparedConfigureDocument:
    """Load, structurally validate, and normalize one configure YAML document.

    Parameters
    ----------
    hooks : ConfigureHooks
        CLI reporting and validation hooks.
    path : str
        YAML document path.

    Returns
    -------
    _PreparedConfigureDocument
        Validated top-level mapping, normalized direct-write values, and narrowed
        config/module-config section mappings.
    """

    try:
        with open(path, "rb") as file:
            raw_bytes = file.read()
    except OSError as exc:
        _terminate_cli(
            hooks.cli_exit, f"ERROR: Failed to read configuration file: {exc}"
        )
    configuration = _decode_configure_document(hooks, raw_bytes, path)

    if configuration is None:
        _terminate_cli(hooks.cli_exit, "ERROR: YAML configuration file is empty")
    if not isinstance(configuration, dict):
        _terminate_cli(
            hooks.cli_exit,
            "ERROR: YAML configuration must be a mapping/dictionary, got "
            f"{type(configuration).__name__}",
        )
    if not configuration:
        _terminate_cli(
            hooks.cli_exit, "ERROR: Configuration file is empty; nothing to configure."
        )

    _validate_string_mapping_keys(hooks, configuration, path="configuration")

    unknown_keys = set(configuration) - ALLOWED_CONFIGURE_KEYS
    if unknown_keys:
        _terminate_cli(
            hooks.cli_exit,
            f"ERROR: Unknown top-level key(s) in YAML: {', '.join(sorted(unknown_keys))}",
        )
    if "channel_url" in configuration and "channelUrl" in configuration:
        _terminate_cli(
            hooks.cli_exit,
            "ERROR: Cannot specify both 'channel_url' and 'channelUrl' in the same "
            "configuration file; use one.",
        )
    if "owner_short" in configuration and "ownerShort" in configuration:
        _terminate_cli(
            hooks.cli_exit,
            "ERROR: Cannot specify both 'owner_short' and 'ownerShort' in the same "
            "configuration file; use one.",
        )

    direct_values = configure_values._validate_direct_configuration(
        hooks,
        configuration,
        scaled_coordinates=_profile_scaled_coordinates(configuration),
    )

    config_sections: dict[str, dict[str, Any]] = {}
    if "config" in configuration:
        config_value = configuration["config"]
        if not isinstance(config_value, dict) or not config_value:
            _terminate_cli(
                hooks.cli_exit,
                "ERROR: 'config' must be a non-empty mapping, got "
                f"{type(config_value).__name__}"
                f"{' (empty)' if isinstance(config_value, dict) else ''}",
            )
        config_sections = _validate_mapping_sections(
            hooks, top_level_key="config", section_mapping=config_value
        )

    module_config_sections: dict[str, dict[str, Any]] = {}
    if "module_config" in configuration:
        module_config_value = configuration["module_config"]
        if not isinstance(module_config_value, dict) or not module_config_value:
            _terminate_cli(
                hooks.cli_exit,
                "ERROR: 'module_config' must be a non-empty mapping, got "
                f"{type(module_config_value).__name__}"
                f"{' (empty)' if isinstance(module_config_value, dict) else ''}",
            )
        module_config_sections = _validate_mapping_sections(
            hooks,
            top_level_key="module_config",
            section_mapping=module_config_value,
        )

    return _PreparedConfigureDocument(
        direct_values=direct_values,
        config_sections=config_sections,
        module_config_sections=module_config_sections,
    )


def _local_owner_via_admin(target_node: Any) -> mesh_pb2.User | None:
    """Read the local node's owner record from the device's own admin getter.

    A nodeless connection (``--no-nodes``) can leave the client node database
    without the local entry that ``getMyUser()`` reads, so fall back to the
    admin ``get_owner`` getter — the same channel the owner write itself uses.
    The device's answer is authoritative and does not depend on ``nodesByNum``.

    Parameters
    ----------
    target_node : Any
        Local node whose owner record is read.

    Returns
    -------
    mesh_pb2.User | None
        The current owner record, or ``None`` when the node does not support
        the admin owner-getter seam, does not answer in time, or the
        transport rejects the request.
    """
    request_admin_response = getattr(target_node, "_request_admin_response", None)
    if not callable(request_admin_response):
        return None
    message = admin_pb2.AdminMessage()
    message.get_owner_request = True
    try:
        owner: mesh_pb2.User | None = request_admin_response(
            message,
            "get_owner_response",
            mesh_pb2.User,
            response_timeout_seconds=ADMIN_RESPONSE_WAIT_SECONDS,
        )
        return owner
    except Exception:  # pylint: disable=broad-except
        logger.debug("Local owner state request failed.", exc_info=True)
        return None


class _CurrentOwnerState(NamedTuple):
    """Current owner state resolved from the client cache or device."""

    user: dict[str, Any] | None
    owner: mesh_pb2.User | None


def _current_owner_state(
    hooks: ConfigureHooks, target_node: Any, *, purpose: str
) -> _CurrentOwnerState:
    """Resolve owner state from the client snapshot, then the device.

    Parameters
    ----------
    hooks : ConfigureHooks
        CLI reporting and termination seams.
    target_node : Any
        Target node whose owner state is read.
    purpose : str
        Description of the owner field being preserved for error messages.

    Returns
    -------
    _CurrentOwnerState
        Client-side user mapping or the local device's owner protobuf.

    Raises
    ------
    SystemExit
        Via the CLI exit seam when target identity/state cannot be resolved.
    """
    node_num = getattr(target_node, "nodeNum", None)
    interface = getattr(target_node, "iface", None)
    node_db_lock = getattr(interface, "_node_db_lock", None)
    my_node_num = getattr(getattr(interface, "myInfo", None), "my_node_num", None)
    if (
        not isinstance(node_num, int)
        or isinstance(node_num, bool)
        or node_db_lock is None
    ):
        _terminate_cli(
            hooks.cli_exit,
            f"Unable to preserve the current {purpose}: target owner state is unavailable.",
        )

    user: dict[str, Any] | None = None
    is_local_target = my_node_num is not None and node_num == my_node_num
    with node_db_lock:
        if is_local_target:
            get_my_user = getattr(interface, "getMyUser", None)
            stored_user = get_my_user() if callable(get_my_user) else None
            user = dict(stored_user) if isinstance(stored_user, dict) else None

    if user is None and is_local_target:
        # A nodeless connection (--no-nodes) can leave the client node
        # database empty. Query the device outside the node DB lock because
        # the admin getter blocks on a bounded response wait.
        owner = _local_owner_via_admin(target_node)
        if owner is not None:
            return _CurrentOwnerState(None, owner)

    if user is None:
        with node_db_lock:
            nodes_by_num = getattr(interface, "nodesByNum", None)
            node_data = (
                nodes_by_num.get(node_num) if isinstance(nodes_by_num, dict) else None
            )
            stored_user = node_data.get("user") if isinstance(node_data, dict) else None
            user = dict(stored_user) if isinstance(stored_user, dict) else None

    if user is None:
        _terminate_cli(
            hooks.cli_exit,
            f"Unable to preserve the current {purpose}: target owner state is unavailable.",
        )
    return _CurrentOwnerState(user, None)


def _licensed_from_state(
    hooks: ConfigureHooks, state: _CurrentOwnerState | None
) -> bool:
    """Derive the target's current licensed flag from resolved owner state.

    Parameters
    ----------
    hooks : ConfigureHooks
        CLI reporting and termination seams.
    state : _CurrentOwnerState | None
        Owner state resolved by :func:`_current_owner_state`, or ``None``
        when it was never resolved.

    Returns
    -------
    bool
        Current ``isLicensed`` value. Protobuf JSON omits scalar ``False``
        values, so a missing ``isLicensed`` key means ``False``.

    Raises
    ------
    SystemExit
        Via the CLI exit seam when owner state is unavailable or invalid.
    """
    if state is None:
        _terminate_cli(
            hooks.cli_exit,
            "Unable to preserve the current licensed flag: "
            "target owner state is unavailable.",
        )
    if state.owner is not None:
        return bool(state.owner.is_licensed)
    assert state.user is not None
    current = state.user.get("isLicensed", False)
    if not isinstance(current, bool):
        _terminate_cli(
            hooks.cli_exit,
            "Unable to preserve the current licensed flag: "
            "target owner state is invalid.",
        )
    return current


def _long_name_from_state(
    hooks: ConfigureHooks, state: _CurrentOwnerState | None
) -> str:
    """Derive the target's current long owner name from resolved owner state.

    Parameters
    ----------
    hooks : ConfigureHooks
        CLI reporting and termination seams.
    state : _CurrentOwnerState | None
        Owner state resolved by :func:`_current_owner_state`, or ``None``
        when it was never resolved.

    Returns
    -------
    str
        The current long owner name with surrounding whitespace stripped.

    Raises
    ------
    SystemExit
        Via the CLI exit seam when the current long name is unavailable or
        blank.
    """
    if state is None:
        _terminate_cli(
            hooks.cli_exit,
            "Unable to preserve the current owner name: "
            "target owner state is unavailable.",
        )
    if state.owner is not None:
        long_name: object = state.owner.long_name
    else:
        assert state.user is not None
        long_name = state.user.get("longName")
    if not isinstance(long_name, str) or not long_name.strip():
        _terminate_cli(
            hooks.cli_exit,
            "Unable to preserve the current owner name: "
            "target owner state is unavailable.",
        )
    return long_name.strip()


def _apply_direct_configuration(
    hooks: ConfigureHooks,
    target_node: Any,
    prepared: _PreparedConfigureDocument,
) -> bool:
    """Apply validated non-transactional values in compatibility-preserving order.

    Parameters
    ----------
    hooks : ConfigureHooks
        CLI reporting and channel-URL hooks.
    target_node : Any
        Node receiving the direct writes.
    prepared : _PreparedConfigureDocument
        Fully validated configure document.

    Returns
    -------
    bool
        ``True`` only when a channel URL write was actually sent.
    """
    values = prepared.direct_values
    direct_writes_started = False

    def _begin_direct_writes() -> None:
        """Print the direct-configuration header exactly once."""
        nonlocal direct_writes_started
        if not direct_writes_started:
            hooks.cli_print(CONFIGURE_DIRECT_SETTINGS_HEADER)
            direct_writes_started = True

    owner_flags_requested = (
        values.is_licensed is not None or values.is_unmessagable is not None
    )
    if owner_flags_requested:
        _begin_direct_writes()
        if values.owner is not None:
            hooks.cli_print(f"Setting device owner to {values.owner}")
        if values.owner_short is not None:
            hooks.cli_print(f"Setting device owner short to {values.owner_short}")
        if values.is_licensed is not None:
            hooks.cli_print(f"Setting licensed mode to {values.is_licensed}")
        if values.is_unmessagable is not None:
            hooks.cli_print(
                f"Setting owner unmessagable flag to {values.is_unmessagable}"
            )
        needs_current_state = values.is_licensed is None or values.owner is None
        current_state = (
            _current_owner_state(hooks, target_node, purpose="owner profile")
            if needs_current_state
            else None
        )
        is_licensed = (
            values.is_licensed
            if values.is_licensed is not None
            else _licensed_from_state(hooks, current_state)
        )
        # ``Node.setOwner`` applies the owner-profile flags only alongside a
        # long name, so a flag-only write must restate the current name; a
        # flag-only document whose owner name cannot be read is refused
        # before the write instead of silently not applying the flags.
        long_name = (
            values.owner
            if values.owner is not None
            else _long_name_from_state(hooks, current_state)
        )
        target_node.setOwner(
            long_name=long_name,
            short_name=values.owner_short,
            is_licensed=is_licensed,
            is_unmessagable=values.is_unmessagable,
        )
        time.sleep(CONFIG_APPLY_DELAY_SECONDS)
    else:
        # Preserve the historical configure write shape for the long/short-name-only
        # path. Besides compatibility with observable call ordering, this avoids
        # changing firmware pacing for existing configure documents.
        if values.owner is not None:
            _begin_direct_writes()
            hooks.cli_print(f"Setting device owner to {values.owner}")
            target_node.setOwner(long_name=values.owner)
            time.sleep(CONFIG_APPLY_DELAY_SECONDS)
        if values.owner_short is not None:
            _begin_direct_writes()
            hooks.cli_print(f"Setting device owner short to {values.owner_short}")
            target_node.setOwner(long_name=None, short_name=values.owner_short)
            time.sleep(CONFIG_APPLY_DELAY_SECONDS)

    if values.location is not None:
        _begin_direct_writes()
        lat, lon, alt = values.location
        if values.altitude_specified:
            hooks.cli_print(f"Fixing altitude at {alt} meters")
        hooks.cli_print(f"Fixing latitude at {lat} degrees")
        hooks.cli_print(f"Fixing longitude at {lon} degrees")
        hooks.cli_print("Setting device position")
        if values.scaled_coordinates is not None:
            # The binary decoder's exact wire-unit integers replace the
            # degree floats, whose rescaling would truncate one wire unit.
            lat, lon = values.scaled_coordinates
        target_node.setFixedPosition(lat, lon, alt)
        time.sleep(CONFIG_APPLY_DELAY_SECONDS)

    if values.canned_messages is not None:
        _begin_direct_writes()
        hooks.cli_print(f"Setting canned message messages to {values.canned_messages}")
        target_node.set_canned_message(values.canned_messages)
        time.sleep(CONFIG_APPLY_DELAY_SECONDS)

    if values.ringtone is not None:
        _begin_direct_writes()
        hooks.cli_print(f"Setting ringtone to {values.ringtone}")
        target_node.set_ringtone(values.ringtone)
        time.sleep(CONFIG_APPLY_DELAY_SECONDS)

    seturl_executed = False
    if values.channel_url is not None:
        _begin_direct_writes()
        if values.channel_url_key is None:
            raise AssertionError("normalized channel URL is missing its source key")
        seturl_executed = _apply_configure_channel_url(
            hooks,
            target_node,
            values.channel_url,
            config_key=values.channel_url_key,
        )

    if direct_writes_started:
        hooks.cli_print("Direct configuration values applied.")
    return seturl_executed


def _apply_settings_transaction(
    hooks: ConfigureHooks,
    target_node: Any,
    *,
    config_sections: dict[str, dict[str, Any]],
    module_config_sections: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Apply validated config sections inside one firmware settings transaction.

    Parameters
    ----------
    hooks : ConfigureHooks
        Traversal, pacing, and reporting hooks.
    target_node : Any
        Node receiving the configuration writes.
    config_sections : dict[str, dict[str, Any]]
        Validated LocalConfig sections.
    module_config_sections : dict[str, dict[str, Any]]
        Validated LocalModuleConfig sections.

    Returns
    -------
    tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]
        Fields that actually applied per group: traversal-skipped fields are
        removed and sections left empty are dropped, so post-apply
        verification confirms written state rather than skipped requests.
    """
    applied_config_sections: dict[str, dict[str, Any]] = {}
    applied_module_config_sections: dict[str, dict[str, Any]] = {}
    hooks.cli_print("Applying configuration transaction (may trigger device reboot)...")
    target_node.beginSettingsTransaction()
    remaining_writes = len(config_sections) + len(module_config_sections)
    commit_attempted = False

    def _apply_sections(
        sections: dict[str, dict[str, Any]],
        protobuf_root: Any,
        label: str,
        applied_out: dict[str, dict[str, Any]],
    ) -> None:
        """Apply one validated section group and pace each device write.

        Parameters
        ----------
        sections : dict[str, dict[str, Any]]
            Validated configuration sections to traverse and write.
        protobuf_root : Any
            Protobuf configuration root mutated by ``traverse_config``.
        label : str
            Human-readable section group used in diagnostics.
        applied_out : dict[str, dict[str, Any]]
            Output group receiving the fields that actually applied.
        """
        nonlocal remaining_writes

        def _applied_fields(prefix: str, values: dict[str, Any]) -> dict[str, Any]:
            """Return requested fields that resolve on the target protobuf.

            Mirrors the traversal's own resolution so fields the traversal
            skipped as unknown are absent from the applied set.
            """
            applied: dict[str, Any] = {}
            for field, value in values.items():
                pref_path = f"{prefix}.{field}" if prefix else field
                if isinstance(value, dict):
                    nested = _applied_fields(pref_path, value)
                    if nested:
                        applied[field] = nested
                elif cli_preference_runtime.resolve_pref(protobuf_root, pref_path):
                    resolved = cli_preference_runtime._resolved_field(
                        protobuf_root,
                        cli_preference_runtime.normalize_pref_name(pref_path),
                    )
                    assert resolved is not None
                    _, _, parent, section_field, leaf = resolved
                    # A repeated scalar can append, deduplicate, clear, or
                    # replace. Compare the resulting list, not the raw token.
                    # A JSON array string also needs a decoded expectation.
                    if (
                        isinstance(leaf, FieldDescriptor)
                        and _is_repeated_field(leaf)
                        and (leaf.message_type is None or isinstance(value, str))
                    ):
                        target = (
                            getattr(parent, section_field.name)
                            if section_field.message_type is not None
                            else parent
                        )
                        applied[field] = _copy_value(getattr(target, leaf.name), leaf)
                    else:
                        applied[field] = value
            return applied

        for section, section_values in sections.items():
            failed_fields: list[str] = []
            applied = hooks.traverse_config(
                section,
                section_values,
                protobuf_root,
                failed_fields=failed_fields,
            )
            if failed_fields:
                logger.warning(
                    "Skipped %d unknown field(s) in %s section %s: %s",
                    len(failed_fields),
                    label,
                    section,
                    ", ".join(repr(field) for field in failed_fields),
                )
            if not applied:
                _terminate_cli(
                    hooks.cli_exit,
                    f"Failed to apply {label} section {section!r} due to structural errors.",
                )
            applied_fields = _applied_fields(
                meshtastic.util.camel_to_snake(section), section_values
            )
            if applied_fields:
                applied_out[section] = applied_fields
            target_node.writeConfig(meshtastic.util.camel_to_snake(section))
            remaining_writes -= 1
            hooks.pace_configure_write(remaining_writes)

    try:
        _apply_sections(
            config_sections,
            target_node.localConfig,
            "config",
            applied_config_sections,
        )
        _apply_sections(
            module_config_sections,
            target_node.moduleConfig,
            "module_config",
            applied_module_config_sections,
        )
        commit_attempted = True
        target_node.commitSettingsTransaction()
    except BaseException:
        _close_failed_settings_transaction(
            target_node,
            commit_attempted=commit_attempted,
            cli_print=hooks.cli_print,
        )
        raise

    time.sleep(CONFIG_COMMIT_SETTLE_SECONDS)
    hooks.cli_print(
        "Configuration transaction committed. Device may reboot to apply changes."
    )
    return applied_config_sections, applied_module_config_sections


def _snake_leaf_paths(prefix: str, values: dict[str, Any]) -> list[str]:
    """Flatten one applied section mapping into dotted snake_case leaf paths."""
    paths: list[str] = []
    for key, value in values.items():
        dotted = f"{prefix}.{meshtastic.util.camel_to_snake(key)}"
        if isinstance(value, dict) and value:
            paths.extend(_snake_leaf_paths(dotted, value))
        else:
            paths.append(dotted)
    return paths


def _availability_changing_configure_fields(
    config_sections: dict[str, dict[str, Any]],
    module_config_sections: dict[str, dict[str, Any]],
) -> tuple[str, ...]:
    """Return applied configure leaf paths whose write makes the node unavailable."""
    paths: list[str] = []
    for sections in (config_sections, module_config_sections):
        for section, values in sections.items():
            paths.extend(
                _snake_leaf_paths(meshtastic.util.camel_to_snake(section), values)
            )
    return tuple(
        path for path in dict.fromkeys(paths) if path in PREFS_WITH_AVAILABILITY_CHANGES
    )


def _channel_url_region_changes_device(
    target_node: Any, channel_url: str | None
) -> bool:
    """Return whether applying the channel URL would change the LoRa region.

    Evaluated against the target's cached LoRa section before any URL write.
    When the section is not loaded the comparison is skipped (no region
    change is claimed), so verification is never skipped on a guess.
    """
    if not channel_url:
        return False
    channel_set = _parse_channel_set(channel_url)
    if channel_set is None or not channel_set.HasField("lora_config"):
        return False
    local_config = getattr(target_node, "localConfig", None)
    has_field = getattr(local_config, "HasField", None)
    if local_config is None or not callable(has_field) or not has_field("lora"):
        return False
    return bool(channel_set.lora_config.region != local_config.lora.region)


def _channel_url_region_write_strands_transaction(
    target_node: Any,
    channel_url: str | None,
    *,
    effective_local_config: Any | None = None,
) -> bool:
    """Return whether a region-writing URL could strand a settings transaction.

    Applying a channel URL whose LoRa region differs from the device's
    cached region can reconfigure the radio and interrupt the transport
    before a following settings transaction is sent, leaving the document
    partially applied. When the URL carries a LoRa section but the cached
    region cannot be established, safety cannot be proven either, so the
    combination is treated as unsafe (fail closed). A URL whose region
    equals the cached device region does not reconfigure the radio and may
    safely precede the transaction.

    The comparison reads the device cache. A caller holding a snapshot with
    earlier staged assignments from the same invocation passes them through
    *effective_local_config* so the comparison sees the region the device
    would carry once those assignments are applied.
    """
    if not channel_url:
        return False
    channel_set = _parse_channel_set(channel_url)
    if channel_set is None or not channel_set.HasField("lora_config"):
        return False
    local_config = (
        effective_local_config
        if effective_local_config is not None
        else getattr(target_node, "localConfig", None)
    )
    has_field = getattr(local_config, "HasField", None)
    if local_config is None or not callable(has_field) or not has_field("lora"):
        return True
    return bool(channel_set.lora_config.region != local_config.lora.region)


def _refuse_mixed_region_url_writes(
    hooks: ConfigureHooks,
    target_node: Any,
    channel_url: str | None,
    *,
    effective_local_config: Any | None = None,
) -> None:
    """Refuse a region-writing channel URL combined with settings writes.

    setURL may reconfigure the active radio and interrupt the transport
    before a settings transaction is sent, leaving the URL written and the
    other requested values unsent; moving the transaction earlier is not
    safe either, because setURL can overwrite fields the transaction just
    committed. Both the apply and the dry-run paths call this before any
    section loading or output so a mixed document is refused before it can
    be partially applied or reported as applicable. The same predicate and
    message serve both paths, and the refusal statement is true for a dry
    run: no configuration writes were sent.
    """
    if _channel_url_region_write_strands_transaction(
        target_node, channel_url, effective_local_config=effective_local_config
    ):
        _terminate_cli(hooks.cli_exit, _MIXED_REGION_URL_REFUSAL_MESSAGE)


def _report_configure_result(
    hooks: ConfigureHooks,
    interface: MeshInterface,
    *,
    destination: str,
    is_local_target: bool,
    settings_transaction_started: bool,
    seturl_executed: bool,
    channel_url: str | None,
    config_sections: dict[str, dict[str, Any]],
    module_config_sections: dict[str, dict[str, Any]],
    channel_url_region_change: bool = False,
) -> None:
    """Report post-apply reconnect/verification status for one configure run.

    A local transaction verifies fresh values and fails on mismatches. If a
    region write interrupts reconnect or reload, report an unverified send.
    Other verification failures terminate with a nonzero exit. Remote targets
    and non-transaction paths keep their historical informational output.

    Parameters
    ----------
    hooks : ConfigureHooks
        Reconnect-verification and output hooks.
    interface : MeshInterface
        Connected interface whose post-apply state is observed.
    destination : str
        Configured node destination.
    is_local_target : bool
        Whether *destination* resolves to the directly connected node.
    settings_transaction_started : bool
        Whether the settings transaction ran and therefore may have triggered a reboot.
    seturl_executed : bool
        Whether direct writes actually wrote a channel URL.
    channel_url : str | None
        Normalized requested channel URL for verification.
    config_sections : dict[str, dict[str, Any]]
        LocalConfig fields that actually applied to the device.
    module_config_sections : dict[str, dict[str, Any]]
        LocalModuleConfig fields that actually applied to the device.
    channel_url_region_change : bool
        Whether the configured channel URL embeds a LoRa region different
        from the device's cached region before applying it, including UNSET.
        The write can interrupt availability but does not waive comparison.
    """
    if settings_transaction_started:
        if is_local_target:
            reconnect_result = hooks.post_configure_reconnect_and_verify(
                interface,
                timeout=CONFIG_RECONNECT_WAIT_SECONDS,
                node_dest=destination,
                verify_channel_url=channel_url,
                verify_config_fields=config_sections or None,
                verify_module_config_fields=module_config_sections or None,
            )
            if reconnect_result == ConfigureReconnectResult.VERIFIED:
                hooks.cli_print(_configure_reconnect_message(reconnect_result))
                return
            availability_fields = _availability_changing_configure_fields(
                config_sections, module_config_sections
            )
            if channel_url_region_change and "lora.region" not in availability_fields:
                availability_fields = (
                    *availability_fields,
                    "lora.region (channel URL)",
                )
            if availability_fields and reconnect_result in (
                ConfigureReconnectResult.RECONNECT_FAILED,
                ConfigureReconnectResult.CONFIG_RELOAD_FAILED,
            ):
                hooks.cli_print(
                    "Region write may interrupt node availability ("
                    f"{', '.join(availability_fields)}); post-commit verification was "
                    "unavailable. Requested changes were sent, not verified."
                )
                return
            _terminate_cli(
                hooks.cli_exit,
                _configure_failure_message(reconnect_result),
            )
        hooks.cli_print(
            "Post-reconnect verification skipped for remote target. Local transport "
            "state does not confirm remote node reload status."
        )
        return

    if seturl_executed:
        hooks.cli_print(
            "Configuration applied. Channel URL updates may still trigger reconnect/reboot."
        )
    else:
        hooks.cli_print("Configuration applied (no reboot expected).")


def _prepare_configure_execution(
    hooks: ConfigureHooks,
    interface: MeshInterface,
    args: Any,
) -> _ConfigureExecutionPlan:
    """Build and validate a configure plan before resolving the target node.

    Parameters
    ----------
    hooks : ConfigureHooks
        Entrypoint-owned compatibility and reporting seams.
    interface : MeshInterface
        Connected interface used only for local-destination classification.
    args : Any
        Parsed CLI arguments containing ``configure`` and destination values.

    Returns
    -------
    _ConfigureExecutionPlan
        Immutable normalized plan that is safe to execute against a target node.
    """
    if len(args.configure) != 1:
        _terminate_cli(
            hooks.cli_exit,
            "ERROR: --configure/--import-config may be specified only once per invocation.",
        )

    prepared = _load_and_validate_configure_document(hooks, args.configure[0])
    has_config_writes = bool(
        prepared.config_sections or prepared.module_config_sections
    )
    is_local_target = hooks.is_local_destination(interface, args.dest)
    if (
        prepared.direct_values.channel_url is not None
        and has_config_writes
        and not is_local_target
    ):
        _terminate_cli(
            hooks.cli_exit,
            "ERROR: Combining channel_url with additional configuration writes "
            "is not supported for remote nodes. Apply channel_url and "
            "configuration in separate operations.",
        )

    return _ConfigureExecutionPlan(
        prepared=prepared,
        destination=args.dest,
        is_local_target=is_local_target,
        has_config_writes=has_config_writes,
    )


def _section_readiness_exit(hooks: ConfigureHooks) -> Callable[[str], NoReturn]:
    """Build the fail-closed abort seam for section-acquisition timeouts.

    Parameters
    ----------
    hooks : ConfigureHooks
        Entrypoint-owned compatibility and reporting seams.

    Returns
    -------
    Callable[[str], NoReturn]
        Abort callable forwarding the readiness message through the caller's
        exit seam; injected seams that return still fail closed.
    """

    def _exit(message: str) -> NoReturn:
        _terminate_cli(hooks.cli_exit, message)

    return _exit


def _requested_configure_section_fields(
    target_node: Any,
    prepared: _PreparedConfigureDocument,
) -> list[tuple[Any, FieldDescriptor]]:
    """Collect the config sections a configure document needs from the device.

    Parameters
    ----------
    target_node : Any
        Node whose cached configuration wrappers own the section fields.
    prepared : _PreparedConfigureDocument
        Validated document whose section keys name the wanted sections.

    Returns
    -------
    list[tuple[Any, FieldDescriptor]]
        Deduplicated ``(config_root, section_field)`` pairs in apply order.
        Unknown section names and scalar top-level fields are skipped;
        traversal validation reports them.
    """
    groups = (
        (target_node.localConfig, prepared.config_sections),
        (target_node.moduleConfig, prepared.module_config_sections),
    )
    section_fields: list[tuple[Any, FieldDescriptor]] = []
    seen: set[tuple[str, str]] = set()
    for root, sections in groups:
        for section in sections:
            field_name = meshtastic.util.camel_to_snake(section)
            field = root.DESCRIPTOR.fields_by_name.get(field_name)
            if field is None or field.message_type is None:
                # Unknown names and scalar top-level fields (e.g. version) are
                # not loadable sections; traversal validation reports them.
                continue
            section_key = (root.DESCRIPTOR.full_name, field.name)
            if section_key in seen:
                continue
            seen.add(section_key)
            section_fields.append((root, field))
    return section_fields


def _execute_configure_plan(
    hooks: ConfigureHooks,
    interface: MeshInterface,
    target_node: Any,
    plan: _ConfigureExecutionPlan,
) -> _ConfigureCommandResult:
    """Execute one validated configure plan against the resolved target node.

    Parameters
    ----------
    hooks : ConfigureHooks
        Entrypoint-owned compatibility and reporting seams.
    interface : MeshInterface
        Connected interface used by stability and reconnect verification.
    target_node : Any
        Node selected for direct writes and settings transactions.
    plan : _ConfigureExecutionPlan
        Immutable plan prepared before device access.

    Returns
    -------
    _ConfigureCommandResult
        Named lifecycle flags describing requests sent by the execution.
    """
    prepared = plan.prepared
    if plan.has_config_writes:
        # Refuse the mixed document before any write or section read instead
        # of partially applying it.
        _refuse_mixed_region_url_writes(
            hooks, target_node, prepared.direct_values.channel_url
        )
        ensure_config_sections_loaded(
            target_node,
            _requested_configure_section_fields(target_node, prepared),
            cli_exit=_section_readiness_exit(hooks),
        )
        _preflight_configure_sections(
            hooks,
            target_node,
            config_sections=prepared.config_sections,
            module_config_sections=prepared.module_config_sections,
        )

    # Snapshot the URL region comparison before any URL write mutates the cache.
    channel_url_region_change = _channel_url_region_changes_device(
        target_node, prepared.direct_values.channel_url
    )
    seturl_executed = _apply_direct_configuration(hooks, target_node, prepared)
    if seturl_executed and plan.has_config_writes and plan.is_local_target:
        if not hooks.post_seturl_stability_check(
            interface, timeout=SETURL_STABILITY_TIMEOUT_SECONDS
        ):
            _terminate_cli(
                hooks.cli_exit,
                "ERROR: channel_url applied, but transport did not stabilize for "
                "additional configuration writes; aborting before the configuration "
                "transaction.",
            )

    applied_config_sections: dict[str, dict[str, Any]] = {}
    applied_module_config_sections: dict[str, dict[str, Any]] = {}
    if plan.has_config_writes:
        applied_config_sections, applied_module_config_sections = (
            _apply_settings_transaction(
                hooks,
                target_node,
                config_sections=prepared.config_sections,
                module_config_sections=prepared.module_config_sections,
            )
        )

    _report_configure_result(
        hooks,
        interface,
        destination=plan.destination,
        is_local_target=plan.is_local_target,
        settings_transaction_started=plan.has_config_writes,
        seturl_executed=seturl_executed,
        channel_url=prepared.direct_values.channel_url,
        config_sections=applied_config_sections,
        module_config_sections=applied_module_config_sections,
        channel_url_region_change=channel_url_region_change,
    )
    return _ConfigureCommandResult(
        settings_transaction_started=plan.has_config_writes,
        local_channel_url_applied=seturl_executed and plan.is_local_target,
        request_sent=(
            prepared.direct_values.has_non_url_writes
            or seturl_executed
            or plan.has_config_writes
        ),
    )


def _handle_configure_command(
    hooks: ConfigureHooks,
    interface: MeshInterface,
    args: Any,
    get_node_kwargs: dict[str, Any],
) -> _ConfigureCommandResult:
    """Prepare and execute one YAML configuration document.

    Parameters
    ----------
    hooks : ConfigureHooks
        Entrypoint-owned compatibility and reporting seams.
    interface : MeshInterface
        Connected interface used to resolve the target node.
    args : Any
        Parsed CLI arguments containing ``configure`` and destination values.
    get_node_kwargs : dict[str, Any]
        Historical keyword arguments forwarded to ``MeshInterface.getNode``.

    Returns
    -------
    _ConfigureCommandResult
        Named lifecycle flags describing whether a settings transaction ran and whether
        a local channel URL write was actually performed.
    """
    plan = _prepare_configure_execution(hooks, interface, args)
    target_node = interface.getNode(plan.destination, False, **get_node_kwargs)
    return _execute_configure_plan(hooks, interface, target_node, plan)


_PREVIEW_ABSENT = object()


def _preview_or_not_set(value: Any) -> str:
    """Render one optional direct-write value with the shared absent wording."""
    if value is None:
        return PREVIEW_CURRENT_NOT_SET
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _flatten_section_leaf_paths(values: dict[str, Any]) -> list[str]:
    """Flatten one validated section mapping into canonical dotted leaf paths.

    Keys are snake-cased the same way ``traverse_config`` resolves them. Empty
    nested mappings assign nothing and therefore produce no leaf path.

    Parameters
    ----------
    values : dict[str, Any]
        Validated section payload requested by the configure document.

    Returns
    -------
    list[str]
        Dotted leaf paths relative to the section name, in request order.
    """
    paths: list[str] = []

    def _visit(prefix: str, mapping: dict[str, Any]) -> None:
        for key, value in mapping.items():
            snake_key = meshtastic.util.camel_to_snake(key)
            path = f"{prefix}.{snake_key}" if prefix else snake_key
            if isinstance(value, dict):
                if value:
                    _visit(path, value)
                continue
            paths.append(path)

    _visit("", values)
    return paths


def _read_preview_leaf(root: Any, parts: list[str]) -> tuple[Any, Any]:
    """Read one protobuf leaf path for preview rendering.

    Parameters
    ----------
    root : Any
        Protobuf configuration root message to read.
    parts : list[str]
        Canonical snake_case field path components.

    Returns
    -------
    tuple[Any, Any]
        ``(field descriptor, value)`` for the requested leaf. Repeated fields
        read back as plain lists. The value is the ``_PREVIEW_ABSENT`` sentinel
        when a message-typed field on the path is not present. Unknown field
        names return ``(None, _PREVIEW_ABSENT)`` because traversal skips them
        without assigning anything.
    """
    message = root
    for index, part in enumerate(parts):
        field = message.DESCRIPTOR.fields_by_name.get(part)
        if field is None:
            return None, _PREVIEW_ABSENT
        is_repeated = _is_repeated_field(field)
        if (
            field.message_type is not None
            and not is_repeated
            and not message.HasField(part)
        ):
            return field, _PREVIEW_ABSENT
        value = getattr(message, part)
        if index == len(parts) - 1:
            return field, list(value) if is_repeated else value
        message = value
    raise AssertionError("unreachable leaf read")


def _render_preview_side(pref_name: str, field: Any, value: Any) -> str:
    """Render one preview read-back, honoring the shared absent wording."""
    if value is _PREVIEW_ABSENT:
        return PREVIEW_CURRENT_NOT_SET
    return render_preview_value(pref_name, field, value)


def _preview_direct_configuration(
    hooks: ConfigureHooks,
    target_node: Any,
    prepared: _PreparedConfigureDocument,
) -> None:
    """Print the direct writes a real configure apply would send.

    Mirrors :func:`_apply_direct_configuration` ordering and value rendering
    without any device write, pacing sleep, or applied-confirmation output.
    Owner-flag documents resolve the merged owner write read-only, preserving
    the apply path's refusal when current owner state is unavailable. Channel
    URLs are never rendered; only the redacted placeholder may be printed.
    """
    values = prepared.direct_values

    owner_flags_requested = (
        values.is_licensed is not None or values.is_unmessagable is not None
    )
    if owner_flags_requested:
        needs_current_state = values.is_licensed is None or values.owner is None
        current_state = (
            _current_owner_state(hooks, target_node, purpose="owner profile")
            if needs_current_state
            else None
        )
        is_licensed = (
            values.is_licensed
            if values.is_licensed is not None
            else _licensed_from_state(hooks, current_state)
        )
        # ``Node.setOwner`` applies the owner-profile flags only alongside a
        # long name, so the preview shows the same merged write (and refusal)
        # the apply path would produce.
        long_name = (
            values.owner
            if values.owner is not None
            else _long_name_from_state(hooks, current_state)
        )
        hooks.cli_print(
            "Would set owner profile "
            f"(long_name: {long_name}, "
            f"short_name: {_preview_or_not_set(values.owner_short)}, "
            f"is_licensed: {'true' if is_licensed else 'false'}, "
            f"is_unmessagable: {_preview_or_not_set(values.is_unmessagable)})"
        )
    else:
        if values.owner is not None:
            hooks.cli_print(f"Would set device owner to {values.owner}")
        if values.owner_short is not None:
            hooks.cli_print(f"Would set device owner short to {values.owner_short}")

    if values.location is not None:
        lat, lon, alt = values.location
        if values.altitude_specified:
            hooks.cli_print(f"Would fix altitude at {alt} meters")
        else:
            # The apply path sends this same zero altitude for a
            # two-coordinate document, so the preview shows it labeled as
            # the implicit default instead of hiding it.
            hooks.cli_print(f"Would fix altitude at {alt} meters (implicit default)")
        hooks.cli_print(f"Would fix latitude at {lat} degrees")
        hooks.cli_print(f"Would fix longitude at {lon} degrees")
        hooks.cli_print("Would set device position")

    if values.canned_messages is not None:
        hooks.cli_print(
            f"Would set canned message messages to {values.canned_messages}"
        )
    if values.ringtone is not None:
        hooks.cli_print(f"Would set ringtone to {values.ringtone}")

    if values.channel_url is not None:
        requested_channel_url = values.channel_url.strip()
        if hooks.channel_url_matches_current_device_state(
            target_node, requested_channel_url
        ):
            hooks.cli_print("Channel url already matches device state; skipping apply.")
        else:
            hooks.cli_print("Would set channel url to <redacted>")


def _preview_section_operations(
    hooks: ConfigureHooks,
    *,
    preview_roots: dict[str, Any],
    current_values: ConfigSnapshotCopies,
    config_sections: dict[str, dict[str, Any]],
    module_config_sections: dict[str, dict[str, Any]],
) -> None:
    """Print each section leaf assignment a real configure apply would traverse.

    Parameters
    ----------
    hooks : ConfigureHooks
        Reporting hooks used for preview output.
    preview_roots : dict[str, Any]
        Mutated candidate copies returned by
        :func:`_validate_sections_against_roots`, holding the previewed state.
    current_values : ConfigSnapshotCopies
        Captured observation whose messages provide the honest current values.
    config_sections : dict[str, dict[str, Any]]
        Validated LocalConfig sections in apply order.
    module_config_sections : dict[str, dict[str, Any]]
        Validated LocalModuleConfig sections in apply order.
    """
    groups = (
        ("config", current_values.local_config, config_sections),
        ("module_config", current_values.module_config, module_config_sections),
    )
    for root_key, current_root, sections in groups:
        preview_root = preview_roots.get(root_key)
        if not sections or preview_root is None:
            continue
        for section, section_values in sections.items():
            section_name = meshtastic.util.camel_to_snake(section)
            for leaf_path in _flatten_section_leaf_paths(section_values):
                pref_name = f"{section_name}.{leaf_path}"
                parts = pref_name.split(".")
                result_field, result_value = _read_preview_leaf(preview_root, parts)
                if result_field is None:
                    # Traversal skips unknown fields without assigning anything.
                    continue
                current_field, current_value = _read_preview_leaf(current_root, parts)
                rendered_result = _render_preview_side(
                    pref_name, result_field, result_value
                )
                rendered_current = _render_preview_side(
                    pref_name, current_field, current_value
                )
                hooks.cli_print(
                    f"Would set {pref_name} = {rendered_result} "
                    f"(current: {rendered_current})"
                )


def _preview_transaction_operations(
    hooks: ConfigureHooks,
    *,
    config_sections: dict[str, dict[str, Any]],
    module_config_sections: dict[str, dict[str, Any]],
) -> None:
    """Print the settings-transaction lifecycle a real apply would run."""
    hooks.cli_print("Would begin settings transaction")
    for section in config_sections:
        hooks.cli_print(
            "Would write config section "
            f"{meshtastic.util.camel_to_snake(section)} to device"
        )
    for section in module_config_sections:
        hooks.cli_print(
            "Would write config section "
            f"{meshtastic.util.camel_to_snake(section)} to device"
        )
    hooks.cli_print("Would commit settings transaction")


def _preview_configure_command(
    hooks: ConfigureHooks,
    interface: MeshInterface,
    args: Any,
    get_node_kwargs: dict[str, Any],
    snapshot: ConfigSnapshotCopies | None = None,
) -> None:
    """Preview one ``--configure`` document without writing to the device.

    Runs the same decoding, normalization, and structural validation as a real
    apply, then prints every operation that would have been sent. Missing
    config sections are requested from the device and waited on exactly like
    an apply so validation and current-value rendering never see protobuf
    defaults for sections the device will deliver. Otherwise the device is
    only read: target-node lookup, owner-state resolution, and channel-URL
    comparison. No writes, transactions, ACK waits, or stability sleeps run.

    Parameters
    ----------
    hooks : ConfigureHooks
        Entrypoint-owned compatibility and reporting seams.
    interface : MeshInterface
        Connected interface used to resolve the target node.
    args : Any
        Parsed CLI arguments containing ``configure`` and destination values.
    get_node_kwargs : dict[str, Any]
        Historical keyword arguments forwarded to ``MeshInterface.getNode``.
    snapshot : ConfigSnapshotCopies | None
        Preview copies produced by an earlier ``--set`` preview in the same
        invocation, or ``None`` to snapshot the target node's cached state.
        Section assignments validate against this previewed state so a
        combined ``--set``/``--configure`` dry run stays in execution order.
        Newly received sections are absorbed into staged copies without ever
        replacing their staged assignments.
    """
    plan = _prepare_configure_execution(hooks, interface, args)
    target_node = interface.getNode(plan.destination, False, **get_node_kwargs)
    prepared = plan.prepared

    if plan.has_config_writes:
        # The dry run reports the plan the device would receive, so a mixed
        # region document is refused here exactly as the apply path refuses
        # it: before section loading and before any output. A snapshot from
        # an earlier --set preview carries that operation's staged
        # assignments, and the region comparison reads them the way the
        # apply path would see the device after the real --set writes.
        _refuse_mixed_region_url_writes(
            hooks,
            target_node,
            prepared.direct_values.channel_url,
            effective_local_config=(
                None if snapshot is None else snapshot.local_config
            ),
        )
        ensure_config_sections_loaded(
            target_node,
            _requested_configure_section_fields(target_node, prepared),
            cli_exit=_section_readiness_exit(hooks),
        )

    before = ConfigSnapshotCopies.from_node(target_node)
    if snapshot is None:
        snapshot = before
    else:
        snapshot.absorb_missing_sections(target_node)

    # Validate the complete batch against the preview state before reporting
    # any operation, matching the preflight a real apply runs before its writes.
    preview_roots = _validate_sections_against_roots(
        hooks,
        (
            ("config", snapshot.local_config, prepared.config_sections),
            ("module_config", snapshot.module_config, prepared.module_config_sections),
        ),
    )

    # The header only prints once validation has succeeded, mirroring the set
    # preview: a failing document reports its error without a preview header.
    hooks.cli_print(CONFIGURE_PREVIEW_HEADER)
    _preview_direct_configuration(hooks, target_node, prepared)
    _preview_section_operations(
        hooks,
        preview_roots=preview_roots,
        current_values=before,
        config_sections=prepared.config_sections,
        module_config_sections=prepared.module_config_sections,
    )
    if plan.has_config_writes:
        _preview_transaction_operations(
            hooks,
            config_sections=prepared.config_sections,
            module_config_sections=prepared.module_config_sections,
        )


def _handle_configure_actions(
    context: CliContext,
    hooks: ConfigureActionHooks,
) -> None:
    """Execute ``--set``, ``--configure``, and ``--export-config`` actions.

    When the invocation requests ``--dry-run``, connected preview seams run
    instead of the mutating handlers: ``--set`` produces the chained preview
    snapshot, ``--configure`` previews against it, and the shared no-changes
    summary prints once. Nothing waits for ACKs and no device state changes.

    Parameters
    ----------
    context : CliContext
        Connected invocation state and accumulated lifecycle outcome.
    hooks : ConfigureActionHooks
        Entrypoint-owned compatibility seams for preference/config handlers.
    """
    args = context.args
    outcome = context.outcome

    if preview_requested(args):
        snapshot = None
        if args.set:
            outcome.close_now = True
            if hooks.preview_set_command is None:
                _terminate_cli(
                    hooks.cli_exit,
                    "ERROR: --dry-run preview for --set is not available in this "
                    "invocation.",
                )
            snapshot = hooks.preview_set_command(
                context.interface, args, context.get_node_kwargs
            )
        if args.configure:
            outcome.close_now = True
            if hooks.preview_configure_command is None:
                _terminate_cli(
                    hooks.cli_exit,
                    "ERROR: --dry-run preview for --configure is not available in "
                    "this invocation.",
                )
            hooks.preview_configure_command(
                context.interface, args, context.get_node_kwargs, snapshot
            )
        # Forced so a quiet preview still reports its outcome instead of exiting
        # 0 with silence, which would be indistinguishable from an apply.
        hooks.cli_print(PREVIEW_NO_CHANGES_MESSAGE, force=True)
        return

    if args.set:
        outcome.close_now = True
        outcome.wait_for_ack_nak = True
        hooks.handle_set_command(context.interface, args, context.get_node_kwargs)

    if args.configure:
        prior_wait_for_ack_nak = outcome.wait_for_ack_nak
        outcome.close_now = True
        outcome.wait_for_ack_nak = True
        configure_result = hooks.handle_configure_command(
            context.interface,
            args,
            context.get_node_kwargs,
        )
        settings_transaction_started, local_channel_url_applied = configure_result
        if settings_transaction_started or local_channel_url_applied:
            outcome.wait_for_ack_nak = False
            outcome.skip_ack_wait = True
        elif isinstance(configure_result, _ConfigureCommandResult):
            outcome.wait_for_ack_nak = (
                prior_wait_for_ack_nak or configure_result.request_sent
            )

    if not args.export_config:
        return

    outcome.close_now = True
    if not hooks.is_local_destination(context.interface, args.dest):
        hooks.cli_print("Exporting configuration of remote nodes is not supported.")
        outcome.stop_processing = True
        return

    export_format = _config_io._resolve_export_format(  # noqa: SLF001
        getattr(args, "export_format", "auto"), args.export_config
    )
    if export_format == "binary":
        _config_io._write_binary_profile(  # noqa: SLF001
            args.export_config,
            lambda: hooks.export_profile(context.interface),
            hooks.cli_exit,
            hooks.cli_print,
        )
        return

    config_text = hooks.export_config(context.interface)
    if args.export_config == "-":
        print(config_text)
        return

    _config_io._write_export_file(  # noqa: SLF001
        args.export_config, config_text, hooks.cli_exit
    )
    hooks.cli_print(f"Exported configuration to {args.export_config}")
