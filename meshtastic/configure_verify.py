"""Post-configure value-aware verification helpers."""

from __future__ import annotations

import base64
import dataclasses
import enum
import logging
import math
import threading
import time
from collections.abc import Callable
from typing import Any, Literal, cast

from google.protobuf.json_format import ParseDict, ParseError
from google.protobuf.message import Message

import meshtastic.util
from meshtastic import _descriptor
from meshtastic._core_constants import DECODE_ERROR_KEY
from meshtastic._deadline import _current_deadline, _remaining_timeout
from meshtastic._pref_conversion import _convert_pref_value
from meshtastic.mesh_interface import MeshInterface
from meshtastic.mesh_interface_runtime.request_wait import DECODE_FAILED_PREFIX
from meshtastic.node_runtime.admin_wait import (
    WAIT_ATTR_NAK,
    _extract_request_id_from_sent_packet,
    _send_admin_with_ack_scope,
)
from meshtastic.node_runtime.settings_runtime.message import (  # pylint: disable=no-name-in-module
    _NodeSettingsMessageBuilder,
)
from meshtastic.protobuf import admin_pb2, apponly_pb2, channel_pb2, config_pb2

# Firmware: src/mesh/Default.h default_neighbor_info_broadcast_secs.
_NEIGHBOR_INFO_EFFECTIVE_DEFAULT_SECS = 21600
_LORA_DEFAULT_CODING_RATE = 5

# A post-reload config burst streams sections over several frames while
# waitForConfig can already complete on bootstrap identity state. Cap the
# extra drain wait so a genuinely absent section still fails closed promptly.
_RELOAD_SECTION_DRAIN_MAX_SECONDS = 3.0
_RELOAD_SECTION_DRAIN_POLL_SECONDS = 0.05


def _lora_dormant_fields(
    proto_message: Any,
) -> tuple[Literal["bandwidth", "spread_factor", "modem_preset"], ...]:
    """Return modem fields that do not affect the selected LoRa mode."""
    if not isinstance(proto_message, config_pb2.Config.LoRaConfig):
        return ()
    return (
        ("bandwidth", "spread_factor")
        if proto_message.use_preset
        else ("modem_preset",)
    )


def _lora_default_coding_rate_equivalence(
    proto_message: Any, field_name: str, requested: Any, actual: Any
) -> bool:
    """Accept a preset's zero/default coding rate while preserving higher overrides."""
    return (
        isinstance(proto_message, config_pb2.Config.LoRaConfig)
        and proto_message.use_preset
        and field_name == "coding_rate"
        and isinstance(requested, int)
        and not isinstance(requested, bool)
        and requested in (0, _LORA_DEFAULT_CODING_RATE)
        and actual in (0, _LORA_DEFAULT_CODING_RATE)
    )


def _neighbor_info_effective_default_equivalence(
    section_path: str, field_name: str, requested: Any, actual: Any
) -> bool:
    """Treat NeighborInfo ``update_interval`` 0 as the firmware effective default.

    The firmware resolves a zero ``neighbor_info.update_interval`` to
    ``default_neighbor_info_broadcast_secs``, so a profile storing 0 and a
    device reporting that default hold the same effective setting, and vice
    versa. Schema drift that removes or renames the leaf is reported as an
    ordinary mismatch before this predicate is consulted.

    Parameters
    ----------
    section_path : str
        Configure-document section path containing the compared field.
    field_name : str
        Normalized protobuf field name being compared.
    requested : Any
        Value requested by the configure document.
    actual : Any
        Value read back from the device.

    Returns
    -------
    bool
        ``True`` only for the NeighborInfo effective-default equivalence.
    """
    if (
        field_name != "update_interval"
        # Section paths keep the document's original casing (snake or camel).
        or meshtastic.util.camel_to_snake(section_path) != "neighbor_info"
    ):
        return False
    requested_is_int = isinstance(requested, int) and not isinstance(requested, bool)
    actual_is_int = isinstance(actual, int) and not isinstance(actual, bool)
    return (
        requested_is_int
        and actual_is_int
        and requested in (0, _NEIGHBOR_INFO_EFFECTIVE_DEFAULT_SECS)
        and actual in (0, _NEIGHBOR_INFO_EFFECTIVE_DEFAULT_SECS)
    )


logger = logging.getLogger(__name__)


class ConfigureReconnectResult(enum.Enum):
    """Outcome of local reconnect/config reload verification after configure."""

    RECONNECT_FAILED = "reconnect_failed"
    CONFIG_RELOAD_FAILED = "config_reload_failed"
    VERIFICATION_INCOMPLETE = "verification_incomplete"
    VERIFIED = "verified"


class LocalApplyStatus(enum.Enum):
    """Outcome of fresh value-aware verification of a local config apply."""

    VERIFIED = "verified"
    MISMATCH = "mismatch"
    RELOAD_FAILED = "reload_failed"


@dataclasses.dataclass(frozen=True)
class LocalApplyVerification:
    """Result of one :func:`verify_local_config_apply` operation.

    Attributes
    ----------
    status : LocalApplyStatus
        Overall outcome of the operation.
    mismatched_fields : tuple[str, ...]
        Dotted paths of requested fields whose fresh device value differs
        from the requested value (field names in snake_case, section prefix
        as requested). Retained for ``RELOAD_FAILED`` when another section
        is unavailable, so callers can distinguish unknown from rejected.
    missing_sections : tuple[str, ...]
        Requested section names that were not freshly repopulated within
        the operation budget. Populated only for ``RELOAD_FAILED``.
    """

    status: LocalApplyStatus
    mismatched_fields: tuple[str, ...] = ()
    missing_sections: tuple[str, ...] = ()


# Historical private helper name re-exported for the CLI facade.
_is_repeated_field = _descriptor._is_repeated_field


# Never equal to any device value, so a refused element always verifies as a
# mismatch even when its raw form would compare equal to the stored number.
_REFUSED_ELEMENT = object()


def _coerce_element(field_desc: Any, element: Any) -> Any:
    # Enum fields: convert enum name to enum number
    if field_desc.enum_type is not None and isinstance(element, str):
        enum_val = field_desc.enum_type.values_by_name.get(element)
        if enum_val is not None:
            return enum_val.number
        logger.debug(
            "Unknown enum name %r for repeated element in field; treating as mismatch.",
            element,
        )
        return element
    # Everything else decodes through the one shared preference conversion so
    # verification agrees with the write side; a refused value is a mismatch.
    converted, value, refusal = _convert_pref_value(field_desc, element)
    if not converted:
        logger.debug(
            "Refused value %r for repeated element (%s refusal); treating as mismatch.",
            element,
            refusal.reason.value if refusal is not None else "unknown",
        )
        return _REFUSED_ELEMENT
    return value


