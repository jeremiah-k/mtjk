"""CLI protobuf preference resolution, validation, and mutation runtime.

The public CLI entrypoint keeps historical helper names as compatibility shims,
while this module owns the actual preference conversion and mutation behavior.
"""

from __future__ import annotations

import binascii
import contextlib
import contextvars
import json
import logging
import math
import threading
from collections.abc import Callable, Iterator
from typing import Any

from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.json_format import ParseDict, ParseError
from google.protobuf.message import Message
from google.protobuf.message_factory import GetMessageClass

import meshtastic.util
from meshtastic._pref_conversion import (
    PrefRefusalReason,
    PrefValueRefusal,
    _convert_pref_value,
)
from meshtastic.cli import config_io
from meshtastic.cli.config_readiness import wait_for_config_sections
from meshtastic.cli.invocation import current_camel_case
from meshtastic.cli.values import parse_bitfield_value
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import config_pb2
from meshtastic.schema_metadata import (
    FieldLimits,
    _format_numeric_bound,
    _get_field_limits,
    _get_field_metadata,
    getFieldMetadata,
)

# Preserve the historical CLI logger name even though implementation moved here.
# Warning/debug routing is observable through existing logging configuration and tests.
logger = logging.getLogger("meshtastic.__main__")

CONFIGURE_PREFLIGHT_MODE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "configure_preflight_mode", default=False
)
SET_PREF_VALUE_ERRORS_FATAL: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "set_pref_value_errors_fatal", default=False
)
PREF_VALIDATION_REPORTER: contextvars.ContextVar[Callable[[str], None] | None] = (
    contextvars.ContextVar("pref_validation_reporter", default=None)
)

PREFERENCE_FIELD_ALIASES: dict[str, str] = {
    "display.use_12_hour": "display.use_12h_clock",
    "display.use12_hour": "display.use_12h_clock",
    "display.use12h_clock": "display.use_12h_clock",
    "display.use12_h_clock": "display.use_12h_clock",
}
# Redaction covers credentials and cryptographic secrets only; identifiers and
# public material stay visible so configured values can be inspected and
# managed: security.admin_key entries are public keys authorized for admin
# access, security.public_key is broadcast in every node info, and
# network.wifi_ssid names the network (its PSK stays redacted).
SECRET_PREF_FIELDS: frozenset[str] = frozenset(
    {
        "psk",
        "channel_psk",
        "private_key",
        "session_passkey",
        "secret",
        "api_key",
        "auth_token",
    }
)
SECRET_PREF_PATHS: frozenset[str] = frozenset(
    {
        "network.wifi_psk",
        "mqtt.username",
        "mqtt.password",
        "bluetooth.fixed_pin",
        "security.session_passkey",
        # The device UI PIN unlocks the node screen, so it redacts like the
        # other fixed PIN credentials (upstream marks it sensitive).
        "device_ui.pin_code",
    }
)
REDACTED_PREF_VALUE = "<redacted>"
SET_VALUE_REJECTED_MESSAGE = "value rejected by validation"

BITFIELD_ENUMS = {
    "network.enabled_protocols": config_pb2.Config.NetworkConfig.ProtocolFlags,
    "position.position_flags": config_pb2.Config.PositionConfig.PositionFlags,
}


class PreferenceValueError(ValueError):
    """Raised when fatal CLI preference assignment rejects a value."""


@contextlib.contextmanager
def fatal_preference_value_errors() -> Iterator[None]:
    """Temporarily make scalar preference validation failures fatal."""
    token = SET_PREF_VALUE_ERRORS_FATAL.set(True)
    try:
        yield
    finally:
        SET_PREF_VALUE_ERRORS_FATAL.reset(token)


def split_compound_name(comp_name: str) -> list[str]:
    """Split a dotted preference path, preserving the historical two-part minimum."""
    name = comp_name.split(".")
    if len(name) < 2:
        name.append(comp_name)
    return name


def normalize_pref_name(comp_name: str) -> str:
    """Normalize a preference path to canonical snake_case and apply aliases."""
    canonical = ".".join(
        meshtastic.util.camel_to_snake(part.strip()) for part in comp_name.split(".")
    )
    normalized = PREFERENCE_FIELD_ALIASES.get(canonical, canonical)
    if normalized != canonical:
        logger.debug(
            "Using compatibility alias for config field %s -> %s",
            comp_name,
            normalized,
        )
    return normalized


def is_secret_pref(name: str) -> bool:
    """Return whether a preference path is classified as secret-bearing."""
    normalized = normalize_pref_name(name)
    field_name = normalized.rsplit(".", maxsplit=1)[-1]
    if normalized in SECRET_PREF_PATHS or field_name in SECRET_PREF_FIELDS:
        return True
    metadata = getFieldMetadata(normalized)
    return metadata is not None and metadata.sensitive is True


def redact_pref_value(name: str, value: str) -> str:
    """Return a redacted placeholder for secret-bearing preference paths."""
    return REDACTED_PREF_VALUE if is_secret_pref(name) else value


def report_pref_validation(message: str, *, cli_print: Callable[..., None]) -> None:
    """Report one validation diagnostic through the active preflight/output policy."""
    reporter = PREF_VALIDATION_REPORTER.get()
    if reporter is not None:
        reporter(message)
        return
    cli_print(message, force=not CONFIGURE_PREFLIGHT_MODE.get())


