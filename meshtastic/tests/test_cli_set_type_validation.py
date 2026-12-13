"""CLI regression tests for invalid preference and channel value types."""

import sys
from typing import Any
from unittest.mock import patch

import pytest

import meshtastic.cli.preference_runtime as preference_runtime
from meshtastic.__main__ import main, setPref
from meshtastic.protobuf import config_pb2, localonly_pb2
from meshtastic.schema_metadata import FieldMetadata as _SchemaMetadata

from .cli_validation_test_helpers import _mock_tcp_interface_with_channels


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field", "value", "expected_type"),
    (
        ("lora.hop_limit", "not_a_number", "integer"),
        ("bluetooth.enabled", "not_a_boolean", "boolean"),
        ("power.adc_multiplier_override", "not_a_number", "number"),
    ),
)
def test_set_pref_rejects_invalid_scalar_types_without_exception(
    field: str,
    value: str,
    expected_type: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = localonly_pb2.LocalConfig()

    assert setPref(config, field, value) is False

    out, err = capsys.readouterr()
    assert f"Invalid value {value!r} for {field}; expected {expected_type}." in out
    assert err == ""


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_cli_invalid_integer_set_exits_without_writing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "meshtastic",
            "--host",
            "meshtastic.local",
            "--set",
            "lora.hop_limit",
            "not_a_number",
        ],
    )
    interface, node = _mock_tcp_interface_with_channels()

    with patch("meshtastic.tcp_interface.TCPInterface", return_value=interface):
        with pytest.raises(SystemExit) as exc_info:
            main()

    assert exc_info.value.code == 1
    node.writeConfig.assert_not_called()
    out, err = capsys.readouterr()
    assert "expected integer" in err
    assert "Traceback" not in out + err


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_cli_invalid_channel_psk_exits_without_writing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "meshtastic",
            "--host",
            "meshtastic.local",
            "--ch-index",
            "1",
            "--ch-set",
            "psk",
            "0xNOTHEX",
        ],
    )
    interface, node = _mock_tcp_interface_with_channels()

    with patch("meshtastic.tcp_interface.TCPInterface", return_value=interface):
        with pytest.raises(SystemExit) as exc_info:
            main()

    assert exc_info.value.code == 1
    node.writeChannel.assert_not_called()
    out, err = capsys.readouterr()
    assert "Invalid channel PSK: Invalid hex PSK" in err
    assert "Traceback" not in out + err