def _is_string_field(field_desc: Any) -> bool:
    field_type = getattr(field_desc, "type", None)
    type_string = getattr(field_desc, "TYPE_STRING", None)
    return (
        field_type is not None and type_string is not None and field_type == type_string
    )


def _verify_parsed_message_fields(
    requested: dict[str, Any], expected: Message, actual: Message, field_path: str
) -> list[str]:
    """Compare only requested fields using values decoded by ParseDict."""
    fields = expected.DESCRIPTOR.fields_by_name
    json_fields = {field.json_name: field for field in fields.values()}
    mismatches: list[str] = []
    for key, raw in requested.items():
        field = fields.get(key) or json_fields.get(key)
        if field is None:
            mismatches.append(f"{field_path}.{key}")
            continue
        path = f"{field_path}.{field.name}"
        wanted = getattr(expected, field.name)
        observed = getattr(actual, field.name)
        if isinstance(raw, dict) and isinstance(wanted, Message):
            mismatches.extend(
                _verify_parsed_message_fields(raw, wanted, observed, path)
            )
        elif wanted != observed:
            mismatches.append(path)
    return mismatches


def _verify_repeated_message_elements(
    yaml_elements: list[Any],
    device_elements: list[Any],
    field_path: str,
) -> list[str]:
    """Verify ordered elements using the writer's protobuf JSON conversion.

    Configure documents carry mappings that the writer passes to ParseDict;
    local --set verification may instead carry detached protobuf messages.
    Ordinary scalar preference conversion does not apply to these elements.
    """
    if len(yaml_elements) != len(device_elements):
        return [field_path]
    mismatches: list[str] = []
    for index, (yaml_element, device_message) in enumerate(
        zip(yaml_elements, device_elements, strict=True)
    ):
        path = f"{field_path}[{index}]"
        if isinstance(yaml_element, Message):
            if yaml_element != device_message:
                mismatches.append(path)
        elif isinstance(yaml_element, dict) and isinstance(device_message, Message):
            expected = type(device_message)()
            try:
                ParseDict(yaml_element, expected)
            except ParseError:
                mismatches.append(path)
                continue
            mismatches.extend(
                _verify_parsed_message_fields(
                    yaml_element, expected, device_message, path
                )
            )
        else:
            mismatches.append(path)
    return mismatches


def _verify_requested_fields(
    yaml_dict: dict[str, Any],
    proto_message: Any,
    section_path: str,
) -> list[str]:
    """Compare YAML-requested field values against a protobuf message.

    Recursively walks *yaml_dict*, converting each camelCase key to
    snake_case and looking up the corresponding field on *proto_message*.
    For leaf values, enum strings are resolved to their numeric form and
    every other raw value decodes through the shared descriptor-aware
    preference conversion, so verification agrees with the write side.
    Repeated fields are compared as lists; non-repeated fields that
    receive a list use only the first element. Repeated message fields
    are compared field-by-field per element.

    Parameters
    ----------
    yaml_dict : dict[str, Any]
        Mapping of camelCase field names to the YAML-requested values.
    proto_message : Any
        Protocol buffer message whose current field values are the
        source of truth for comparison.
    section_path : str
        Dot-separated path prefix used in mismatch reports (e.g.
        ``"Config.lora"``).

    Returns
    -------
    list[str]
        Dot-separated paths of fields whose requested value does not
        match the protobuf value.  Empty list means all fields match.
    """
    mismatches: list[str] = []
    for key, yaml_value in yaml_dict.items():
        snake_key = meshtastic.util.camel_to_snake(key)
        field_desc = proto_message.DESCRIPTOR.fields_by_name.get(snake_key)
        if field_desc is None:
            mismatches.append(f"{section_path}.{key}")
            continue
        if isinstance(yaml_value, dict):
            sub_msg = getattr(proto_message, snake_key)
            if not hasattr(sub_msg, "DESCRIPTOR"):
                mismatches.append(
                    f"{section_path}.{snake_key}: expected scalar but got mapping"
                )
                continue
            mismatches.extend(
                _verify_requested_fields(
                    yaml_value, sub_msg, f"{section_path}.{snake_key}"
                )
            )
        else:
            actual = getattr(proto_message, snake_key)
            if _is_repeated_field(field_desc):
                yaml_list = (
                    yaml_value
                    if isinstance(yaml_value, (list, tuple))
                    else [yaml_value]
                )
                if field_desc.message_type is not None:
                    mismatches.extend(
                        _verify_repeated_message_elements(
                            list(yaml_list),
                            list(actual),
                            f"{section_path}.{snake_key}",
                        )
                    )
                else:
                    coerced = [_coerce_element(field_desc, el) for el in yaml_list]
                    if list(coerced) != list(actual):
                        mismatches.append(f"{section_path}.{snake_key}")
            else:
                scalar: Any = yaml_value
                refused = False
                if field_desc.enum_type is not None and isinstance(yaml_value, str):
                    enum_val = field_desc.enum_type.values_by_name.get(yaml_value)
                    if enum_val is not None:
                        scalar = enum_val.number
                    else:
                        logger.debug(
                            "Unknown enum name %r for field %s.%s; treating as mismatch.",
                            yaml_value,
                            section_path,
                            snake_key,
                        )
                        scalar = yaml_value
                if (
                    not isinstance(yaml_value, (list, tuple))
                    and field_desc.enum_type is None
                    and not _is_string_field(field_desc)
                ):
                    converted, value, refusal = _convert_pref_value(
                        field_desc, yaml_value
                    )
                    if not converted:
                        refused = True
                        logger.debug(
                            "Refused value %r for field %s.%s (%s); "
                            "treating as mismatch.",
                            yaml_value,
                            section_path,
                            snake_key,
                            refusal.reason.value if refusal is not None else "unknown",
                        )
                    else:
                        scalar = value
                if isinstance(scalar, (list, tuple)):
                    logger.debug(
                        "YAML provided a list for non-repeated field %s.%s; using first element.",
                        section_path,
                        snake_key,
                    )
                    scalar = scalar[0] if scalar else scalar
                if refused or (
                    scalar != actual
                    and snake_key not in _lora_dormant_fields(proto_message)
                    and not _neighbor_info_effective_default_equivalence(
                        section_path, snake_key, scalar, actual
                    )
                    and not _lora_default_coding_rate_equivalence(
                        proto_message, snake_key, scalar, actual
                    )
                ):
                    mismatches.append(f"{section_path}.{snake_key}")
    return mismatches