def walk_config_path(config: Any, name_parts: list[str]) -> tuple[Any, Any | None]:
    """Return the parent message and descriptor for a dotted config path."""
    if not name_parts:
        return config, None

    normalized_parts = [
        meshtastic.util.camel_to_snake(name_part) for name_part in name_parts
    ]
    config_part = config
    config_type = config.DESCRIPTOR.fields_by_name.get(normalized_parts[0])
    for name_part in normalized_parts[1:-1]:
        if config_type is None or config_type.message_type is None:
            return config_part, None
        config_part = getattr(config_part, config_type.name)
        config_type = config_type.message_type.fields_by_name.get(name_part)
    if (
        len(normalized_parts) > 2
        and config_type is not None
        and config_type.message_type is None
    ):
        return config_part, None
    return config_part, config_type


def resolve_pref(config: Any, comp_name: str) -> bool:
    """Return whether a dotted preference path resolves to a protobuf field."""
    normalized = normalize_pref_name(comp_name)
    name = split_compound_name(normalized)
    snake_name = meshtastic.util.camel_to_snake(name[-1])
    _config_part, config_type = walk_config_path(config, name)
    if config_type and config_type.message_type is not None:
        return config_type.message_type.fields_by_name.get(snake_name) is not None
    return config_type is not None


def protobuf_field_type_label(field: FieldDescriptor) -> str:
    """Return a concise user-facing type label for a protobuf field."""
    integer_types = {
        FieldDescriptor.TYPE_INT32,
        FieldDescriptor.TYPE_INT64,
        FieldDescriptor.TYPE_UINT32,
        FieldDescriptor.TYPE_UINT64,
        FieldDescriptor.TYPE_SINT32,
        FieldDescriptor.TYPE_SINT64,
        FieldDescriptor.TYPE_FIXED32,
        FieldDescriptor.TYPE_FIXED64,
        FieldDescriptor.TYPE_SFIXED32,
        FieldDescriptor.TYPE_SFIXED64,
    }
    if field.type in integer_types:
        return "integer"
    return {
        FieldDescriptor.TYPE_ENUM: "enum name or integer",
        FieldDescriptor.TYPE_FLOAT: "number",
        FieldDescriptor.TYPE_DOUBLE: "number",
        FieldDescriptor.TYPE_BOOL: "boolean",
        FieldDescriptor.TYPE_BYTES: "bytes (hex/base64)",
        FieldDescriptor.TYPE_STRING: "string",
    }.get(field.type, "compatible value")


def _reject_pref_validation_message(
    message: str, *, cli_print: Callable[..., None]
) -> bool:
    """Apply the shared fatal-or-report policy for one invalid preference value."""
    if SET_PREF_VALUE_ERRORS_FATAL.get():
        raise PreferenceValueError(message)
    report_pref_validation(message, cli_print=cli_print)
    return False


def _render_pref_value(field_path: str, value: Any, *, for_log: bool = False) -> str:
    """Render diagnostics without allowing integer digit limits to mask refusals."""
    if is_secret_pref(field_path):
        return REDACTED_PREF_VALUE
    try:
        return meshtastic.util.toStr(value) if for_log else repr(value)
    except ValueError:
        return f"<unrenderable {type(value).__name__}>"


def reject_pref_value(
    field: FieldDescriptor,
    *,
    field_path: str,
    raw_value: Any,
    cli_print: Callable[..., None],
) -> bool:
    """Report one invalid preference value without exposing secret input."""
    display_value = _render_pref_value(field_path, raw_value)
    message = (
        f"Invalid value {display_value} for {field_path}; "
        f"expected {protobuf_field_type_label(field)}."
    )
    return _reject_pref_validation_message(message, cli_print=cli_print)


def _quoted_yaml_hint(value: Any) -> str | None:
    """Return *value* rendered as one double-quoted YAML scalar.

    JSON scalar text is valid YAML scalar text, so ``json.dumps`` provides the
    bare form (``true``, ``null``, ``123456789``) that a YAML document needs,
    and double-quoting it keeps the value a string. Containers and bytes
    cannot be quoted into a single string scalar, so they get no hint.
    """
    if isinstance(value, (bytes, bytearray, list, tuple, dict, set)):
        return None
    try:
        return f'"{json.dumps(value)}"'
    except (TypeError, ValueError):
        return None


def _reject_non_string_pref_value(
    pref: FieldDescriptor,
    *,
    field_path: str,
    raw_value: Any,
    cli_print: Callable[..., None],
) -> bool:
    """Reject a non-string value aimed at a string-typed preference field.

    YAML loaders turn an unquoted ``123456789`` into an int and ``true`` into
    a bool before the value reaches this runtime, so the original text cannot
    be recovered; accepting the converted value would silently mutate the
    stored string. Secret-bearing paths never echo the value or the hint.
    """
    if is_secret_pref(field_path):
        return reject_pref_value(
            pref,
            field_path=field_path,
            raw_value=raw_value,
            cli_print=cli_print,
        )
    display_value = _render_pref_value(field_path, raw_value)
    hint = _quoted_yaml_hint(raw_value)
    if hint is None:
        message = f"Invalid value {display_value} for {field_path}; expected string."
    else:
        message = (
            f"Invalid value {display_value} for {field_path}; expected string; "
            f"quote the value in YAML as {hint}."
        )
    return _reject_pref_validation_message(message, cli_print=cli_print)


