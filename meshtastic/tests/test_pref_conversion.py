"""Unit tests for the descriptor-aware preference value conversion.

These pins cover the one conversion shared by the scalar write path, the
repeated-field applier, and configure verification: plain decimals (leading
zeros included), hexadecimal accepted on integer fields only, refusal of
everything ``fromStr`` would otherwise have converted, the storage range
implied by the protobuf type and the firmware ``int_size``, and the raw
string rule for string-typed fields.
"""

from typing import Any

import pytest

from meshtastic._pref_conversion import (
    PrefRefusalReason,
    _convert_pref_value,
    _integer_storage_range,
)
from meshtastic.protobuf import localonly_pb2


def _field(section: Any, name: str) -> Any:
    return section.DESCRIPTOR.fields_by_name[name]


@pytest.fixture
def config() -> localonly_pb2.LocalConfig:
    return localonly_pb2.LocalConfig()


@pytest.mark.unit
def test__integer_storage_range_follows_descriptor_width(
    config: localonly_pb2.LocalConfig,
) -> None:
    """The storage range narrows with nanopb int_size and defaults to the type."""
    assert _integer_storage_range(_field(config.lora, "tx_power")) == (-128, 127)
    assert _integer_storage_range(_field(config.lora, "bandwidth")) == (0, 65535)
    assert _integer_storage_range(_field(config.lora, "ignore_incoming")) == (
        0,
        2**32 - 1,
    )
    assert _integer_storage_range(_field(config.power, "ls_secs")) == (0, 2**32 - 1)
    assert _integer_storage_range(_field(config.lora, "region")) is None
    assert _integer_storage_range(_field(config.network, "ntp_server")) is None


@pytest.mark.unit
@pytest.mark.parametrize("value", (127, -128, "127", "-128", 0))
def test_tx_power_accepts_eight_bit_range(
    config: localonly_pb2.LocalConfig, value: Any
) -> None:
    """The firmware int_size range accepts 127 and -128 in str and typed form."""
    ok, converted, refusal = _convert_pref_value(_field(config.lora, "tx_power"), value)
    assert ok is True
    assert converted == int(value)
    assert refusal is None


@pytest.mark.unit
@pytest.mark.parametrize("value", (128, -129, "128", "-129"))
def test_tx_power_refuses_beyond_eight_bit_range(
    config: localonly_pb2.LocalConfig, value: Any
) -> None:
    """Values beyond the firmware width are refused with the range reported."""
    ok, converted, refusal = _convert_pref_value(_field(config.lora, "tx_power"), value)
    assert ok is False
    assert converted is None
    assert refusal is not None
    assert refusal.reason is PrefRefusalReason.OUT_OF_RANGE
    assert refusal.range == (-128, 127)


@pytest.mark.unit
def test_full_protobuf_width_applies_without_int_size(
    config: localonly_pb2.LocalConfig,
) -> None:
    """A uint32 field refuses 2**32 and accepts 2**32 - 1."""
    ok, converted, refusal = _convert_pref_value(_field(config.power, "ls_secs"), 2**32)
    assert ok is False
    assert refusal is not None
    assert refusal.range == (0, 2**32 - 1)

    ok, converted, refusal = _convert_pref_value(
        _field(config.power, "ls_secs"), 2**32 - 1
    )
    assert ok is True
    assert converted == 2**32 - 1


@pytest.mark.unit
def test_repeated_elements_use_the_same_width(
    config: localonly_pb2.LocalConfig,
) -> None:
    """The repeated uint16-backed curve refuses 65536 and accepts 65535."""
    ocv = _field(config.power, "ocv")
    ok, converted, refusal = _convert_pref_value(ocv, 65535)
    assert ok is True
    assert converted == 65535

    ok, converted, refusal = _convert_pref_value(ocv, 65536)
    assert ok is False
    assert refusal is not None
    assert refusal.range == (0, 65535)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field_section", "field_name", "raw", "expected"),
    (
        ("lora", "bandwidth", "0123", 123),
        ("power", "ls_secs", "00", 0),
        ("lora", "tx_power", "+5", 5),
        ("lora", "tx_power", "-5", -5),
    ),
)
def test_plain_decimal_digits_parse_in_decimal(
    config: localonly_pb2.LocalConfig,
    field_section: str,
    field_name: str,
    raw: str,
    expected: int,
) -> None:
    """ASCII digits with an optional sign parse as decimal, zeros included."""
    section = getattr(config, field_section)
    ok, converted, refusal = _convert_pref_value(_field(section, field_name), raw)
    assert ok is True
    assert converted == expected
    assert refusal is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        ("0x7c5a37e0", 2086287328),
        ("0X1f", 31),
        ("0X1F", 31),
        ("0x1F", 31),
    ),
)
def test_hexadecimal_parses_on_integer_fields(
    config: localonly_pb2.LocalConfig, raw: str, expected: int
) -> None:
    """Hex with either prefix or digit case decodes to one integer."""
    ok, converted, refusal = _convert_pref_value(
        _field(config.lora, "ignore_incoming"), raw
    )
    assert ok is True
    assert converted == expected
    assert refusal is None


