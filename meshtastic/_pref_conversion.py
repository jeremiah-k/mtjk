"""Descriptor-aware raw value conversion for protobuf preference fields.

One conversion answers how a raw CLI/configure value decodes onto a single
protobuf field. It is shared by the CLI preference runtime (write side) and
by ``meshtastic.configure_verify`` (verification side), so a value written
through ``--set``/``--configure`` verifies against the decoding that produced
it. The module is library-owned: CLI modules import it, and the library
never imports ``meshtastic.cli``.

Integer-typed fields accept plain ASCII decimals (leading zeros included,
optional sign) and ``0x``-prefixed hexadecimal — the decided policy is that
hex is accepted for integer fields only. Every other string form that
``meshtastic.util.fromStr`` would have converted (boolean words, floats,
base64, empty strings, whitespace, underscores, non-ASCII digits) is
refused, as are typed ``bool``, ``float`` and ``bytes`` values: a bool must
not silently become ``1``. A converted integer must also fit the storage
range implied by its protobuf type and the firmware ``int_size`` declared by
nanopb, so the device never receives a value its narrower C storage would
truncate.

String-typed fields store a raw ``str`` verbatim and refuse non-strings.
Every other field kind keeps the historical ``meshtastic.util.fromStr``
literal decoding: bytes fields still decode ``0x…``/``base64:…`` forms, bool
fields still take ``t``/``true``/``yes``/``f``/``false``/``no``, float fields
still parse numbers, and enum tokens pass through untouched for the existing
enum resolution paths.
"""

from __future__ import annotations

import binascii
import dataclasses
import enum
import re
from typing import Any

from google.protobuf.descriptor import FieldDescriptor

import meshtastic.util
from meshtastic.schema_metadata import _get_field_limits


class PrefRefusalReason(enum.Enum):
    """Why one raw preference value was refused by the conversion."""

    NOT_A_STRING = "not_a_string"
    INVALID_FORM = "invalid_form"
    OUT_OF_RANGE = "out_of_range"


@dataclasses.dataclass(frozen=True, slots=True)
class PrefValueRefusal:
    """One refused raw value: the reason plus the storage range when known."""

    reason: PrefRefusalReason
    range: tuple[int, int] | None = None


_SIGNED_INTEGER_TYPES = frozenset(
    {
        FieldDescriptor.TYPE_INT32,
        FieldDescriptor.TYPE_INT64,
        FieldDescriptor.TYPE_SINT32,
        FieldDescriptor.TYPE_SINT64,
        FieldDescriptor.TYPE_SFIXED32,
        FieldDescriptor.TYPE_SFIXED64,
    }
)
_UNSIGNED_INTEGER_TYPES = frozenset(
    {
        FieldDescriptor.TYPE_UINT32,
        FieldDescriptor.TYPE_UINT64,
        FieldDescriptor.TYPE_FIXED32,
        FieldDescriptor.TYPE_FIXED64,
    }
)

_SIGNED_TYPE_WIDTHS: dict[int, int] = {
    FieldDescriptor.TYPE_INT32: 32,
    FieldDescriptor.TYPE_SINT32: 32,
    FieldDescriptor.TYPE_SFIXED32: 32,
    FieldDescriptor.TYPE_INT64: 64,
    FieldDescriptor.TYPE_SINT64: 64,
    FieldDescriptor.TYPE_SFIXED64: 64,
}
_UNSIGNED_TYPE_WIDTHS: dict[int, int] = {
    FieldDescriptor.TYPE_UINT32: 32,
    FieldDescriptor.TYPE_FIXED32: 32,
    FieldDescriptor.TYPE_UINT64: 64,
    FieldDescriptor.TYPE_FIXED64: 64,
}

_DECIMAL_PATTERN = re.compile(r"[+-]?[0-9]+")
_HEX_PATTERN = re.compile(r"0[xX][0-9a-fA-F]+")