def assign_scalar_pref_value(
    target: Any,
    field: FieldDescriptor,
    value: Any,
    *,
    field_path: str,
    raw_value: Any,
    cli_print: Callable[..., None],
) -> bool:
    """Assign one scalar protobuf preference using compatibility conversion rules."""
    try:
        setattr(target, field.name, value)
        return True
    except (TypeError, ValueError, OverflowError):
        return reject_pref_value(
            field,
            field_path=field_path,
            raw_value=raw_value,
            cli_print=cli_print,
        )


def _resolved_field(
    config: Any, comp_name: str
) -> tuple[list[str], str, Any, Any, FieldDescriptor] | None:
    """Resolve canonical path metadata required by one preference assignment."""
    name = split_compound_name(comp_name)
    snake_name = meshtastic.util.camel_to_snake(name[-1])
    config_part, config_type = walk_config_path(config, name)
    if config_type is None:
        return None
    if config_type.message_type is not None:
        pref = config_type.message_type.fields_by_name.get(snake_name)
    else:
        pref = config_type
    if pref is None:
        return None
    return name, snake_name, config_part, config_type, pref


def _reject_converted_pref_value(
    pref: FieldDescriptor,
    *,
    field_path: str,
    raw_value: Any,
    refusal: PrefValueRefusal | None,
    cli_print: Callable[..., None],
) -> bool:
    """Render one refused conversion through the shared diagnostic shapes."""
    if refusal is not None and refusal.reason is PrefRefusalReason.NOT_A_STRING:
        return _reject_non_string_pref_value(
            pref,
            field_path=field_path,
            raw_value=raw_value,
            cli_print=cli_print,
        )
    if (
        refusal is not None
        and refusal.reason is PrefRefusalReason.OUT_OF_RANGE
        and refusal.range is not None
    ):
        minimum, maximum = refusal.range
        display_value = _render_pref_value(field_path, raw_value)
        return _reject_pref_validation_message(
            f"Invalid value {display_value} for {field_path}; "
            f"expected between {minimum} and {maximum}.",
            cli_print=cli_print,
        )
    return reject_pref_value(
        pref,
        field_path=field_path,
        raw_value=raw_value,
        cli_print=cli_print,
    )


def _converted_pref_value(
    *,
    config_type: Any,
    pref: FieldDescriptor,
    raw_value: Any,
    field_path: str,
    cli_print: Callable[..., None],
) -> tuple[bool, Any]:
    """Convert one raw preference value before protobuf assignment."""
    bitfield_enum = None
    if config_type.message_type is not None:
        bitfield_enum = BITFIELD_ENUMS.get(f"{config_type.name}.{pref.name}")
    if bitfield_enum:
        try:
            return True, parse_bitfield_value(bitfield_enum, raw_value)
        except ValueError as exc:
            report_pref_validation(f"ERROR: {exc}", cli_print=cli_print)
            return False, None
    if config_io.is_repeated_field(pref):
        # Repeated fields convert per element in the repeated applier, so
        # comma-separated tokens and hex scalars arrive there intact and
        # enum token resolution still sees the raw string.
        return True, raw_value
    converted, value, refusal = _convert_pref_value(pref, raw_value)
    if not converted:
        _reject_converted_pref_value(
            pref,
            field_path=field_path,
            raw_value=raw_value,
            refusal=refusal,
            cli_print=cli_print,
        )
        return False, None
    return True, value


def _validate_metadata_bounds(
    pref: FieldDescriptor,
    value: Any,
    *,
    field_path: str,
    cli_print: Callable[..., None],
) -> bool:
    """Reject numeric CLI values outside schema-declared presentation bounds."""
    metadata = _get_field_metadata(pref)
    if metadata is None or not metadata.hasBounds:
        return True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        # Preserve the existing protobuf type-error path for non-numeric input.
        return True

    minimum = metadata.min_value
    maximum = metadata.max_value
    non_finite = isinstance(value, float) and not math.isfinite(value)
    below = minimum is not None and value < minimum
    above = maximum is not None and value > maximum
    if not (non_finite or below or above):
        return True

    if minimum is not None and maximum is not None:
        expected = (
            f"between {_format_numeric_bound(minimum)} and "
            f"{_format_numeric_bound(maximum)}"
        )
    elif minimum is not None:
        expected = f"at least {_format_numeric_bound(minimum)}"
    else:
        assert maximum is not None
        expected = f"at most {_format_numeric_bound(maximum)}"
    display_value = _render_pref_value(field_path, value)
    return _reject_pref_validation_message(
        f"Invalid value {display_value} for {field_path}; expected {expected}.",
        cli_print=cli_print,
    )


_DEPRECATED_FIELD_WARNINGS: set[str] = set()
_deprecated_field_warning_lock = threading.Lock()


def _warn_deprecated_field(
    pref: FieldDescriptor,
    field_path: str,
    cli_print: Callable[..., None],
) -> None:
    """Warn once per process when writing a schema-deprecated field.

    Parameters
    ----------
    pref : FieldDescriptor
        Descriptor of the preference field being assigned.
    field_path : str
        Canonical dotted path used for the diagnostic.
    cli_print : Callable[..., None]
        Quiet-aware CLI reporter for the warning message.

    Notes
    -----
    The warning is advisory: deprecated fields still assign so existing
    automation keeps working. Batch and configure preflights rerun the
    assignment path, so the warning is suppressed in preflight mode and
    deduplicated per field path per process.
    """
    if CONFIGURE_PREFLIGHT_MODE.get():
        return
    metadata = _get_field_metadata(pref)
    if metadata is None or not metadata.deprecated:
        return
    with _deprecated_field_warning_lock:
        if field_path in _DEPRECATED_FIELD_WARNINGS:
            return
        _DEPRECATED_FIELD_WARNINGS.add(field_path)
    try:
        cli_print(
            f"Warning: {field_path} is deprecated in the firmware schema and may "
            "be removed in a future firmware release."
        )
    except Exception:  # noqa: BLE001 - advisory reporter must not fail the write
        # The warning did not reach the caller. Keep the write successful and
        # allow a later assignment to retry the once-per-process diagnostic.
        with _deprecated_field_warning_lock:
            _DEPRECATED_FIELD_WARNINGS.discard(field_path)
        logger.debug(
            "Failed to emit deprecated-field warning for %s",
            field_path,
            exc_info=True,
        )