def _verify_channel_url_match(
    requested_url: str,
    device_url: str,
) -> bool:
    req_cs = _parse_channel_set(requested_url)
    dev_cs = _parse_channel_set(device_url)
    if req_cs is None or dev_cs is None:
        return False
    return _verify_channel_sets_match(req_cs, dev_cs, emit_warnings=True)


def _verify_channel_url_against_state(
    requested_url: str,
    *,
    device_channels: list[Any] | None,
    device_lora_config: Any | None,
    emit_warnings: bool = True,
) -> bool:
    """Verify requested channel URL against already-loaded device channel/LoRa state."""
    requested_channel_set = _parse_channel_set(requested_url)
    if requested_channel_set is None:
        if emit_warnings:
            logger.warning(
                "Channel URL verification: requested URL could not be parsed."
            )
        return False
    device_channel_set = _build_channel_set_from_state(
        device_channels=device_channels,
        device_lora_config=device_lora_config,
        emit_warnings=emit_warnings,
    )
    if device_channel_set is None:
        return False
    return _verify_channel_sets_match(
        requested_channel_set,
        device_channel_set,
        emit_warnings=emit_warnings,
    )


def _parse_channel_set(url: str) -> apponly_pb2.ChannelSet | None:
    try:
        b64 = url.split("#")[-1]
        b64 += "=" * ((4 - len(b64) % 4) % 4)
        raw = base64.b64decode(b64, altchars=b"-_")
        channel_set = apponly_pb2.ChannelSet()
        channel_set.ParseFromString(raw)
        return channel_set
    except Exception:
        return None


def _build_channel_set_from_state(
    *,
    device_channels: list[Any] | None,
    device_lora_config: Any | None,
    emit_warnings: bool,
) -> apponly_pb2.ChannelSet | None:
    if not device_channels:
        if emit_warnings:
            logger.warning("Channel URL verification: device channels are not loaded.")
        return None

    primary_channel = next(
        (
            channel
            for channel in device_channels
            if channel.role == channel_pb2.Channel.Role.PRIMARY
        ),
        None,
    )
    if primary_channel is None:
        if emit_warnings:
            logger.warning(
                "Channel URL verification: no primary channel in device state."
            )
        return None

    channel_set = apponly_pb2.ChannelSet()
    channel_set.settings.append(primary_channel.settings)
    for channel in device_channels:
        if channel.role == channel_pb2.Channel.Role.SECONDARY:
            channel_set.settings.append(channel.settings)

    if device_lora_config is None:
        if emit_warnings:
            logger.warning(
                "Channel URL verification: device LoRa config is not loaded."
            )
        return None
    try:
        channel_set.lora_config.CopyFrom(device_lora_config)
    except Exception:
        if emit_warnings:
            logger.warning(
                "Channel URL verification: failed to copy device LoRa config.",
                exc_info=True,
            )
        return None
    return channel_set


def _settings_match(req: Any, dev: Any) -> bool:
    checks = [
        req.psk == dev.psk,
        req.name == dev.name,
        req.id == dev.id,
        req.uplink_enabled == dev.uplink_enabled,
        req.downlink_enabled == dev.downlink_enabled,
        req.module_settings.position_precision
        == dev.module_settings.position_precision,
        req.module_settings.is_muted == dev.module_settings.is_muted,
    ]
    return all(checks)


def _has_duplicate_names(
    names: list[str],
    *,
    source_label: str,
    emit_warnings: bool,
) -> bool:
    if len(names) == len(set(names)):
        return False
    if emit_warnings:
        logger.warning(
            "Channel URL verification: duplicate channel names in %s URL "
            "(%s); cannot verify unambiguously.",
            source_label,
            ", ".join(names),
        )
    return True


def _lora_config_match(
    req: apponly_pb2.ChannelSet,
    dev: apponly_pb2.ChannelSet,
    *,
    emit_warnings: bool,
) -> bool:
    req_has_lora = req.HasField("lora_config")
    dev_has_lora = dev.HasField("lora_config")
    if req_has_lora != dev_has_lora:
        if emit_warnings:
            logger.warning(
                "Channel URL verification: lora_config presence mismatch "
                "(requested=%s, device=%s).",
                req_has_lora,
                dev_has_lora,
            )
        return False
    requested = config_pb2.Config.LoRaConfig()
    requested.CopyFrom(req.lora_config)
    device = config_pb2.Config.LoRaConfig()
    device.CopyFrom(dev.lora_config)
    if requested.use_preset == device.use_preset:
        # Firmware uses exactly one side of the preset/custom modem choice.
        # The dormant side can still be materialized or preserved across a
        # round-trip, so compare only fields that affect the effective radio.
        for lora in (requested, device):
            for field_name in _lora_dormant_fields(lora):
                lora.ClearField(field_name)
            if lora.use_preset:
                # Firmware permits coding-rate overrides above the preset's
                # rate. Only zero and the default minimum rate are equivalent.
                if lora.coding_rate == 0:
                    lora.coding_rate = _LORA_DEFAULT_CODING_RATE
    if req_has_lora and requested.SerializeToString() != device.SerializeToString():
        if emit_warnings:
            logger.warning(
                "Channel URL verification: lora_config differs between requested and device URLs."
            )
        return False
    return True