@pytest.mark.unit
def test_typed_int_passes_and_bool_float_bytes_are_refused(
    config: localonly_pb2.LocalConfig,
) -> None:
    """Only real ints assign; bools must not become 1, floats and bytes refuse."""
    hop_limit = _field(config.lora, "hop_limit")
    ok, converted, refusal = _convert_pref_value(hop_limit, 5)
    assert (ok, converted, refusal) == (True, 5, None)

    for raw in (True, False, 3.0, b"\x01"):
        ok, converted, refusal = _convert_pref_value(hop_limit, raw)
        assert ok is False
        assert converted is None
        assert refusal is not None
        assert refusal.reason is PrefRefusalReason.INVALID_FORM


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw",
    (
        "1_000",
        " 12",
        "12 ",
        "١٢٣",
        "1e3",
        "3.0",
        "true",
        "t",
        "yes",
        "no",
        "false",
        "base64:QUJD",
        "0x",
        "0xZZ",
        "",
        "abc",
        "+ 5",
        "--5",
    ),
)
def test_non_plain_forms_are_refused(
    config: localonly_pb2.LocalConfig, raw: str
) -> None:
    """Anything fromStr would have converted besides plain digits is refused."""
    ok, converted, refusal = _convert_pref_value(_field(config.lora, "hop_limit"), raw)
    assert ok is False
    assert converted is None
    assert refusal is not None
    assert refusal.reason is PrefRefusalReason.INVALID_FORM


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw", ("0xdeadbeef", "base64:QUJD", "", "0123456789", "true", "123")
)
def test_string_fields_store_raw_strings(
    config: localonly_pb2.LocalConfig, raw: str
) -> None:
    """A raw string on a string field is stored verbatim, never decoded."""
    ok, converted, refusal = _convert_pref_value(
        _field(config.network, "ntp_server"), raw
    )
    assert ok is True
    assert converted == raw
    assert refusal is None


@pytest.mark.unit
@pytest.mark.parametrize("raw", (123, True, 1.5, b"abc", ["abc"]))
def test_string_fields_refuse_non_string_values(
    config: localonly_pb2.LocalConfig, raw: Any
) -> None:
    """Non-string values aimed at a string field are refused, not stringified."""
    ok, converted, refusal = _convert_pref_value(
        _field(config.network, "ntp_server"), raw
    )
    assert ok is False
    assert converted is None
    assert refusal is not None
    assert refusal.reason is PrefRefusalReason.NOT_A_STRING


@pytest.mark.unit
def test_enum_tokens_pass_through_untouched(
    config: localonly_pb2.LocalConfig,
) -> None:
    """Enum names stay strings for the enum resolver; typed ints pass."""
    region = _field(config.lora, "region")
    ok, converted, refusal = _convert_pref_value(region, "US")
    assert (ok, converted, refusal) == (True, "US", None)

    ok, converted, refusal = _convert_pref_value(region, 1)
    assert (ok, converted, refusal) == (True, 1, None)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field_section", "field_name", "raw", "expected"),
    (
        ("bluetooth", "enabled", "true", True),
        ("bluetooth", "enabled", "no", False),
        ("lora", "override_frequency", "1e3", 1000.0),
        ("security", "private_key", "0x0102", b"\x01\x02"),
        ("security", "private_key", "base64:AQI=", b"\x01\x02"),
        ("security", "private_key", "", b""),
    ),
)
def test_other_kinds_keep_the_literal_conversion(
    config: localonly_pb2.LocalConfig,
    field_section: str,
    field_name: str,
    raw: str,
    expected: Any,
) -> None:
    """Bool words, floats and hex/base64 bytes keep their historical decoding."""
    section = getattr(config, field_section)
    ok, converted, refusal = _convert_pref_value(_field(section, field_name), raw)
    assert ok is True
    assert converted == expected
    assert refusal is None


@pytest.mark.unit
@pytest.mark.parametrize("raw", ("9" * 5000, "0x" + "f" * 5000))
def test_unbounded_integer_magnitudes_are_refused(
    config: localonly_pb2.LocalConfig, raw: str
) -> None:
    """Huge magnitudes are normal range refusals, not conversion exceptions."""
    ok, converted, refusal = _convert_pref_value(_field(config.power, "ls_secs"), raw)
    assert not ok
    assert converted is None
    assert refusal is not None
    assert refusal.reason is PrefRefusalReason.OUT_OF_RANGE
    assert refusal.range == (0, 2**32 - 1)


@pytest.mark.unit
@pytest.mark.parametrize("raw", ("0" * 5000 + "12", "0x" + "0" * 5000 + "c"))
def test_leading_zeros_do_not_count_toward_integer_magnitude(
    config: localonly_pb2.LocalConfig, raw: str
) -> None:
    """Arbitrarily padded in-range values retain their documented meaning."""
    assert _convert_pref_value(_field(config.power, "ls_secs"), raw) == (True, 12, None)