def _validate_field_size_limit(
    pref: FieldDescriptor,
    value: Any,
    *,
    field_path: str,
    cli_print: Callable[..., None],
) -> bool:
    """Reject encoded values the firmware would truncate.

    Parameters
    ----------
    pref : FieldDescriptor
        Descriptor of the preference field being assigned.
    value : Any
        Converted value awaiting protobuf assignment.
    field_path : str
        Canonical dotted path used for diagnostics.
    cli_print : Callable[..., None]
        Quiet-aware CLI reporter for the rejection message.

    Returns
    -------
    bool
        ``True`` when the value fits the declared firmware limit.
    """
    if config_io.is_repeated_field(pref):
        # Element sizes are validated where the final element list is known;
        # the scalar form of a repeated field may carry multiple elements.
        return True
    limits = _get_field_limits(pref)
    if limits is None or limits.max_size is None:
        return True
    if pref.type == FieldDescriptor.TYPE_STRING:
        # nanopb reserves one byte of max_size for the NUL terminator. Measure
        # with strict UTF-8: replacement characters would undercount, letting a
        # value pass here and fail later at protobuf serialization time.
        usable = limits.max_size - 1
        try:
            encoded = len(value.encode("utf-8"))
        except UnicodeEncodeError:
            display_value = _render_pref_value(field_path, value)
            return _reject_pref_validation_message(
                f"Invalid value {display_value} for {field_path}; not encodable"
                " as UTF-8.",
                cli_print=cli_print,
            )
        if encoded > usable:
            display_value = _render_pref_value(field_path, value)
            return _reject_pref_validation_message(
                f"Invalid value {display_value} for {field_path}; encoded length "
                f"{encoded} bytes exceeds the firmware limit of {usable} bytes.",
                cli_print=cli_print,
            )
    elif pref.type == FieldDescriptor.TYPE_BYTES and isinstance(
        value, (bytes, bytearray)
    ):
        if len(value) > limits.max_size:
            display_value = _render_pref_value(field_path, value)
            return _reject_pref_validation_message(
                f"Invalid value {display_value} for {field_path}; encoded length "
                f"{len(value)} bytes exceeds the firmware limit of "
                f"{limits.max_size} bytes.",
                cli_print=cli_print,
            )
    return True


def _validate_pref_before_assignment(
    pref: FieldDescriptor,
    value: Any,
    *,
    snake_name: str,
    raw_value: Any,
    field_path: str,
    cli_print: Callable[..., None],
) -> bool:
    """Run the pre-assignment checks that reject one scalar preference value."""
    if not _validate_metadata_bounds(
        pref, value, field_path=field_path, cli_print=cli_print
    ):
        return False
    if not _validate_field_size_limit(
        pref, value, field_path=field_path, cli_print=cli_print
    ):
        return False
    if snake_name == "wifi_psk" and len(str(raw_value)) < 8:
        report_pref_validation(
            "Warning: network.wifi_psk must be 8 or more characters.",
            cli_print=cli_print,
        )
        return False
    return True


def _resolve_enum_value(
    pref: FieldDescriptor,
    value: Any,
    *,
    name: list[str],
    display_name: str,
    cli_print: Callable[..., None],
) -> tuple[bool, Any]:
    """Resolve an enum name to its numeric protobuf value when necessary."""
    enum_type = pref.enum_type
    if enum_type is None or not isinstance(value, str):
        return True, value
    enum_value = enum_type.values_by_name.get(value)
    if enum_value is not None:
        return True, enum_value.number
    report_pref_validation(
        f"{name[0]}.{display_name} does not have an enum called {value}, so you can not set it.",
        cli_print=cli_print,
    )
    report_pref_validation("Choices in sorted order are:", cli_print=cli_print)
    for enum_name in sorted(item.name for item in enum_type.values):
        report_pref_validation(f"    {enum_name}", cli_print=cli_print)
    return False, value


def _resolve_repeated_enum_tokens(
    pref: FieldDescriptor,
    value: str,
    *,
    field_path: str,
    name: list[str],
    display_name: str,
    cli_print: Callable[..., None],
) -> tuple[bool, list[int]]:
    """Resolve comma-separated enum names for one repeated enum field.

    Parameters
    ----------
    pref : FieldDescriptor
        Descriptor of the repeated enum field being assigned.
    value : str
        Raw comma-separated enum name list, e.g. ``"ENUM_A,ENUM_B"``.
    field_path : str
        Fully qualified preference path used in validation messages.
    name : list[str]
        Compound preference name segments used in enum diagnostics.
    display_name : str
        Display name of the field used in enum diagnostics.
    cli_print : Callable[..., None]
        CLI diagnostic reporter.

    Returns
    -------
    tuple[bool, list[int]]
        ``(True, resolved_numbers)`` when every token names an enum member;
        ``(False, [])`` after reporting the standard enum diagnostics or the
        standard rejection for a separator-only value.
    """
    tokens = [part.strip() for part in value.split(",") if part.strip()]
    if not tokens:
        return (
            reject_pref_value(
                pref,
                field_path=field_path,
                raw_value=value,
                cli_print=cli_print,
            ),
            [],
        )
    resolved: list[int] = []
    for token in tokens:
        token_ok, number = _resolve_enum_value(
            pref,
            token,
            name=name,
            display_name=display_name,
            cli_print=cli_print,
        )
        if not token_ok:
            return False, []
        resolved.append(number)
    return True, resolved