def _verify_channel_sets_match(
    requested_channel_set: apponly_pb2.ChannelSet,
    device_channel_set: apponly_pb2.ChannelSet,
    *,
    emit_warnings: bool,
) -> bool:
    # Both sets must have a primary channel entry
    if not requested_channel_set.settings or not device_channel_set.settings:
        if emit_warnings:
            logger.warning(
                "Channel URL verification: missing primary channel entry "
                "(requested=%d, device=%d).",
                len(requested_channel_set.settings),
                len(device_channel_set.settings),
            )
        return False

    # Primary channel must match exactly (fail early if primary differs)
    requested_primary = requested_channel_set.settings[0]
    device_primary = device_channel_set.settings[0]
    if not _settings_match(requested_primary, device_primary):
        if emit_warnings:
            logger.warning(
                "Channel URL verification: primary channel entry differs "
                "(requested primary=%r, device primary=%r).",
                requested_primary.name,
                device_primary.name,
            )
        return False

    requested_names = [settings.name for settings in requested_channel_set.settings]
    device_names = [settings.name for settings in device_channel_set.settings]
    if _has_duplicate_names(
        requested_names,
        source_label="requested",
        emit_warnings=emit_warnings,
    ) or _has_duplicate_names(
        device_names,
        source_label="device",
        emit_warnings=emit_warnings,
    ):
        return False

    requested_lookup: dict[str, Any] = {
        settings.name: settings for settings in requested_channel_set.settings
    }
    device_lookup: dict[str, Any] = {
        settings.name: settings for settings in device_channel_set.settings
    }
    requested_name_set = set(requested_lookup.keys())
    device_name_set = set(device_lookup.keys())
    if requested_name_set != device_name_set:
        missing_on_device = requested_name_set - device_name_set
        extra_on_device = device_name_set - requested_name_set
        parts: list[str] = []
        if missing_on_device:
            parts.append(f"missing on device: {sorted(missing_on_device)}")
        if extra_on_device:
            parts.append(f"extra on device: {sorted(extra_on_device)}")
        if emit_warnings:
            logger.warning(
                "Channel URL verification: channel name sets do not match (%s).",
                "; ".join(parts),
            )
        return False

    if not _lora_config_match(
        requested_channel_set,
        device_channel_set,
        emit_warnings=emit_warnings,
    ):
        return False

    return all(
        _settings_match(requested_settings, device_lookup[name])
        for name, requested_settings in requested_lookup.items()
    )


class _SectionReloadProbe:
    """Probe reporting whether one cleared config section was repopulated."""

    def __init__(self, has_field_fn: Callable[[str], bool], name: str) -> None:
        self._has_field_fn = has_field_fn
        self._name = name

    def is_set(self) -> bool:
        """Return ``True`` once the probed section is present again."""
        return bool(self._has_field_fn(self._name))


def _wait_for_section_reload(
    target_node: Any, proto_config: Any, section_snake: str
) -> bool:
    """Wait for one re-requested config section response to arrive.

    Parameters
    ----------
    target_node : Any
        Node whose bounded wait timeout scopes the section wait.
    proto_config : Any
        The protobuf config root (local or module) holding the section.
    section_snake : str
        Snake-case name of the cleared section being re-requested.

    Returns
    -------
    bool
        ``True`` when the section is present again before the node's wait
        timeout expires, ``False`` otherwise.
    """
    has_field = getattr(proto_config, "HasField", None)
    if not callable(has_field):
        return True
    timeout = getattr(target_node, "_timeout", None)
    if timeout is None:
        # Older node doubles without a wait owner cannot block here; the
        # subsequent section verification reports any missing state.
        return True
    probe = _SectionReloadProbe(cast(Callable[[str], bool], has_field), section_snake)
    return bool(timeout.waitForSet(probe, attrs=("is_set",)))


def _verification_poll_interval(target_node: Any) -> float:
    """Return the polling interval, preferring the node timeout owner's pacing.

    Parameters
    ----------
    target_node : Any
        Node whose timeout owner may define a sleep interval.

    Returns
    -------
    float
        Positive polling interval in seconds.
    """
    node_timeout = getattr(target_node, "_timeout", None)
    sleep_interval = getattr(node_timeout, "sleepInterval", None)
    if isinstance(sleep_interval, (int, float)) and not isinstance(
        sleep_interval, bool
    ):
        return max(0.01, float(sleep_interval))
    return 0.1


def _wait_for_section_reload_under_deadline(
    target_node: Any,
    proto_config: Any,
    section_snake: str,
    *,
    deadline: float,
    response_received: threading.Event | None = None,
    response_error: Callable[[], str | None] | None = None,
) -> bool:
    """Wait for one section to reappear, bounded by a shared monotonic deadline.

    Unlike :func:`_wait_for_section_reload`, which restarts the node's
    wall-clock ``expireTimeout`` on every call, this wait consumes only the
    budget remaining until *deadline*, so N sections can never multiply a
    caller's operation timeout.

    Parameters
    ----------
    target_node : Any
        Node whose timeout owner supplies the polling interval.
    proto_config : Any
        The protobuf config root (local or module) holding the section.
    section_snake : str
        Snake-case name of the cleared section being re-requested.
    deadline : float
        Operation-wide ``time.monotonic()`` deadline.
    response_received : threading.Event | None
        Optional completion signal set after a correlated payload is copied.
    response_error : Callable[[], str | None] | None
        Optional correlated refusal probe; a refusal raises an interface error.

    Returns
    -------
    bool
        ``True`` when the section is present again before the deadline,
        ``False`` otherwise.
    """
    has_field = getattr(proto_config, "HasField", None)
    if not callable(has_field):
        return True
    probe = _SectionReloadProbe(cast(Callable[[str], bool], has_field), section_snake)

    def _received() -> bool:
        error_message = response_error() if response_error is not None else None
        if error_message is not None:
            raise MeshInterface.MeshInterfaceError(error_message)
        return (
            response_received is None or response_received.is_set()
        ) and probe.is_set()

    poll_interval = _verification_poll_interval(target_node)
    while time.monotonic() < deadline:
        if _received():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(_remaining_timeout(min(poll_interval, remaining)))
    return _received()


def _invalidate_requested_config_sections(
    target_node: Any,
    *,
    config_fields: dict[str, dict[str, Any]] | None,
    module_config_fields: dict[str, dict[str, Any]] | None,
) -> None:
    """Mark every requested section unknown before verification or after a failed apply."""
    for root_name, fields in (
        ("localConfig", config_fields),
        ("moduleConfig", module_config_fields),
    ):
        if not fields:
            continue
        root = getattr(target_node, root_name, None)
        if root is None:
            continue
        descriptors = getattr(root.DESCRIPTOR, "fields_by_name", {})
        for section in fields:
            name = meshtastic.util.camel_to_snake(section)
            if name in descriptors:
                root.ClearField(name)


def _absent_requested_config_sections(
    target_node: Any,
    *,
    config_fields: dict[str, dict[str, Any]] | None,
    module_config_fields: dict[str, dict[str, Any]] | None,
) -> list[tuple[str, str]]:
    """Return ``(root_name, section)`` pairs still absent after a reload burst."""
    absent: list[tuple[str, str]] = []
    for root_name, fields in (
        ("localConfig", config_fields),
        ("moduleConfig", module_config_fields),
    ):
        if not fields:
            continue
        root = getattr(target_node, root_name, None)
        if root is None:
            continue
        descriptors = getattr(root.DESCRIPTOR, "fields_by_name", {})
        has_field = getattr(root, "HasField", None)
        if not callable(has_field):
            continue
        for section in fields:
            name = meshtastic.util.camel_to_snake(section)
            if name not in descriptors:
                continue
            try:
                is_present = bool(has_field(name))
            except (TypeError, ValueError):
                continue
            if not is_present:
                absent.append((root_name, name))
    return absent