def _integer_range_for_width(
    field_type: int, bit_width: int | None
) -> tuple[int, int] | None:
    """Return the inclusive storage range for one integer field type.

    ``bit_width`` is the firmware storage width declared by nanopb
    ``int_size``; ``None`` falls back to the natural width of the protobuf
    type. Non-integer types return ``None``: protobuf enum validity is
    handled by its own schema and is intentionally not inferred from
    nanopb ``int_size``.
    """
    if field_type in _SIGNED_INTEGER_TYPES:
        bits = bit_width if bit_width is not None else _SIGNED_TYPE_WIDTHS[field_type]
        return (-(1 << (bits - 1)), (1 << (bits - 1)) - 1)
    if field_type in _UNSIGNED_INTEGER_TYPES:
        bits = bit_width if bit_width is not None else _UNSIGNED_TYPE_WIDTHS[field_type]
        return (0, (1 << bits) - 1)
    return None


def _integer_storage_range(field: FieldDescriptor) -> tuple[int, int] | None:
    """Return the inclusive range one integer value for ``field`` must fit."""
    limits = _get_field_limits(field)
    bit_width = limits.int_size if limits is not None else None
    return _integer_range_for_width(field.type, bit_width)


def _ranged_integer(
    value: int, storage_range: tuple[int, int] | None
) -> tuple[bool, Any, PrefValueRefusal | None]:
    """Accept one parsed integer when it fits the field's storage range."""
    if storage_range is not None and not (
        storage_range[0] <= value <= storage_range[1]
    ):
        return (
            False,
            None,
            PrefValueRefusal(PrefRefusalReason.OUT_OF_RANGE, storage_range),
        )
    return True, value, None


def _converted_integer_pref_value(
    field: FieldDescriptor,
    raw_value: Any,
) -> tuple[bool, Any, PrefValueRefusal | None]:
    """Decode one raw value aimed at an integer-typed field."""
    if isinstance(raw_value, bool):
        return False, None, PrefValueRefusal(PrefRefusalReason.INVALID_FORM)
    if isinstance(raw_value, int):
        return _ranged_integer(raw_value, _integer_storage_range(field))
    if not isinstance(raw_value, str):
        return False, None, PrefValueRefusal(PrefRefusalReason.INVALID_FORM)
    storage_range = _integer_storage_range(field)
    assert storage_range is not None
    if _DECIMAL_PATTERN.fullmatch(raw_value):
        base = 10
        negative = raw_value.startswith("-")
        digits = raw_value.lstrip("+-").lstrip("0") or "0"
        max_digits = len(str(max(abs(bound) for bound in storage_range)))
    elif _HEX_PATTERN.fullmatch(raw_value):
        base = 16
        negative = False
        digits = raw_value[2:].lstrip("0") or "0"
        max_digits = len(format(storage_range[1], "x"))
    else:
        return False, None, PrefValueRefusal(PrefRefusalReason.INVALID_FORM)
    # Do not hand unbounded decimal or hex magnitudes to int(). Leading zeros
    # are legal even when their count exceeds Python's decimal digit limit.
    if len(digits) > max_digits:
        return (
            False,
            None,
            PrefValueRefusal(PrefRefusalReason.OUT_OF_RANGE, storage_range),
        )
    parsed = int(digits, base)
    return _ranged_integer(-parsed if negative else parsed, storage_range)


def _convert_pref_value(
    field: FieldDescriptor,
    raw_value: Any,
) -> tuple[bool, Any, PrefValueRefusal | None]:
    """Decode one raw value for ``field``, answering why a value was refused.

    Returns ``(ok, converted_value, refusal)``. ``refusal`` is ``None`` when
    ``ok`` is ``True``; otherwise it names the reason so callers can build a
    diagnostic, and carries the field's storage range for out-of-range
    integer values.
    """
    if field.type == FieldDescriptor.TYPE_STRING:
        if isinstance(raw_value, str):
            return True, raw_value, None
        return False, None, PrefValueRefusal(PrefRefusalReason.NOT_A_STRING)
    if field.type in _SIGNED_INTEGER_TYPES or field.type in _UNSIGNED_INTEGER_TYPES:
        return _converted_integer_pref_value(field, raw_value)
    if isinstance(raw_value, str):
        try:
            return True, meshtastic.util.fromStr(raw_value), None
        except (ValueError, binascii.Error):
            return False, None, PrefValueRefusal(PrefRefusalReason.INVALID_FORM)
    return True, raw_value, None