def _parse_repeated_message_value(
    pref: FieldDescriptor,
    raw_value: Any,
    *,
    field_path: str,
    cli_print: Callable[..., None],
) -> tuple[bool, list[Any]] | None:
    """Parse a raw CLI value for a repeated-message field.

    Parameters
    ----------
    pref : FieldDescriptor
        Descriptor for the repeated-message field.
    raw_value : Any
        Candidate JSON-array string or array of mappings from CLI/configure input.
    field_path : str
        Fully qualified preference path used in validation messages.
    cli_print : Callable[..., None]
        CLI diagnostic reporter.

    Returns
    -------
    tuple[bool, list[Any]] | None
        ``None`` when the input is not an array candidate, ``(False, [])`` after
        reporting malformed input, or ``(True, parsed_list)`` on success.
    """

    if pref.message_type is None:
        return None

    rendered_value: str
    if isinstance(raw_value, (list, tuple)):
        parsed = list(raw_value)
        rendered_value = _render_pref_value(field_path, raw_value)
    elif isinstance(raw_value, str):
        text = raw_value.strip()
        if not (text.startswith("[") and text.endswith("]")):
            return None
        rendered_value = text
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            message = (
                f"Invalid JSON value for {field_path}: {exc.msg} "
                f"(line {exc.lineno}, column {exc.colno})."
            )
            _reject_pref_validation_message(message, cli_print=cli_print)
            return False, []
    else:
        return None

    for index, item in enumerate(parsed):
        if not isinstance(item, dict):
            message = (
                f"Invalid value {redact_pref_value(field_path, rendered_value)} "
                f"for {field_path}; element {index} is not an object/mapping."
            )
            _reject_pref_validation_message(message, cli_print=cli_print)
            return False, []
    return True, parsed


def _validate_message_size_count_limits(
    message: Message,
    *,
    field_path: str,
    cli_print: Callable[..., None],
) -> bool:
    """Validate nanopb size/count limits recursively inside one parsed message.

    Repeated-message ``--set``/``--configure`` values are parsed through
    ``ParseDict`` rather than the ordinary scalar preference path. Walk the
    resulting protobuf so nested strings/bytes and nested repeated fields obey
    the same firmware constraints before the candidate message is committed.
    """
    for child_field, child_value in message.ListFields():
        child_path = f"{field_path}.{child_field.name}"
        limits = _get_field_limits(child_field)
        if config_io.is_repeated_field(child_field):
            if limits is not None:
                violation = _describe_repeated_limit_violation(
                    child_field, child_value, limits
                )
                if violation is not None:
                    return _reject_pref_validation_message(
                        f"Invalid value for {child_path}; {violation}.",
                        cli_print=cli_print,
                    )
            if child_field.message_type is not None:
                for index, nested in enumerate(child_value):
                    if not _validate_message_size_count_limits(
                        nested,
                        field_path=f"{child_path}[{index}]",
                        cli_print=cli_print,
                    ):
                        return False
            continue
        if child_field.message_type is not None:
            if not _validate_message_size_count_limits(
                child_value, field_path=child_path, cli_print=cli_print
            ):
                return False
            continue
        if not _validate_field_size_limit(
            child_field, child_value, field_path=child_path, cli_print=cli_print
        ):
            return False
    return True


def _assign_repeated_message_pref_value(
    target: Any,
    pref: FieldDescriptor,
    raw_value: Any,
    *,
    field_path: str,
    cli_print: Callable[..., None],
) -> tuple[bool, bool]:
    """Apply one repeated-message-field update transactionally.

    Parameters
    ----------
    target : Any
        Protobuf message containing the repeated field.
    pref : FieldDescriptor
        Descriptor for the repeated-message field.
    raw_value : Any
        Candidate JSON-array string or array of mappings.
    field_path : str
        Fully qualified preference path used in validation messages.
    cli_print : Callable[..., None]
        CLI diagnostic reporter.

    Returns
    -------
    tuple[bool, bool]
        Assignment success and whether the caller should print its generic
        assignment message. Each object is parsed strictly on a message copy,
        and an empty array clears the field.
    """
    message_type = pref.message_type
    parsed = _parse_repeated_message_value(
        pref, raw_value, field_path=field_path, cli_print=cli_print
    )
    if message_type is None or parsed is None:
        # Caller routed here in error; treat the raw payload as invalid.
        return (
            reject_pref_value(
                pref, field_path=field_path, raw_value=raw_value, cli_print=cli_print
            ),
            True,
        )
    ok, elements = parsed
    if not ok:
        return False, True

    limits = _get_field_limits(pref)
    if limits is not None:
        violation = _describe_repeated_limit_violation(pref, elements, limits)
        if violation is not None:
            return (
                _reject_pref_validation_message(
                    f"Invalid value for {field_path}; {violation}.",
                    cli_print=cli_print,
                ),
                True,
            )

    candidate = type(target)()
    candidate.CopyFrom(target)
    field_container = getattr(candidate, pref.name)
    del field_container[:]
    submsg_class = GetMessageClass(message_type)
    for index, element in enumerate(elements):
        submsg = submsg_class()
        try:
            ParseDict(element, submsg)
        except ParseError as exc:
            message = f"Invalid value for {field_path}; element {index}: {exc}."
            _reject_pref_validation_message(message, cli_print=cli_print)
            return False, True
        if not _validate_message_size_count_limits(
            submsg,
            field_path=f"{field_path}[{index}]",
            cli_print=cli_print,
        ):
            return False, True
        field_container.append(submsg)

    target.CopyFrom(candidate)
    if not CONFIGURE_PREFLIGHT_MODE.get():
        if elements:
            cli_print(
                f"Set {pref.name} to {len(elements)} entr"
                f"{'y' if len(elements) == 1 else 'ies'} from array input"
            )
        else:
            cli_print(f"Clearing {pref.name} list")
    return True, False