def _wait_for_reloaded_config_sections(
    target_node: Any,
    *,
    config_fields: dict[str, dict[str, Any]] | None,
    module_config_fields: dict[str, dict[str, Any]] | None,
) -> None:
    """Wait for an in-flight reload burst to repopulate invalidated sections.

    ``waitForConfig`` completes once bootstrap identity state (my info, node
    database, lora section) is available, which can happen while the rest of a
    post-reload burst is still streaming. Invalidated sections only become
    trustworthy once their fresh copies land, so transient absence is not yet
    evidence of a missing section: poll briefly within the enclosing operation
    budget before verification treats absence as final.
    """
    deadline = _current_deadline()
    wait_limit = _RELOAD_SECTION_DRAIN_MAX_SECONDS
    if deadline is not None:
        wait_limit = min(wait_limit, deadline - time.monotonic())
    if wait_limit <= 0:
        return
    wait_until = time.monotonic() + wait_limit
    while _absent_requested_config_sections(
        target_node,
        config_fields=config_fields,
        module_config_fields=module_config_fields,
    ):
        remaining = wait_until - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(_RELOAD_SECTION_DRAIN_POLL_SECONDS, remaining))


def _reload_requested_sections(
    target_node: Any,
    *,
    config_fields: dict[str, dict[str, Any]] | None,
    module_config_fields: dict[str, dict[str, Any]] | None,
    send_request: Callable[[Any, Any], tuple[bool, int | None]],
    wait_for_section: Callable[[Any, Any, str], bool],
    sent_request_ids: list[int],
) -> list[str]:
    """Clear and re-request each touched section; return names not repopulated.

    For every requested section the cached section is cleared, one fresh
    readback request is sent through ``send_request``, and
    ``wait_for_section`` decides whether the section was repopulated.
    Sections without a matching field descriptor are warned about and
    reported without clearing anything.

    Parameters
    ----------
    target_node : Any
        Node whose cached local/module configuration is refreshed.
    config_fields : dict[str, dict[str, Any]] | None
        Requested local-config section/value mappings.
    module_config_fields : dict[str, dict[str, Any]] | None
        Requested module-config section/value mappings.
    send_request : Callable[[Any, Any], tuple[bool, int | None]]
        Issues one readback request for ``(target_node, field_desc)``,
        returning whether a waitable request was issued and the sent
        request id (``None`` when the path exposes no id).
    wait_for_section : Callable[[Any, Any, str], bool]
        Per-section reload probe receiving ``(target_node, proto_config,
        section_snake)``.
    sent_request_ids : list[int]
        Output list collecting every sent request id for caller-side
        retirement.

    Returns
    -------
    list[str]
        Requested section names that were skipped or not repopulated, in
        request order.
    """
    # Clear the entire requested set before the first request. A send failure
    # must not leave later staged sections looking like received device state.
    _invalidate_requested_config_sections(
        target_node,
        config_fields=config_fields,
        module_config_fields=module_config_fields,
    )
    not_repopulated: list[str] = []
    for (
        fields,
        proto_root,
        warning_label,
        skip_label,
    ) in (
        (config_fields, getattr(target_node, "localConfig", None), "Config", "config"),
        (
            module_config_fields,
            getattr(target_node, "moduleConfig", None),
            "Module config",
            "module_config",
        ),
    ):
        if not fields:
            continue
        proto_config: Any = proto_root
        fields_by_name = (
            getattr(getattr(proto_config, "DESCRIPTOR", None), "fields_by_name", None)
            or {}
        )
        for section_name in fields:
            section_snake = meshtastic.util.camel_to_snake(section_name)
            field_desc = fields_by_name.get(section_snake)
            if field_desc is None:
                logger.warning(
                    "Skipping %s refresh for unknown section %r.",
                    skip_label,
                    section_name,
                )
                not_repopulated.append(section_name)
                continue
            proto_config.ClearField(section_snake)
            waitable, request_id = send_request(target_node, field_desc)
            if request_id is not None:
                sent_request_ids.append(request_id)
            if waitable and not wait_for_section(
                target_node, proto_config, section_snake
            ):
                logger.warning(
                    "%s section %r was not repopulated before verification.",
                    warning_label,
                    section_name,
                )
                not_repopulated.append(section_name)
    return not_repopulated


def _send_refresh_request_via_request_config(
    target_node: Any, field_desc: Any
) -> tuple[bool, int | None]:
    """Send one section refresh through the public ``requestConfig`` path.

    Used by the historical refresh wrapper; the node's own wait owner bounds
    any scoped acknowledgment wait on this path and owns the request
    lifecycle, so no id is reported for retirement.

    Parameters
    ----------
    target_node : Any
        Node whose configuration is re-requested.
    field_desc : Any
        Field descriptor of the section to re-request.

    Returns
    -------
    tuple[bool, int | None]
        Whether a request was issued (``False`` when the node has no
        callable ``requestConfig``) and no id.
    """
    request_config = getattr(target_node, "requestConfig", None)
    if callable(request_config):
        request_config(field_desc)
        return True, None
    return False, None


def _send_section_refresh_request(
    target_node: Any,
    field_desc: Any,
    *,
    on_response: Callable[[dict[str, Any]], Any] | None = None,
) -> tuple[bool, int | None]:
    """Send one bounded section readback without enrolling a scoped wait.

    Mirrors the historical local settings-request send (response handler
    registered with the typed admin response contract; the payload applies
    when the correlated data reply arrives) while deliberately passing
    ``scope_ack=False`` so NO request-scoped acknowledgment wait is opened:
    the caller's deadline loop is the only wait, and a device that never
    answers cannot block the operation on the node's own timeout.

    Falls back to the public ``requestConfig`` when the private send seam is
    unavailable on a node double; the operation bound then depends on the
    node's wait owner.

    Parameters
    ----------
    target_node : Any
        Node whose configuration is re-requested.
    field_desc : Any
        Field descriptor of the section to re-request.
    on_response : Callable[[dict[str, Any]], Any] | None
        Optional operation-owned callback used to capture readback evidence.

    Returns
    -------
    tuple[bool, int | None]
        Whether a request was issued and the sent request id for caller
        retirement (``None`` on the fallback path).
    """
    if on_response is None:
        on_response = getattr(target_node, "onResponseRequestSettings", None)
    if callable(on_response) and callable(getattr(target_node, "_send_admin", None)):
        message = _NodeSettingsMessageBuilder(target_node).build_request_message(
            field_desc
        )
        request = _send_admin_with_ack_scope(
            target_node,
            message,
            scope_ack=False,
            wantResponse=True,
            onResponse=on_response,
        )
        return True, _extract_request_id_from_sent_packet(target_node, request)
    return _send_refresh_request_via_request_config(target_node, field_desc)