@pytest.mark.unit
def test_set_pref_preserves_numeric_and_numeric_string_behavior() -> None:
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.hop_limit", "5") is True
    assert config.lora.hop_limit == 5
    assert setPref(config, "network.ntp_server", "123") is True
    assert config.network.ntp_server == "123"


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    (
        "0123456789",
        "true",
        "no",
        "0xdeadbeef",
        "base64:QUJDRA==",
        "",
        "123",
        "123.45",
        "héllo wörld",
    ),
)
def test_set_pref_preserves_literal_strings_on_string_fields(value: str) -> None:
    """String-typed preferences store the raw string byte for byte."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "network.ntp_server", value) is True

    assert config.network.ntp_server == value


@pytest.mark.unit
def test_set_pref_preserves_literal_string_on_secret_string_field() -> None:
    """A numeric-looking secret string reaches the device exactly as given."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "network.wifi_psk", "0123456789") is True

    assert config.network.wifi_psk == "0123456789"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "quoted_hint"),
    (
        (123456789, '"123456789"'),
        (True, '"true"'),
        (1.5, '"1.5"'),
        (None, '"null"'),
        (b"abc", None),
        (["a", "b"], None),
    ),
)
def test_set_pref_rejects_non_string_values_on_string_fields(
    value: Any,
    quoted_hint: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Non-string values on string-typed fields are rejected, not stringified."""
    config = localonly_pb2.LocalConfig()
    config.network.ntp_server = "preset-value"
    before = config.SerializeToString()

    assert setPref(config, "network.ntp_server", value) is False

    assert config.network.ntp_server == "preset-value"
    assert config.SerializeToString() == before
    out, err = capsys.readouterr()
    assert f"Invalid value {value!r} for network.ntp_server; expected string" in out
    if quoted_hint is None:
        assert "quote the value in YAML" not in out
    else:
        assert f"quote the value in YAML as {quoted_hint}" in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_rejects_non_string_secret_without_echo(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A secret-bearing string field never echoes a rejected non-string value."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "network.wifi_psk", 12345678) is False

    out, err = capsys.readouterr()
    assert "Invalid value <redacted> for network.wifi_psk; expected string." in out
    assert "12345678" not in out + err
    assert "quote the value in YAML" not in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_non_string_rejection_honors_fatal_policy() -> None:
    """String-field type rejections use the shared fatal-or-report path."""
    from meshtastic.cli.preference_runtime import (
        PreferenceValueError,
        fatal_preference_value_errors,
    )

    config = localonly_pb2.LocalConfig()

    with fatal_preference_value_errors():
        with pytest.raises(PreferenceValueError, match="expected string"):
            setPref(config, "network.ntp_server", 123456789)

    assert config.network.ntp_server == ""


@pytest.mark.unit
def test_written_string_field_verifies_against_raw_value() -> None:
    """Verification compares string fields against the raw written value."""
    from meshtastic import configure_verify

    config = localonly_pb2.LocalConfig()

    assert setPref(config, "network.ntp_server", "0123456789") is True
    assert config.network.ntp_server == "0123456789"

    assert (
        configure_verify._verify_requested_fields(
            {"ntp_server": "0123456789"}, config.network, "network"
        )
        == []
    )


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_cli_valid_hex_channel_psk_still_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "meshtastic",
            "--host",
            "meshtastic.local",
            "--ch-index",
            "1",
            "--ch-set",
            "psk",
            "0x1a1a",
        ],
    )
    interface, node = _mock_tcp_interface_with_channels()

    with patch("meshtastic.tcp_interface.TCPInterface", return_value=interface):
        main()

    assert node.channels[1].settings.psk == b"\x1a\x1a"
    node.writeChannel.assert_called_once_with(1)


@pytest.mark.unit
def test_set_pref_valid_enum_still_uses_symbolic_name() -> None:
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.region", "US") is True
    assert config.lora.region == config_pb2.Config.LoRaConfig.RegionCode.US


@pytest.mark.unit
def test_set_pref_redacts_secret_values_in_validation_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invalid secret-bearing values must not be echoed in diagnostics."""
    config = localonly_pb2.LocalConfig()
    secret = "definitely-secret-not-bytes"

    assert setPref(config, "security.private_key", secret) is False

    out, err = capsys.readouterr()
    assert "Invalid value <redacted> for security.private_key" in out
    assert secret not in out + err


@pytest.mark.unit
def test_set_pref_rejects_malformed_encoded_value_without_exception(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Malformed encoded input is rejected through the normal validation path."""
    config = localonly_pb2.LocalConfig()
    malformed = "0xNOTHEX"

    assert setPref(config, "security.private_key", malformed) is False

    out, err = capsys.readouterr()
    assert "Invalid value <redacted> for security.private_key" in out
    assert malformed not in out + err
    assert config.security.private_key == b""


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_cli_malformed_encoded_value_exits_without_writing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    malformed = "0xNOTHEX"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "meshtastic",
            "--host",
            "meshtastic.local",
            "--set",
            "security.private_key",
            malformed,
        ],
    )
    interface, node = _mock_tcp_interface_with_channels()

    with patch("meshtastic.tcp_interface.TCPInterface", return_value=interface):
        with pytest.raises(SystemExit) as exc_info:
            main()

    assert exc_info.value.code == 1
    node.writeConfig.assert_not_called()
    out, err = capsys.readouterr()
    assert "security.private_key: invalid value <redacted>" in err
    assert malformed not in out + err
    assert "Traceback" not in out + err


@pytest.mark.unit
def test_set_pref_repeated_failure_does_not_partially_mutate(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Repeated scalar validation must complete on a copy before mutation."""
    config = localonly_pb2.LocalConfig()
    config.lora.ignore_incoming.append(123)

    assert setPref(config, "lora.ignore_incoming", "not-a-number") is False

    assert list(config.lora.ignore_incoming) == [123]
    out, err = capsys.readouterr()
    assert "expected integer" in out
    assert "Adding 'not-a-number'" not in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_repeated_list_converts_entries_by_field_type() -> None:
    """Repeated list entries decode through the destination field descriptor."""
    config = localonly_pb2.LocalConfig()
    config.lora.ignore_incoming.append(123)

    assert setPref(config, "lora.ignore_incoming", ["0x10", 5]) is True

    assert list(config.lora.ignore_incoming) == [16, 5]


@pytest.mark.unit
def test_set_pref_invalid_repeated_list_is_atomic(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A bad converted list element must not partially replace the live container."""
    config = localonly_pb2.LocalConfig()
    config.lora.ignore_incoming.append(123)

    assert setPref(config, "lora.ignore_incoming", ["456", "not-a-number"]) is False

    assert list(config.lora.ignore_incoming) == [123]
    out, err = capsys.readouterr()
    assert "expected integer" in out
    assert err == ""


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_cli_invalid_repeated_value_exits_without_mutation_or_write(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "meshtastic",
            "--host",
            "meshtastic.local",
            "--set",
            "lora.ignore_incoming",
            "not-a-number",
        ],
    )
    interface, node = _mock_tcp_interface_with_channels()
    node.localConfig.lora.ignore_incoming.append(123)

    with patch("meshtastic.tcp_interface.TCPInterface", return_value=interface):
        with pytest.raises(SystemExit) as exc_info:
            main()

    assert exc_info.value.code == 1
    assert list(node.localConfig.lora.ignore_incoming) == [123]
    node.writeConfig.assert_not_called()
    out, err = capsys.readouterr()
    assert "expected integer" in err
    assert "Traceback" not in out + err


@pytest.mark.unit
def test_set_pref_enforces_schema_metadata_numeric_bounds(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Schema presentation bounds reject values the firmware would reject."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.hop_limit", "8") is False
    assert config.lora.hop_limit == 0

    out, err = capsys.readouterr()
    assert "Invalid value 8 for lora.hop_limit; expected between 0 and 7." in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_enforces_expanded_schema_metadata_bounds(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Bounds added by later upstream annotation expansions activate too."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.tx_power", "37") is False
    assert config.lora.tx_power == 0

    out, err = capsys.readouterr()
    assert "Invalid value 37 for lora.tx_power; expected between 0 and 36." in out
    assert err == ""


@pytest.mark.unit
@pytest.mark.parametrize("value", ("0", "7"))
def test_set_pref_accepts_schema_metadata_boundaries(value: str) -> None:
    """Inclusive schema bounds remain valid preference values."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.hop_limit", value) is True
    assert config.lora.hop_limit == int(value)


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_cli_out_of_metadata_bounds_exits_without_writing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI preflight rejects out-of-range metadata values before device writes."""
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "meshtastic",
            "--host",
            "meshtastic.local",
            "--set",
            "lora.hop_limit",
            "8",
        ],
    )
    interface, node = _mock_tcp_interface_with_channels()

    with patch("meshtastic.tcp_interface.TCPInterface", return_value=interface):
        with pytest.raises(SystemExit) as exc_info:
            main()

    assert exc_info.value.code == 1
    node.writeConfig.assert_not_called()
    out, err = capsys.readouterr()
    assert "expected between 0 and 7" in err
    assert "Traceback" not in out + err


@pytest.mark.unit
def test_metadata_bounds_use_fatal_preflight_policy() -> None:
    """Configure preflight receives bounds failures through the shared fatal path."""
    from meshtastic.cli.preference_runtime import (
        PreferenceValueError,
        fatal_preference_value_errors,
    )

    config = localonly_pb2.LocalConfig()

    with fatal_preference_value_errors():
        with pytest.raises(PreferenceValueError, match=r"expected between 0 and 7"):
            setPref(config, "lora.hop_limit", "8")

    assert config.lora.hop_limit == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    ("metadata", "value", "expected"),
    (
        (_SchemaMetadata(min_value=1.0), "0", "at least 1"),
        (_SchemaMetadata(max_value=1.0), "2", "at most 1"),
    ),
)
def test_set_pref_reports_one_sided_metadata_bounds(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    metadata: _SchemaMetadata,
    value: str,
    expected: str,
) -> None:
    """One-sided schema bounds retain precise validation diagnostics."""
    monkeypatch.setattr(
        preference_runtime, "_get_field_metadata", lambda _field: metadata
    )
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "power.adc_multiplier_override", value) is False

    out, err = capsys.readouterr()
    assert expected in out
    assert err == ""


@pytest.mark.unit
@pytest.mark.parametrize(
    ("metadata", "value"),
    (
        (_SchemaMetadata(min_value=0.0, max_value=1.0), "nan"),
        (_SchemaMetadata(min_value=0.0), "inf"),
        (_SchemaMetadata(max_value=1.0), "-inf"),
    ),
)
def test_set_pref_rejects_non_finite_values_for_bounded_float_fields(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    metadata: _SchemaMetadata,
    value: str,
) -> None:
    """NaN and infinities cannot bypass finite schema presentation bounds."""
    monkeypatch.setattr(
        preference_runtime, "_get_field_metadata", lambda _field: metadata
    )
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "power.adc_multiplier_override", value) is False
    assert config.power.adc_multiplier_override == 0.0

    out, err = capsys.readouterr()
    assert "Invalid value" in out
    assert "power.adc_multiplier_override" in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_enforces_firmware_string_size_limits(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Encoded string length beyond the firmware limit is rejected."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "network.wifi_ssid", "x" * 33) is False
    assert config.network.wifi_ssid == ""

    out, err = capsys.readouterr()
    assert "encoded length 33 bytes exceeds the firmware limit of 32 bytes" in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_accepts_firmware_string_size_boundary(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A string exactly filling the firmware capacity is accepted."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "network.wifi_ssid", "x" * 32) is True
    assert config.network.wifi_ssid == "x" * 32


@pytest.mark.unit
def test_set_pref_measures_utf8_bytes_not_code_points(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Multi-byte characters count as their encoded byte length."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "network.ntp_server", "é" * 33) is False
    assert config.network.ntp_server == ""

    out, _ = capsys.readouterr()
    assert "encoded length 66 bytes exceeds the firmware limit of 32 bytes" in out


@pytest.mark.unit
def test_set_pref_enforces_repeated_entry_count(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Repeated assignments beyond the firmware count limit are rejected."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.ignore_incoming", "1,2,3,4") is False
    assert list(config.lora.ignore_incoming) == []

    out, err = capsys.readouterr()
    assert "4 entries exceeds the firmware limit of 3" in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_accepts_repeated_entry_count_boundary(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A repeated assignment filling the firmware count is accepted."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.ignore_incoming", "1,2,3") is True
    assert list(config.lora.ignore_incoming) == [1, 2, 3]


@pytest.mark.unit
def test_set_pref_enforces_firmware_string_size_limit_verbatim(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Numeric-looking strings are size-checked verbatim on string fields."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "network.ntp_server", "1" * 33) is False
    assert config.network.ntp_server == ""

    out, err = capsys.readouterr()
    assert "encoded length 33 bytes exceeds the firmware limit of 32 bytes" in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_accepts_firmware_string_size_limit_verbatim_boundary() -> None:
    """A numeric-looking string at the usable nanopb boundary still assigns."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "network.ntp_server", "1" * 32) is True
    assert config.network.ntp_server == "1" * 32


@pytest.mark.unit
def test_set_pref_enforces_repeated_element_size(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Oversized elements in repeated assignments are rejected."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "security.admin_key", [b"x" * 33]) is False
    assert list(config.security.admin_key) == []

    out, err = capsys.readouterr()
    assert (
        "element encoded length 33 bytes exceeds the firmware limit of 32 bytes" in out
    )
    assert err == ""


@pytest.mark.unit
def test_set_pref_accepts_repeated_element_size_boundary(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Repeated byte elements filling the firmware capacity are accepted."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "security.admin_key", [b"x" * 32]) is True
    assert list(config.security.admin_key) == [b"x" * 32]


@pytest.mark.unit
def test_set_pref_rejects_unencodable_utf8_string(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Strings with lone surrogates are rejected instead of mis-measured."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "network.wifi_ssid", "ab\ud800cd") is False
    assert config.network.wifi_ssid == ""

    out, err = capsys.readouterr()
    assert "not encodable as UTF-8" in out
    assert err == ""


def test_set_pref_warns_once_for_deprecated_field(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Writing a deprecated field warns once per process but still assigns."""
    from meshtastic.cli import preference_runtime

    monkeypatch.setattr(preference_runtime, "_DEPRECATED_FIELD_WARNINGS", set())
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "device.serial_enabled", "true") is True
    assert config.device.serial_enabled is True
    out, _ = capsys.readouterr()
    assert "Warning: device.serial_enabled is deprecated" in out

    capsys.readouterr()
    assert setPref(config, "device.serial_enabled", "false") is True
    out, _ = capsys.readouterr()
    assert "deprecated" not in out


@pytest.mark.unit
def test_deprecated_warning_reporter_failure_is_advisory(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed warning reporter cannot fail or consume a successful write."""
    from meshtastic import __main__ as main_module
    from meshtastic.cli import preference_runtime

    monkeypatch.setattr(preference_runtime, "_DEPRECATED_FIELD_WARNINGS", set())
    original_cli_print = main_module._cli_print

    def flaky_cli_print(message: str, *, force: bool = False) -> None:
        if "deprecated" in message:
            raise RuntimeError("synthetic warning reporter failure")
        original_cli_print(message, force=force)

    monkeypatch.setattr(main_module, "_cli_print", flaky_cli_print)
    config = localonly_pb2.LocalConfig()

    assert main_module.setPref(config, "device.serial_enabled", "true") is True
    assert config.device.serial_enabled is True
    assert "device.serial_enabled" not in preference_runtime._DEPRECATED_FIELD_WARNINGS

    monkeypatch.setattr(main_module, "_cli_print", original_cli_print)
    assert main_module.setPref(config, "device.serial_enabled", "false") is True
    out, err = capsys.readouterr()
    assert "Warning: device.serial_enabled is deprecated" in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_does_not_warn_for_undeprecated_field(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fields without a deprecation marker assign without a warning."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.hop_limit", "3") is True

    out, _ = capsys.readouterr()
    assert "deprecated" not in out


@pytest.mark.unit
def test_set_pref_no_warning_for_rejected_deprecated_value(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected value on a deprecated field does not consume the warning."""
    from meshtastic.cli import preference_runtime

    monkeypatch.setattr(preference_runtime, "_DEPRECATED_FIELD_WARNINGS", set())
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "display.gps_format", "NOSUCH_FORMAT") is False

    out, _ = capsys.readouterr()
    assert "deprecated" not in out


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw",
    (
        "1_000",
        " 12",
        "١٢٣",
        "1e3",
        "3.0",
        "true",
        "t",
        "yes",
        "no",
        "base64:QUJD",
        "0x",
        "0xZZ",
        "",
        "abc",
    ),
)
def test_set_pref_rejects_non_plain_integer_forms(
    raw: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Integer fields accept only plain decimals and 0x-prefixed hex."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.hop_limit", raw) is False
    assert config.lora.hop_limit == 0

    out, err = capsys.readouterr()
    assert f"Invalid value {raw!r} for lora.hop_limit; expected integer." in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_decodes_decimal_with_leading_zeros(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Leading zeros still parse as decimal on an integer field."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.bandwidth", "0123") is True
    assert config.lora.bandwidth == 123

    out, _ = capsys.readouterr()
    assert "Set lora.bandwidth to 0123" in out


@pytest.mark.unit
def test_set_pref_decodes_case_insensitive_hex(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Hex digits and the 0x prefix parse in either case."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.bandwidth", "0X1f") is True
    assert config.lora.bandwidth == 31


@pytest.mark.unit
def test_set_pref_accepts_signed_decimal_forms(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Signed fields accept sign-prefixed decimal input."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.tx_power", "+5") is True
    assert config.lora.tx_power == 5


@pytest.mark.unit
@pytest.mark.parametrize("raw", (True, 3.0, b"\x01"))
def test_set_pref_refuses_typed_non_int_on_integer_fields(
    raw: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Typed bools, floats and bytes are refused before assignment."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.hop_limit", raw) is False
    assert config.lora.hop_limit == 0

    out, err = capsys.readouterr()
    assert "Invalid value" in out
    assert "expected integer" in out
    assert err == ""


@pytest.mark.unit
@pytest.mark.parametrize("value", (2**32, str(2**32)))
def test_set_pref_enforces_full_protobuf_integer_width(
    value: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A uint32 field refuses 2**32 with the full width range reported."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "power.ls_secs", value) is False
    assert config.power.ls_secs == 0

    out, err = capsys.readouterr()
    assert (
        f"Invalid value {value!r} for power.ls_secs; "
        "expected between 0 and 4294967295." in out
    )
    assert err == ""


@pytest.mark.unit
def test_set_pref_accepts_full_protobuf_integer_boundary(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A uint32 field accepts 2**32 - 1."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "power.ls_secs", 2**32 - 1) is True
    assert config.power.ls_secs == 2**32 - 1


@pytest.mark.unit
@pytest.mark.parametrize("raw", (65536, "65536", "0x10000"))
def test_set_pref_enforces_firmware_integer_width(
    raw: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The 16-bit firmware width refuses values beyond 65535 in every form."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.bandwidth", raw) is False
    assert config.lora.bandwidth == 0

    out, err = capsys.readouterr()
    assert "Invalid value" in out
    assert "expected between 0 and 65535" in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_accepts_firmware_integer_width_boundary(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A 16-bit-width field accepts 65535."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.bandwidth", 65535) is True
    assert config.lora.bandwidth == 65535


@pytest.mark.unit
@pytest.mark.parametrize("raw", (128, "128", -129, "-129"))
def test_set_pref_enforces_firmware_width_on_signed_field(
    raw: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The 8-bit firmware width diagnostic fires before presentation bounds."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.tx_power", raw) is False
    assert config.lora.tx_power == 0

    out, err = capsys.readouterr()
    assert "Invalid value" in out
    assert "expected between -128 and 127" in out
    assert err == ""


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        ("0x10, 5", [16, 5]),
        ("0x7c5a37e0", [2086287328]),
    ),
)
def test_set_pref_repeated_accepts_hex_forms(
    raw: str,
    expected: list[int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Comma-separated and single hex values decode per element."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.ignore_incoming", raw) is True

    assert list(config.lora.ignore_incoming) == expected


@pytest.mark.unit
def test_set_pref_repeated_refused_final_element_is_atomic(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A refused last element rejects the whole edit and names the offender."""
    config = localonly_pb2.LocalConfig()
    config.lora.ignore_incoming.append(123)
    before = config.SerializeToString()

    assert setPref(config, "lora.ignore_incoming", ["0x10", "zz"]) is False

    assert config.SerializeToString() == before
    out, err = capsys.readouterr()
    assert "Invalid value 'zz' for lora.ignore_incoming; expected integer." in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_repeated_comma_refused_element_is_atomic(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A refused comma token rejects the whole edit and names the token."""
    config = localonly_pb2.LocalConfig()
    config.lora.ignore_incoming.append(123)
    before = config.SerializeToString()

    assert setPref(config, "lora.ignore_incoming", "0x10, 1_000") is False

    assert config.SerializeToString() == before
    out, err = capsys.readouterr()
    assert "Invalid value '1_000' for lora.ignore_incoming; expected integer." in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_repeated_width_violation_reports_element(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A repeated element beyond the firmware width names field and element."""
    config = localonly_pb2.LocalConfig()
    before = config.SerializeToString()

    assert setPref(config, "power.ocv", [3000, 65536]) is False

    assert config.SerializeToString() == before
    out, err = capsys.readouterr()
    assert "Invalid value 65536 for power.ocv; expected between 0 and 65535." in out
    assert err == ""


@pytest.mark.unit
def test_set_pref_single_value_appends_after_conversion_and_deduplicates(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A converted single value appends and deduplicates by converted value."""
    config = localonly_pb2.LocalConfig()

    assert setPref(config, "lora.ignore_incoming", "0x7c5a37e0") is True
    assert setPref(config, "lora.ignore_incoming", "0x7C5A37E0") is True

    assert list(config.lora.ignore_incoming) == [2086287328]


@pytest.mark.unit
@pytest.mark.parametrize("raw", (0, "0"))
def test_set_pref_scalar_zero_clears_repeated_list(
    raw: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Scalar zero in typed and string form is the explicit clear."""
    config = localonly_pb2.LocalConfig()
    config.lora.ignore_incoming.append(123)

    assert setPref(config, "lora.ignore_incoming", raw) is True

    assert list(config.lora.ignore_incoming) == []
    out, _ = capsys.readouterr()
    assert "Clearing ignore_incoming list" in out


@pytest.mark.unit
def test_set_pref_zero_list_is_an_ordinary_assignment(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A list containing zero assigns instead of clearing."""
    config = localonly_pb2.LocalConfig()
    config.lora.ignore_incoming.append(123)

    assert setPref(config, "lora.ignore_incoming", [0]) is True

    assert list(config.lora.ignore_incoming) == [0]
    out, _ = capsys.readouterr()
    assert "Clearing ignore_incoming list" not in out


@pytest.mark.unit
def test_set_pref_converted_zero_element_does_not_trigger_clear(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A list whose first element converts to zero is still an assignment."""
    config = localonly_pb2.LocalConfig()
    config.lora.ignore_incoming.append(123)

    assert setPref(config, "lora.ignore_incoming", ["0x0", 5]) is True

    assert list(config.lora.ignore_incoming) == [0, 5]
    out, _ = capsys.readouterr()
    assert "Clearing ignore_incoming list" not in out


@pytest.mark.unit
def test_fatal_integer_element_refusal_keeps_range_diagnostic() -> None:
    """Preflight does not replace an element refusal with a generic list error."""
    config = localonly_pb2.LocalConfig()
    config.power.ocv.append(3000)
    before = config.SerializeToString()
    with (
        preference_runtime.fatal_preference_value_errors(),
        pytest.raises(preference_runtime.PreferenceValueError) as caught,
    ):
        setPref(config, "power.ocv", [4000, 65536])
    assert "Invalid value 65536 for power.ocv; expected between 0 and 65535." in str(
        caught.value
    )
    assert config.SerializeToString() == before


@pytest.mark.unit
def test_huge_decimal_scalar_refusal_returns_false() -> None:
    """The public setPref compatibility shim still returns bool on refusal."""
    config = localonly_pb2.LocalConfig()
    config.power.ls_secs = 42
    before = config.SerializeToString()
    assert setPref(config, "power.ls_secs", "9" * 5000) is False
    assert config.SerializeToString() == before


@pytest.mark.unit
@pytest.mark.parametrize("repeated", (False, True))
def test_oversized_typed_integer_refusal_returns_false(repeated: bool) -> None:
    """A rejected typed integer must not raise while formatting its diagnostic."""
    config = localonly_pb2.LocalConfig()
    config.power.ls_secs = 42
    config.lora.ignore_incoming.append(42)
    before = config.SerializeToString()
    huge = 10**5000
    if repeated:
        assert setPref(config, "lora.ignore_incoming", [16, huge]) is False
    else:
        assert setPref(config, "power.ls_secs", huge) is False
    assert config.SerializeToString() == before