def _describe_repeated_limit_violation(
    pref: FieldDescriptor,
    values: Any,
    limits: FieldLimits,
) -> str | None:
    """Describe the first firmware-limit violation in a repeated assignment.

    Parameters
    ----------
    pref : FieldDescriptor
        Descriptor of the repeated field being assigned.
    values : Any
        Final element sequence awaiting assignment.
    limits : FieldLimits
        Declared field limits carrying ``max_count`` and ``max_size``.

    Returns
    -------
    str | None
        Diagnostic text for the count or first oversized-element violation,
        or ``None`` when the assignment fits the declared limits.
    """
    if limits.max_count is not None and len(values) > limits.max_count:
        return (
            f"{len(values)} entries exceeds the firmware limit of "
            f"{limits.max_count}"
        )
    max_size = limits.max_size
    if max_size is None:
        return None
    usable = max_size - 1 if pref.type == FieldDescriptor.TYPE_STRING else max_size
    for element in values:
        if pref.type == FieldDescriptor.TYPE_STRING and isinstance(element, str):
            try:
                encoded = len(element.encode("utf-8"))
            except UnicodeEncodeError:
                return "element is not encodable as UTF-8"
        elif pref.type == FieldDescriptor.TYPE_BYTES and isinstance(
            element, (bytes, bytearray)
        ):
            encoded = len(element)
        else:
            continue
        if encoded > usable:
            return (
                f"element encoded length {encoded} bytes exceeds the firmware "
                f"limit of {usable} bytes"
            )
    return None


def _assign_repeated_pref_value(
    target: Any,
    pref: FieldDescriptor,
    value: Any,
    *,
    field_path: str,
    raw_value: Any,
    cli_print: Callable[..., None],
) -> tuple[bool, bool]:
    """Apply one repeated-field update transactionally on a message copy."""
    candidate = type(target)()
    candidate.CopyFrom(target)
    candidate_values = getattr(candidate, pref.name)

    def convert_element(element: Any) -> tuple[bool, Any]:
        """Convert one element through the shared descriptor-aware conversion.

        A refused element is rendered with its own raw value (redacted for
        secret paths) so the diagnostic names the offending element, and
        converted numerics still face the schema presentation bounds.
        """
        converted_ok, converted, refusal = _convert_pref_value(pref, element)
        if not converted_ok:
            _reject_converted_pref_value(
                pref,
                field_path=field_path,
                raw_value=element,
                refusal=refusal,
                cli_print=cli_print,
            )
            return False, converted
        if not _validate_metadata_bounds(
            pref, converted, field_path=field_path, cli_print=cli_print
        ):
            return False, converted
        return True, converted

    def converted_elements(elements: Any) -> tuple[bool, list[Any]]:
        """Convert every proposed element, or report the first refusal."""
        results: list[Any] = []
        for element in elements:
            ok, converted = convert_element(element)
            if not ok:
                return False, results
            results.append(converted)
        return True, results

    single = not isinstance(value, list) and not (
        isinstance(value, str) and "," in value
    )
    clear_requested = False
    try:
        if isinstance(value, list):
            proposed: list[Any] | None = list(value)
            separator_only = False
        elif isinstance(value, str) and "," in value:
            proposed = [part.strip() for part in value.split(",") if part.strip()]
            # Separator-only input names no element to convert; an empty typed
            # list stays an explicit assignment of an empty list.
            separator_only = not proposed
        else:
            proposed = None
            separator_only = False

        if separator_only:
            reject_pref_value(
                pref,
                field_path=field_path,
                raw_value=raw_value,
                cli_print=cli_print,
            )
            return False, True
        ok, converted_elements_result = converted_elements(
            [value] if single else proposed
        )
        if not ok:
            return False, True
        if single:
            converted = converted_elements_result[0]
            if converted == 0:
                clear_requested = True
                del candidate_values[:]
            else:
                current_values = [x for x in candidate_values if x not in [0, "", b""]]
                if converted not in current_values:
                    current_values.append(converted)
                candidate_values[:] = current_values
        else:
            # Every element is converted and validated before the single swap.
            candidate_values[:] = converted_elements_result
    except PreferenceValueError:
        raise
    except (TypeError, ValueError, OverflowError, binascii.Error):
        return (
            reject_pref_value(
                pref,
                field_path=field_path,
                raw_value=raw_value,
                cli_print=cli_print,
            ),
            True,
        )

    limits = _get_field_limits(pref)
    if limits is not None:
        violation = _describe_repeated_limit_violation(pref, candidate_values, limits)
        if violation is not None:
            display_value = redact_pref_value(
                field_path, meshtastic.util.toStr(raw_value)
            )
            return (
                _reject_pref_validation_message(
                    f"Invalid value {display_value} for {field_path}; {violation}.",
                    cli_print=cli_print,
                ),
                True,
            )

    target.CopyFrom(candidate)
    # A list or comma-separated value replaces the whole element list.
    if not single:
        return True, True
    if not CONFIGURE_PREFLIGHT_MODE.get():
        if clear_requested:
            cli_print(f"Clearing {pref.name} list")
        else:
            display_value = redact_pref_value(
                field_path, meshtastic.util.toStr(raw_value)
            )
            cli_print(f"Adding '{display_value}' to the {pref.name} list")
    return True, False