def _refresh_no_disconnect_verify_state(
    target_node: Any,
    *,
    verify_channel_url: str | None,
    verify_config_fields: dict[str, dict[str, Any]] | None,
    verify_module_config_fields: dict[str, dict[str, Any]] | None,
) -> None:
    """Invalidate touched cached state before post-reconnect verification."""
    _reload_requested_sections(
        target_node,
        config_fields=verify_config_fields,
        module_config_fields=verify_module_config_fields,
        send_request=_send_refresh_request_via_request_config,
        wait_for_section=_wait_for_section_reload,
        sent_request_ids=[],
    )

    if verify_channel_url:
        invalidate_channel_cache = getattr(
            target_node, "_invalidate_channel_cache", None
        )
        if callable(invalidate_channel_cache):
            invalidate_channel_cache()  # noqa: SLF001 - Node cache owner API
        request_channels = getattr(target_node, "requestChannels", None)
        if callable(request_channels):
            request_channels(0)


def _device_lora_config(target_node: Any) -> Any | None:
    """Return the loaded device LoRa config, or ``None`` when unavailable.

    Parameters
    ----------
    target_node : Any
        Node whose loaded local configuration is inspected.

    Returns
    -------
    Any | None
        Loaded LoRa protobuf message when present, otherwise ``None``.
    """
    local_config = getattr(target_node, "localConfig", None)
    has_field = getattr(local_config, "HasField", None)
    if local_config is None or not callable(has_field) or not has_field("lora"):
        return None
    return local_config.lora


def _channel_url_matches_current_device_state(
    target_node: Any,
    requested_channel_url: str,
    *,
    verify_channel_url_against_state: Callable[..., bool] = (
        _verify_channel_url_against_state
    ),
) -> bool:
    """Return True when requested channel URL already matches loaded device state."""
    device_lora_config = _device_lora_config(target_node)
    if device_lora_config is None:
        return False
    return verify_channel_url_against_state(
        requested_channel_url,
        device_channels=getattr(target_node, "channels", None),
        device_lora_config=device_lora_config,
        emit_warnings=False,
    )


def _flatten_leaf_paths(prefix: str, mapping: dict[str, Any]) -> list[str]:
    """Recursively flatten a nested mapping into dotted leaf paths."""
    paths: list[str] = []
    for key, value in mapping.items():
        dotted = f"{prefix}.{key}"
        if isinstance(value, dict) and value:
            paths.extend(_flatten_leaf_paths(dotted, value))
        else:
            paths.append(dotted)
    return paths


def _verify_config_sections(
    config_fields: dict[str, dict[str, Any]],
    proto_config: Any,
    label: str,
    verified_fields: list[str] | None = None,
) -> bool:
    """Verify requested configuration sections against a reloaded protobuf.

    Parameters
    ----------
    config_fields : dict[str, dict[str, Any]]
        Requested section/value mappings from the configure document.
    proto_config : Any
        Reloaded protobuf configuration root.
    label : str
        Human-readable label used in diagnostics.
    verified_fields : list[str] | None
        Optional list mutated in place with verified dotted leaf paths.

    Returns
    -------
    bool
        ``True`` only when every requested section and field matches.
    """
    for section_name, yaml_values in config_fields.items():
        section_snake = meshtastic.util.camel_to_snake(section_name)
        if not proto_config.HasField(section_snake):
            logger.warning(
                "%s section %r not present after reload.",
                label,
                section_name,
            )
            return False
        proto_section = getattr(proto_config, section_snake)
        mismatches = _verify_requested_fields(yaml_values, proto_section, section_name)
        if mismatches:
            logger.warning(
                "%s section %r field mismatches: %s",
                label,
                section_name,
                ", ".join(mismatches),
            )
            return False
        if verified_fields is not None:
            verified_fields.extend(_flatten_leaf_paths(section_snake, yaml_values))
        logger.debug(
            "%s section %r verified (all requested field values match).",
            label,
            section_name,
        )
    return True


def _verify_post_reconnect_config(
    interface: MeshInterface,
    node_dest: str,
    *,
    verify_channel_url: str | None = None,
    verify_config_fields: dict[str, dict[str, Any]] | None = None,
    verify_module_config_fields: dict[str, dict[str, Any]] | None = None,
    verify_channel_url_against_state: Callable[..., bool] = (
        _verify_channel_url_against_state
    ),
) -> ConfigureReconnectResult:
    """Verify requested values after reconnect/config reload.

    Parameters
    ----------
    interface : MeshInterface
        Reconnected interface containing refreshed device state.
    node_dest : str
        Destination whose configuration is verified.
    verify_channel_url : str | None
        Normalized channel URL expected after reload.
    verify_config_fields : dict[str, dict[str, Any]] | None
        Requested local-config sections/fields to compare.
    verify_module_config_fields : dict[str, dict[str, Any]] | None
        Requested module-config sections/fields to compare.
    verify_channel_url_against_state : Callable[..., bool]
        Channel-state comparison seam.

    Returns
    -------
    ConfigureReconnectResult
        ``VERIFIED`` on a complete match, otherwise ``VERIFICATION_INCOMPLETE``.
    """
    if not interface.isConnected.is_set():
        logger.warning("Post-reconnect verification skipped: transport disconnected.")
        return ConfigureReconnectResult.VERIFICATION_INCOMPLETE

    target_node = interface.getNode(node_dest)
    _wait_for_reloaded_config_sections(
        target_node,
        config_fields=verify_config_fields,
        module_config_fields=verify_module_config_fields,
    )
    verified_fields: list[str] = []

    if verify_channel_url:
        device_lora_config = _device_lora_config(target_node)
        if not verify_channel_url_against_state(
            verify_channel_url,
            device_channels=getattr(target_node, "channels", None),
            device_lora_config=device_lora_config,
        ):
            logger.warning(
                "Channel URL verification: device state does not match requested URL."
            )
            return ConfigureReconnectResult.VERIFICATION_INCOMPLETE
        verified_fields.append("channel_url")

    if verify_config_fields and not _verify_config_sections(
        verify_config_fields,
        target_node.localConfig,
        "Config",
        verified_fields=verified_fields,
    ):
        return ConfigureReconnectResult.VERIFICATION_INCOMPLETE

    if verify_module_config_fields and not _verify_config_sections(
        verify_module_config_fields,
        target_node.moduleConfig,
        "Module config",
        verified_fields=verified_fields,
    ):
        return ConfigureReconnectResult.VERIFICATION_INCOMPLETE

    if not interface.isConnected.is_set():
        logger.warning(
            "Post-reconnect verification did not complete: transport disconnected."
        )
        return ConfigureReconnectResult.VERIFICATION_INCOMPLETE

    if verified_fields:
        logger.info("Verified: %s", ", ".join(verified_fields))

    return ConfigureReconnectResult.VERIFIED