def set_pref(
    config: Any,
    comp_name: str,
    raw_value: Any,
    *,
    camel_case: bool,
    cli_print: Callable[..., None],
    is_repeated_field: Callable[[FieldDescriptor], bool],
) -> bool:
    """Set one protobuf preference with stable CLI conversion/reporting semantics."""
    normalized = normalize_pref_name(comp_name)
    resolved = _resolved_field(config, normalized)
    if resolved is None:
        return False
    name, snake_name, config_part, config_type, pref = resolved
    display_name = (
        meshtastic.util.snake_to_camel(name[-1]) if camel_case else snake_name
    )
    logger.debug("snake_name:%s", snake_name)
    logger.debug("camel_name:%s", meshtastic.util.snake_to_camel(name[-1]))

    converted, value = _converted_pref_value(
        config_type=config_type,
        pref=pref,
        raw_value=raw_value,
        field_path=normalized,
        cli_print=cli_print,
    )
    if not converted:
        return False
    logger.debug("val:%s", _render_pref_value(normalized, value, for_log=True))

    if not _validate_pref_before_assignment(
        pref,
        value,
        snake_name=snake_name,
        raw_value=raw_value,
        field_path=normalized,
        cli_print=cli_print,
    ):
        return False

    if (
        is_repeated_field(pref)
        and pref.enum_type is not None
        and isinstance(value, str)
        and "," in value
    ):
        tokens_ok, value = _resolve_repeated_enum_tokens(
            pref,
            value,
            field_path=normalized,
            name=name,
            display_name=display_name,
            cli_print=cli_print,
        )
        if not tokens_ok:
            return False

    enum_ok, value = _resolve_enum_value(
        pref,
        value,
        name=name,
        display_name=display_name,
        cli_print=cli_print,
    )
    if not enum_ok:
        return False

    target = (
        getattr(config_part, config_type.name)
        if config_type.message_type is not None
        else config_part
    )
    print_assignment = True
    if is_repeated_field(pref) and pref.message_type is not None:
        assignment_ok, print_assignment = _assign_repeated_message_pref_value(
            target,
            pref,
            raw_value,
            field_path=normalized,
            cli_print=cli_print,
        )
    elif is_repeated_field(pref):
        assignment_ok, print_assignment = _assign_repeated_pref_value(
            target,
            pref,
            value,
            field_path=normalized,
            raw_value=raw_value,
            cli_print=cli_print,
        )
    else:
        assignment_ok = assign_scalar_pref_value(
            target,
            pref,
            value,
            field_path=normalized,
            raw_value=raw_value,
            cli_print=cli_print,
        )

    if assignment_ok and print_assignment:
        prefix = (
            f"{'.'.join(name[:-1])}." if config_type.message_type is not None else ""
        )
        display_value = redact_pref_value(normalized, meshtastic.util.toStr(raw_value))
        if not CONFIGURE_PREFLIGHT_MODE.get():
            cli_print(f"Set {prefix}{display_name} to {display_value}")

    if assignment_ok:
        # Advisory only and emitted after mutation: rejected values must not
        # consume the field's one warning, and reporter failures cannot block
        # the assignment itself.
        _warn_deprecated_field(pref, normalized, cli_print)

    return assignment_ok


def traverse_config(
    config_root: str,
    config: dict[str, Any],
    interface_config: Any,
    *,
    resolve_pref_fn: Callable[[Any, str], bool],
    set_pref_fn: Callable[[Any, str, Any], bool],
    failed_fields: list[str] | None = None,
) -> bool:
    """Recursively apply one nested configure mapping to a protobuf message."""
    skipped_by_section: dict[str, list[str]] = {}

    def _traverse(root: str, values: dict[str, Any]) -> bool:
        section_root = meshtastic.util.camel_to_snake(root)
        for pref, raw_value in values.items():
            pref_name = f"{section_root}.{pref}"
            if isinstance(raw_value, dict):
                if not _traverse(pref_name, raw_value):
                    return False
                continue
            if not resolve_pref_fn(interface_config, pref_name):
                parts = pref_name.split(".")
                section = parts[0]
                relative = ".".join(parts[1:]) if len(parts) > 1 else pref_name
                skipped_by_section.setdefault(section, []).append(relative)
                continue
            try:
                ok = set_pref_fn(interface_config, pref_name, raw_value)
            except (ValueError, TypeError, OverflowError, binascii.Error):
                if failed_fields is not None:
                    failed_fields.append(pref_name)
                return False
            if not ok:
                if failed_fields is not None:
                    failed_fields.append(pref_name)
                return False
        return True

    success = _traverse(config_root, config)
    if not CONFIGURE_PREFLIGHT_MODE.get():
        for section, fields in skipped_by_section.items():
            logger.warning(
                "Skipping %d unknown field(s) from %s: %s",
                len(fields),
                section,
                ", ".join(fields),
            )
    return success


def get_pref(
    node: Any,
    comp_name: str,
    *,
    allow_secrets: bool = False,
    cli_print: Callable[[str], None] = print,
) -> bool:
    """Retrieve and display a node configuration preference or populated section fields.

    Parameters
    ----------
    node : Any
        Node exposing local and module configuration data and configuration requests.
    comp_name : str
        Preference path or configuration section name to retrieve.
    allow_secrets : bool
        Whether sensitive preference values may be displayed without redaction.
    cli_print : Callable[[str], None]
        Sink receiving each output line. Defaults to ``print`` so standalone CLI
        behavior is unchanged; dispatch passes its ``cli_print`` hook so embedded
        consumers can capture preference output.

    Returns
    -------
    bool
        ``True`` if the preference exists and values were displayed (or its
        request was skipped under ``noProto``),
        ``False`` if it was not found.
    """

    def _print_setting(
        config_type: str,
        uni_name: str,
        pref_value: str | list[str],
        *,
        repeated: bool,
        secret_name: str,
    ) -> None:
        """Send a preference value to the supplied output sink and debug log.

        When `repeated` is True, `pref_value` is treated as an iterable and
            each element is converted to a string; otherwise the single value is
            converted to a string. Output is formatted as "<section>.<name>: <value>".

        Parameters
        ----------
        config_type : str
            Name of the configuration section owning the preference.
        uni_name : str
            The preference name within the configuration section.
        pref_value : str | list[str]
            The preference value to print; an iterable when `repeated` is True.
        repeated : bool
            If True, treat `pref_value` as a sequence and print the list of stringified values.
        secret_name : str
            Canonical snake_case field name used to determine whether to redact.
        """
        if repeated:
            display_value: str | list[str] = [
                (
                    meshtastic.util.toStr(v)
                    if allow_secrets
                    else redact_pref_value(secret_name, meshtastic.util.toStr(v))
                )
                for v in pref_value
            ]
            log_value: str | list[str] = [
                redact_pref_value(secret_name, meshtastic.util.toStr(v))
                for v in pref_value
            ]
        else:
            raw_display = meshtastic.util.toStr(pref_value)
            display_value = (
                raw_display
                if allow_secrets
                else redact_pref_value(secret_name, raw_display)
            )
            log_value = redact_pref_value(secret_name, raw_display)
        cli_print(f"{str(config_type)}.{uni_name}: {str(display_value)}")
        logger.debug("%s.%s: %s", config_type, uni_name, log_value)

    comp_name = normalize_pref_name(comp_name)
    parts = comp_name.split(".")
    name = split_compound_name(comp_name)
    whole_field = len(parts) == 1
    valid_path = len(parts) <= 2 and all(parts)

    camel_name = meshtastic.util.snake_to_camel(name[1])
    # Note: protobufs has the keys in snake_case, so snake internally
    snake_name = meshtastic.util.camel_to_snake(name[1])
    uni_name = camel_name if current_camel_case() else snake_name
    logger.debug("snake_name:%s camel_name:%s", snake_name, camel_name)
    logger.debug("use camel:%s", current_camel_case())

    # First validate the input
    local_config = node.localConfig
    module_config = node.moduleConfig
    found: bool = False
    config = local_config
    config_type = None
    pref = None
    for config in [local_config, module_config]:
        obj_desc = config.DESCRIPTOR
        config_type = obj_desc.fields_by_name.get(name[0])
        pref = None
        if config_type is not None and config_type.message_type is not None:
            pref = config_type.message_type.fields_by_name.get(snake_name)
            if valid_path and (pref is not None or whole_field):
                found = True
                break

    if not found:
        cli_print(
            f"{local_config.__class__.__name__} and {module_config.__class__.__name__} "
            f"do not have an attribute {uni_name if valid_path else comp_name}."
        )
        cli_print("Choices are...")
        camel_case = current_camel_case()
        config_io.print_config(local_config, camel_case=camel_case, cli_print=cli_print)
        config_io.print_config(
            module_config, camel_case=camel_case, cli_print=cli_print
        )
        return False

    # Check if we need to request the config
    if config_type is None:
        return False

    if not config.HasField(config_type.name):
        node.requestConfig(config_type)
        if getattr(node, "noProto", False):
            return True
        if not config.HasField(config_type.name):
            wait_for_config_sections(node, [(config, config_type)])
        if not config.HasField(config_type.name):
            raise MeshInterface.MeshInterfaceError(
                f"Timed out waiting for the {config_type.name} configuration"
                " section from the device; no preference values were received."
            )

    if pref is not None or whole_field:
        # read the value
        config_values = getattr(config, config_type.name)
        if not whole_field:
            if pref is None:
                return False
            pref_value = getattr(config_values, pref.name)
            repeated = config_io.is_repeated_field(pref)
            _print_setting(
                config_type.name,
                uni_name,
                pref_value,
                repeated=repeated,
                secret_name=f"{config_type.name}.{snake_name}",
            )
        else:
            for field in config_values.ListFields():
                repeated = config_io.is_repeated_field(field[0])
                _print_setting(
                    config_type.name,
                    (
                        meshtastic.util.snake_to_camel(field[0].name)
                        if current_camel_case()
                        else field[0].name
                    ),
                    field[1],
                    repeated=repeated,
                    secret_name=f"{config_type.name}.{field[0].name}",
                )
    return True