def _collect_section_mismatches(
    config_fields: dict[str, dict[str, Any]],
    proto_config: Any,
    *,
    absent_sections: list[str],
) -> list[str]:
    """Collect dotted mismatch paths for freshly reloaded sections.

    Uses the same per-section presence check and field comparator as
    :func:`_verify_config_sections`, but keeps every mismatched path instead
    of stopping at the first failing section. A requested section that is
    not present at comparison time is reported through *absent_sections*
    (missing-section vocabulary) instead of as a field mismatch.

    Parameters
    ----------
    config_fields : dict[str, dict[str, Any]]
        Requested section/value mappings.
    proto_config : Any
        Reloaded protobuf configuration root.
    absent_sections : list[str]
        Output list collecting requested section names that lost presence.

    Returns
    -------
    list[str]
        Dotted paths of requested fields whose fresh value differs.
    """
    mismatches: list[str] = []
    for section_name, requested_values in config_fields.items():
        section_snake = meshtastic.util.camel_to_snake(section_name)
        if not proto_config.HasField(section_snake):
            absent_sections.append(section_name)
            continue
        mismatches.extend(
            _verify_requested_fields(
                requested_values, getattr(proto_config, section_snake), section_name
            )
        )
    return mismatches


def verify_local_config_apply(
    target_node: Any,
    *,
    config_fields: dict[str, dict[str, Any]] | None,
    module_config_fields: dict[str, dict[str, Any]] | None,
    timeout_sec: float,
) -> LocalApplyVerification:
    """Verify requested values were freshly applied to a local node.

    For every requested section the node's cached section is cleared, a
    fresh ``requestConfig`` is sent, and the operation waits for the device
    to return that section before comparing requested values against the
    captured device state. Cached or staged values alone are
    never accepted as evidence: a section that stays cleared (for example
    because firmware silently dropped the preceding write) yields
    ``RELOAD_FAILED`` even when the cleared cache previously held the
    requested values.

    Comparison reuses the existing field comparators (camel/snake
    normalization, enum-name coercion, repeated lists, NeighborInfo
    effective-default equivalence). Only requested fields are compared;
    untouched fields may differ freely. A real section whose values are all
    defaults (0/false/empty repeated) verifies when the device truly
    repopulates it, because presence is a ``HasField`` observation, not a
    nonzero-value observation.

    Timing: *all* sections and waits share ONE ``time.monotonic()`` budget
    of ``timeout_sec``; each per-section wait consumes only the remaining
    budget, so several never-repopulating sections cannot multiply the
    caller's timeout. Readback requests are issued without enrolling any
    request-scoped acknowledgment wait, so a device that never answers
    cannot block the operation on the node's own wait timeout. The one
    exception is the ``requestConfig`` fallback on nodes without the
    private send seams: there the node's wait owner bounds the wait, not
    this budget.

    Correlation: each readback callback captures its requested section from
    the reply payload into an operation-owned snapshot. The transport gates
    delivery by request id, response variant and source (including the
    local-only source-0 allowance). Replies to other settings requests may
    update the shared node cache without supplying verification evidence.

    Cleanup: every sent readback request id is retired in an operation-level
    ``finally`` through the interface's request-wait runtime. Callbacks stop
    accepting responses when the operation finishes. No managed response
    handler or wait bookkeeping outlives success, mismatch, timeout or send
    failure, and no locks are held across sends or callbacks.

    Failure behavior: send failures (including transport errors raised by
    the private readback send) PROPAGATE as exceptions (typically
    ``MeshInterface.MeshInterfaceError``) so callers can distinguish "could
    not ask the device" from "device did not answer"; mapping them to CLI
    errors is the caller's responsibility.

    Typed routing refusals and admin decode failures raise immediately with
    their reason. They never enter the legacy settings-response callback or
    set its global NAK flag; literal request-keyed errors are retired in the
    same operation-level cleanup as readback response handlers.

    Cache side effect: requested sections are cleared and reloaded from
    fresh device replies. Comparison uses operation-owned payload snapshots
    on the correlated send path, so an earlier settings request cannot supply
    verification evidence through the shared node cache. If a section fails
    to repopulate (or the operation raises mid-way), the affected cached
    section may remain cleared: the cache then honestly reflects "device
    state unknown" instead of stale values.

    Parameters
    ----------
    target_node : Any
        Local node whose ``localConfig``/``moduleConfig`` are verified.
        Readback requests are sent without enrolling any scoped
        acknowledgment wait when the node offers the private send seam
        (``onResponseRequestSettings`` plus ``_send_admin``). On nodes
        lacking those seams the operation falls back to the public
        ``requestConfig``; that blocking wait is NOT bounded by
        ``timeout_sec`` — the node's own wait owner applies.
    config_fields : dict[str, dict[str, Any]] | None
        Requested local-config sections mapping section name to
        ``{field name: frozen expected value}``. Keys may be camelCase or
        snake_case; values must already be normalized (ints, bools, bytes,
        lists for repeated fields, nested dicts for submessages).
    module_config_fields : dict[str, dict[str, Any]] | None
        Same mapping for module-config sections.
    timeout_sec : float
        Positive, finite shared budget in seconds for the whole operation.

    Returns
    -------
    LocalApplyVerification
        ``VERIFIED`` when every requested section freshly repopulated and
        all requested values match (vacuously true when nothing is
        requested); ``MISMATCH`` with ``mismatched_fields`` when fresh state
        is present but at least one requested value differs; ``RELOAD_FAILED``
        with ``missing_sections`` when any requested section could not be
        freshly repopulated within the budget (or was no longer present at
        comparison time; this status takes precedence while
        ``mismatched_fields`` retains mismatches from available sections).

    Raises
    ------
    TypeError
        If ``timeout_sec`` is not a real number.
    ValueError
        If ``timeout_sec`` is not positive and finite.
    """
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise TypeError("timeout_sec must be a positive number of seconds")
    budget = float(timeout_sec)
    if not math.isfinite(budget) or budget <= 0:
        raise ValueError("timeout_sec must be a positive, finite number of seconds")

    requested_sections: tuple[str, ...] = (
        *(config_fields or {}),
        *(module_config_fields or {}),
    )
    if not requested_sections:
        return LocalApplyVerification(LocalApplyStatus.VERIFIED, (), ())
    if not (
        callable(getattr(target_node, "onResponseRequestSettings", None))
        or callable(getattr(target_node, "requestConfig", None))
    ):
        # Without any way to re-request sections nothing can be freshly
        # reloaded; report every requested section as missing without
        # mutating any cached state.
        return LocalApplyVerification(
            LocalApplyStatus.RELOAD_FAILED, (), requested_sections
        )

    deadline = time.monotonic() + budget
    on_response = getattr(target_node, "onResponseRequestSettings", None)
    correlated_readback = callable(on_response) and callable(
        getattr(target_node, "_send_admin", None)
    )
    roots: dict[str, Any] = {
        "localConfig": getattr(target_node, "localConfig", None),
        "moduleConfig": getattr(target_node, "moduleConfig", None),
    }
    # Compare only payloads delivered to this operation's callbacks. An earlier
    # pending settings request may legitimately update the shared node cache.
    readback_roots: dict[str, Any] = {
        name: type(root)() if correlated_readback and root is not None else root
        for name, root in roots.items()
    }
    response_events: dict[tuple[str, str], threading.Event] = {}
    response_errors: dict[tuple[str, str], str] = {}
    runtime = getattr(
        getattr(target_node, "iface", None), "_request_wait_runtime", None
    )
    accepting_responses = threading.Event()
    accepting_responses.set()

    def _send_bounded(node: Any, field_desc: Any) -> tuple[bool, int | None]:
        if not correlated_readback:
            return _send_section_refresh_request(node, field_desc)
        root_name = (
            "localConfig"
            if field_desc.containing_type.name == "LocalConfig"
            else "moduleConfig"
        )
        response_variant = (
            "get_config_response"
            if root_name == "localConfig"
            else "get_module_config_response"
        )
        received = threading.Event()
        response_events[(root_name, field_desc.name)] = received

        def _capture_response(packet: dict[str, Any]) -> None:
            if not accepting_responses.is_set():
                return
            decoded = packet.get("decoded")
            admin = decoded.get("admin") if isinstance(decoded, dict) else None
            raw = admin.get("raw") if isinstance(admin, dict) else None
            routing = decoded.get("routing") if isinstance(decoded, dict) else None
            failure_message: str | None = None
            if isinstance(routing, dict):
                if "errorReason" in routing and routing["errorReason"] != "NONE":
                    failure_message = (
                        f"Routing error on response: {routing['errorReason']}"
                    )
                else:
                    return
            elif isinstance(admin, dict) and DECODE_ERROR_KEY in admin and raw is None:
                failure_message = (
                    "Failed to decode admin payload: "
                    f"{admin.get(DECODE_ERROR_KEY, f'{DECODE_FAILED_PREFIX}unknown error')}"
                )
            if failure_message is not None:
                request_id = (
                    decoded.get("requestId") if isinstance(decoded, dict) else None
                )
                if runtime is not None and isinstance(request_id, int):
                    runtime.record_admin_nak_wait_error(
                        request_id=request_id, message=failure_message
                    )
                response_errors[(root_name, field_desc.name)] = failure_message
                received.set()
                return
            cast(Callable[[dict[str, Any]], Any], on_response)(packet)
            if (
                not isinstance(raw, admin_pb2.AdminMessage)
                or raw.WhichOneof("payload_variant") != response_variant
            ):
                return
            config = getattr(raw, response_variant)
            if accepting_responses.is_set() and config.HasField(field_desc.name):
                getattr(readback_roots[root_name], field_desc.name).CopyFrom(
                    getattr(config, field_desc.name)
                )
                received.set()

        return _send_section_refresh_request(
            node, field_desc, on_response=_capture_response
        )

    def _wait_bounded(node: Any, proto_config: Any, section_snake: str) -> bool:
        root_name = (
            "localConfig" if proto_config is roots["localConfig"] else "moduleConfig"
        )
        return _wait_for_section_reload_under_deadline(
            node,
            readback_roots[root_name],
            section_snake,
            deadline=deadline,
            response_received=response_events.get((root_name, section_snake)),
            response_error=lambda: response_errors.get((root_name, section_snake)),
        )

    sent_request_ids: list[int] = []
    try:
        not_repopulated = _reload_requested_sections(
            target_node,
            config_fields=config_fields,
            module_config_fields=module_config_fields,
            send_request=_send_bounded,
            wait_for_section=_wait_bounded,
            sent_request_ids=sent_request_ids,
        )
        mismatches: list[str] = []
        absent_sections: list[str] = list(not_repopulated)
        if config_fields:
            mismatches.extend(
                _collect_section_mismatches(
                    {
                        section: values
                        for section, values in config_fields.items()
                        if section not in not_repopulated
                    },
                    readback_roots["localConfig"],
                    absent_sections=absent_sections,
                )
            )
        if module_config_fields:
            mismatches.extend(
                _collect_section_mismatches(
                    {
                        section: values
                        for section, values in module_config_fields.items()
                        if section not in not_repopulated
                    },
                    readback_roots["moduleConfig"],
                    absent_sections=absent_sections,
                )
            )
        if absent_sections:
            return LocalApplyVerification(
                LocalApplyStatus.RELOAD_FAILED,
                tuple(dict.fromkeys(mismatches)),
                tuple(dict.fromkeys(absent_sections)),
            )
        if mismatches:
            return LocalApplyVerification(
                LocalApplyStatus.MISMATCH, tuple(dict.fromkeys(mismatches)), ()
            )
        return LocalApplyVerification(LocalApplyStatus.VERIFIED, (), ())
    finally:
        accepting_responses.clear()
        # Retire every readback request id this operation sent so no managed
        # response handler or wait bookkeeping outlives the operation on any
        # exit path (the same retirement the bounded admin getters use).
        if runtime is not None:
            for request_id in sent_request_ids:
                runtime.retire_wait_request(WAIT_ATTR_NAK, request_id=request_id)
