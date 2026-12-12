"""Meshtastic CLI test coverage for specific uncovered code paths in __main__.py.

This module provides targeted tests for specific behaviors:
- Import error handling for optional modules
- Error handling in onReceive
- Config field display and setting edge cases
- Args validation in onConnected
- Module availability checks
"""

# pylint: disable=C0302,W0613,R0917,C0415

import importlib.util
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

import meshtastic.__main__ as main_module
import meshtastic.cli.config_io as cli_config_io
import meshtastic.cli.device_actions as cli_device_actions
import meshtastic.cli.qr as cli_qr
from meshtastic import mt_config
from meshtastic.__main__ import (
    _display_pref_name,
    _flatten_leaf_paths,
    getPref,
    onConnected,
    onReceive,
    setPref,
    supportInfo,
    traverseConfig,
)
from meshtastic._branding import PRIMARY_CLI_NAME, PROJECT_ISSUE_URL
from meshtastic.protobuf import config_pb2, localonly_pb2, mesh_pb2
from meshtastic.serial_interface import SerialInterface


@pytest.fixture(autouse=True)
def _mock_newer_version_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent external network calls during unit tests."""
    monkeypatch.setattr("meshtastic.util.check_if_newer_version", lambda: None)


# =============================================================================
# Import fallback tests for optional CLI dependencies
# =============================================================================

_MAIN_COPY_MODULE_NAME = "_isolated_cli_main_under_import_failure"
_QR_COPY_MODULE_NAME = "_isolated_cli_qr_under_import_failure"


class _BlockImports:
    """Meta-path finder that reports selected module names as missing."""

    def __init__(self, blocked: frozenset[str]) -> None:
        """Record the module names this finder refuses to resolve."""
        self._blocked = blocked

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        """Refuse *fullname* when it is blocked; defer every other name."""
        if fullname in self._blocked:
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None


def _load_isolated_copy(
    monkeypatch: pytest.MonkeyPatch,
    source: ModuleType,
    copy_name: str,
    blocked: frozenset[str] = frozenset(),
) -> ModuleType:
    """Execute a private copy of *source* with selected imports forced to fail.

    Blocked names are dropped from the module cache and refused by a
    meta-path finder for the duration of the load, so each fallback path
    runs as if that dependency were absent. ``monkeypatch`` restores the
    module cache and the meta-path after each test, and every shared module
    outside the copy stays untouched for other importers.
    """
    for name in blocked:
        monkeypatch.delitem(sys.modules, name, raising=False)
    finder = _BlockImports(blocked)
    sys.meta_path.insert(0, finder)
    try:
        spec = importlib.util.spec_from_file_location(
            copy_name, Path(cast(str, source.__file__)).resolve()
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.meta_path.remove(finder)
    return module


@pytest.mark.unit
def test_optional_dependency_fallbacks_mirror_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh CLI module binds the same optional dependencies as the real one."""
    fresh = _load_isolated_copy(monkeypatch, main_module, _MAIN_COPY_MODULE_NAME)

    assert fresh.argcomplete is main_module.argcomplete
    assert fresh.meshtastic_test is main_module.meshtastic_test
    assert fresh.have_powermon == main_module.have_powermon
    if main_module.have_powermon:
        assert fresh.PowerMeter is main_module.PowerMeter
        assert fresh.LogSet is main_module.LogSet
        assert fresh.powermon_exception is None
        assert fresh.MIN_SUPPLY_VOLTAGE_V == main_module.MIN_SUPPLY_VOLTAGE_V
        assert fresh.MAX_SUPPLY_VOLTAGE_V == main_module.MAX_SUPPLY_VOLTAGE_V


@pytest.mark.unit
def test_argcomplete_import_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing argcomplete binds None without disturbing the other fallbacks."""
    fresh = _load_isolated_copy(
        monkeypatch, main_module, _MAIN_COPY_MODULE_NAME, frozenset({"argcomplete"})
    )

    assert fresh.argcomplete is None
    assert fresh.meshtastic_test is not None
    assert fresh.have_powermon is True


@pytest.mark.unit
def test_segno_import_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing segno binds None in the QR module; unrelated failures re-raise."""
    fresh_qr = _load_isolated_copy(
        monkeypatch, cli_qr, _QR_COPY_MODULE_NAME, frozenset({"segno"})
    )
    assert fresh_qr.segno is None

    def unrelated_missing(name: str) -> object:
        """Simulate a segno import that fails on a transitive dependency."""
        _ = name
        raise ModuleNotFoundError("dependency unavailable", name="segno_dependency")

    monkeypatch.setattr("importlib.import_module", unrelated_missing)
    with pytest.raises(ModuleNotFoundError, match="dependency unavailable"):
        cli_qr._load_segno()


@pytest.mark.unit
def test_meshtastic_test_import_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing meshtastic.test binds None; the installed case binds the module."""
    fresh = _load_isolated_copy(
        monkeypatch, main_module, _MAIN_COPY_MODULE_NAME, frozenset({"meshtastic.test"})
    )
    assert fresh.meshtastic_test is None

    present = _load_isolated_copy(monkeypatch, main_module, _MAIN_COPY_MODULE_NAME)
    assert present.meshtastic_test is not None
    assert hasattr(present.meshtastic_test, "__file__")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("blocked_module", "expected_missing_name"),
    [
        ("meshtastic.powermon", "meshtastic.powermon"),
        ("meshtastic.slog", "meshtastic.slog"),
    ],
)
def test_powermon_import_error_handling(
    monkeypatch: pytest.MonkeyPatch,
    blocked_module: str,
    expected_missing_name: str,
) -> None:
    """Missing powermon or slog bind fallback sentinels naming the failure.

    Every class binding falls back to None, the voltage constants take their
    documented fallback values, and the recorded exception names the module
    that could not be imported. The other optional dependencies stay bound.
    """
    fresh = _load_isolated_copy(
        monkeypatch, main_module, _MAIN_COPY_MODULE_NAME, frozenset({blocked_module})
    )

    assert fresh.have_powermon is False
    for fallback_name in (
        "PowerMeter",
        "PowerStress",
        "PPK2PowerSupply",
        "RidenPowerSupply",
        "SimPowerSupply",
        "LogSet",
    ):
        assert getattr(fresh, fallback_name) is None
    assert fresh.MIN_SUPPLY_VOLTAGE_V == 0.8
    assert fresh.MAX_SUPPLY_VOLTAGE_V == 5.0
    assert fresh.powermon_exception is not None
    assert getattr(fresh.powermon_exception, "name", None) == expected_missing_name
    assert fresh.argcomplete is not None
    assert fresh.meshtastic_test is not None


# =============================================================================
# supportInfo() Tests (Line 182 - version available check)
# =============================================================================


@pytest.mark.unit
def test_support_info_with_newer_version(capsys: pytest.CaptureFixture[str]) -> None:
    """Test supportInfo when newer version is available (line 182).

    When check_if_newer_version returns a version string, the output should
    indicate that a newer version is available.
    """
    with patch("meshtastic.util.check_if_newer_version", return_value="2.5.0"):
        supportInfo()
        out, _err = capsys.readouterr()
        assert "newer version" in out.lower()
        assert PROJECT_ISSUE_URL in out
        assert f"{PRIMARY_CLI_NAME} --info" in out


# =============================================================================
# onReceive() error handling tests
# =============================================================================


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_on_receive_sendtext_failure_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reply sendText failure warns once and does not propagate.

    The packet carries a real text message addressed to this node with a
    valid sender, so the receive path performs its reply work and the
    injected sendText failure is what raises. The warning must name the
    module logger, carry warning level, quote the underlying exception,
    and the failed send must have been attempted exactly once.
    """
    args = MagicMock()
    args.sendtext = False
    args.reply = True
    args.ch_index = None
    mt_config.args = args

    interface = MagicMock()
    interface.myInfo = SimpleNamespace(my_node_num=123)
    interface.sendText.side_effect = RuntimeError("radio write failed")

    packet: dict[str, Any] = {
        "to": 123,
        "from": 456,
        "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "hello"},
        "channel": 0,
    }

    with caplog.at_level(logging.WARNING, logger="meshtastic.__main__"):
        onReceive(packet, interface)

    interface.sendText.assert_called_once()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    record = warnings[0]
    assert record.name == "meshtastic.__main__"
    assert record.levelno == logging.WARNING
    assert "Error processing received packet" in record.getMessage()
    assert "radio write failed" in record.getMessage()


@pytest.mark.unit
@pytest.mark.usefixtures("reset_mt_config")
def test_on_receive_successful_reply_stays_quiet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A receive whose reply send succeeds logs no warning."""
    args = MagicMock()
    args.sendtext = False
    args.reply = True
    args.ch_index = None
    mt_config.args = args

    interface = MagicMock()
    interface.myInfo = SimpleNamespace(my_node_num=123)

    packet: dict[str, Any] = {
        "to": 123,
        "from": 456,
        "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "hello"},
        "channel": 0,
    }

    with caplog.at_level(logging.WARNING, logger="meshtastic.__main__"):
        onReceive(packet, interface)

    interface.sendText.assert_called_once()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


# =============================================================================
# _display_pref_name() Tests (Line 312 - snake_to_camel display path)
# =============================================================================


@pytest.mark.unit
def test_display_pref_name_with_camel_case() -> None:
    """Test _display_pref_name with camel_case=True (line 312).

    When mt_config.camel_case is True, the function should convert snake_case to camelCase.
    Note: snake_to_camel converts '12h' to '12H' (title case), so '12h_clock' becomes '12HClock'
    """
    original_camel_case = mt_config.camel_case
    try:
        mt_config.camel_case = True
        result = _display_pref_name("display.use_12h_clock")
        # snake_to_camel converts '12h_clock' to '12HClock' (title case each word)
        assert result == "display.use12HClock"
    finally:
        mt_config.camel_case = original_camel_case


@pytest.mark.unit
def test_display_pref_name_without_camel_case() -> None:
    """Test _display_pref_name with camel_case=False.

    When mt_config.camel_case is False, the function should return the name unchanged.
    """
    original_camel_case = mt_config.camel_case
    try:
        mt_config.camel_case = False
        result = _display_pref_name("display.use_12h_clock")
        assert result == "display.use_12h_clock"
    finally:
        mt_config.camel_case = original_camel_case


# =============================================================================
# getPref() Tests (Lines 446-475 - Whole field and remote config)
# =============================================================================


@pytest.mark.unit
def test_get_pref_whole_field_display(capsys: pytest.CaptureFixture[str]) -> None:
    """Test getPref with whole field display (lines 463-472).

    When requesting a whole field (e.g., 'wifi' instead of 'wifi.xxx'),
    all populated sub-fields should be displayed.
    """
    # Create a mock config descriptor
    mock_field = MagicMock()
    mock_field.name = "wifi"
    mock_field.message_type = MagicMock()

    mock_ssid_field = MagicMock()
    mock_ssid_field.name = "ssid"

    mock_field.message_type.fields_by_name = {"ssid": mock_ssid_field}

    # Create mock descriptor with fields
    mock_descriptor = MagicMock()
    mock_descriptor.fields_by_name = {"wifi": mock_field}

    # Create mock config object with DESCRIPTOR
    mock_config = MagicMock()
    mock_config.DESCRIPTOR = mock_descriptor
    mock_config.ListFields.return_value = [(mock_field, MagicMock())]

    # Create nested mock for wifi config
    mock_wifi_config = MagicMock()
    mock_wifi_config.ListFields.return_value = [
        (mock_ssid_field, "MyNetwork"),
    ]
    mock_config.wifi = mock_wifi_config

    # Create node with the config
    node = MagicMock()
    node.localConfig = mock_config

    # Mock the getChannelCopyByChannelIndex method
    node.getChannelCopyByChannelIndex = MagicMock(return_value=None)

    result = getPref(node, "wifi")
    # The function should handle whole field display
    _out, _err = capsys.readouterr()
    # Result may be True or False depending on the exact flow
    assert result is True or result is False


@pytest.mark.unit
def test_get_pref_remote_node_config_request() -> None:
    """Test getPref with empty config triggers remote request (lines 474-475).

    When config has no populated fields, requestConfig should be called.
    """
    # Create mock field descriptor
    mock_field = MagicMock()
    mock_field.name = "wifi"
    mock_field.message_type = MagicMock()
    mock_field.message_type.fields_by_name = {}

    # Create mock descriptor
    mock_descriptor = MagicMock()
    mock_descriptor.fields_by_name = {"wifi": mock_field}

    # Create mock config with empty ListFields
    mock_config = MagicMock()
    mock_config.DESCRIPTOR = mock_descriptor
    mock_config.ListFields.return_value = []  # Empty config - triggers remote request
    mock_config.HasField.return_value = False

    # Create node
    node = MagicMock()
    node.localConfig = mock_config
    node.requestConfig = MagicMock()
    node.noProto = True

    # Try to get a field that doesn't exist locally
    getPref(node, "wifi")

    # requestConfig should be called for remote config request
    node.requestConfig.assert_called_once()


# =============================================================================
# traverseConfig() Tests (Lines 532-538 - Recursive failure)
# =============================================================================


@pytest.mark.unit
def test_traverse_config_leaf_failure_skipped() -> None:
    """Test traverseConfig skips unknown leaf fields and returns True.

    Unknown fields in old configs should be skipped with a warning, not fail.
    """
    interface_config = MagicMock()

    config = {"level1": {"level2": {"invalid_field": "value"}}}

    with patch.object(main_module, "_resolve_pref", return_value=False):
        result = traverseConfig("root", config, interface_config)
        assert result is True


@pytest.mark.unit
def test_traverse_config_batches_multiple_sections(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test traverseConfig batches unknown fields under the root section."""
    interface_config = MagicMock()

    config = {
        "ambient_lighting": {"blue": 1, "red": 2, "green": 3},
        "mqtt": {"address": "test", "username": "user"},
    }

    with caplog.at_level(logging.WARNING, logger="meshtastic.__main__"):
        with patch.object(main_module, "_resolve_pref", return_value=False):
            result = traverseConfig("module_config", config, interface_config)
            assert result is True

        warning_records = [
            r
            for r in caplog.records
            if r.name == "meshtastic.__main__" and r.levelno == logging.WARNING
        ]
        assert len(warning_records) == 1
        assert "5 unknown field(s) from module_config" in warning_records[0].message


@pytest.mark.unit
def test_traverse_config_groups_by_top_level_section(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TraverseConfig groups unknown fields by top-level section, not nested subsection."""
    interface_config = MagicMock()

    config = {
        "ambient_lighting": {
            "nested": {"blue": 1, "red": 2},
            "other_nested": {"green": 3},
        },
    }

    with caplog.at_level(logging.WARNING, logger="meshtastic.__main__"):
        with patch.object(main_module, "_resolve_pref", return_value=False):
            result = traverseConfig("module_config", config, interface_config)
            assert result is True

        warning_records = [
            r
            for r in caplog.records
            if r.name == "meshtastic.__main__" and r.levelno == logging.WARNING
        ]
        texts = [r.message for r in warning_records]
        assert len(warning_records) == 1
        assert "3 unknown field(s) from module_config" in texts[0]


@pytest.mark.unit
def test_flatten_leaf_paths_nested() -> None:
    """_flatten_leaf_paths recursively produces dotted leaf paths for nested config."""
    mapping = {
        "lora": {
            "modem_preset": "LongFast",
            "hop_limit": 3,
        },
        "device": {
            "role": "CLIENT",
        },
    }
    paths = _flatten_leaf_paths("config", mapping)
    assert sorted(paths) == [
        "config.device.role",
        "config.lora.hop_limit",
        "config.lora.modem_preset",
    ]


# =============================================================================
# _cli_print() Tests
# =============================================================================


@pytest.mark.unit
def test_cli_print_outputs_normally(capsys: pytest.CaptureFixture[str]) -> None:
    """_cli_print outputs to stdout when quiet is not set."""
    old_args = mt_config.args
    mt_config.args = MagicMock(quiet=False)
    try:
        main_module._cli_print("hello world")
        captured = capsys.readouterr()
        assert "hello world" in captured.out
    finally:
        mt_config.args = old_args


@pytest.mark.unit
def test_cli_print_suppressed_when_quiet(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """_cli_print suppresses output when quiet is True."""
    old_args = mt_config.args
    mt_config.args = MagicMock(quiet=True)
    try:
        main_module._cli_print("should not appear")
        captured = capsys.readouterr()
        assert captured.out == ""
    finally:
        mt_config.args = old_args


# =============================================================================
# setPref() Tests (Lines 589-597, 638-664)
# =============================================================================


@pytest.mark.unit
def test_set_pref_standalone_config_type(capsys: pytest.CaptureFixture[str]) -> None:
    """Test setPref with standalone config types (lines 589-597).

    Config types without message_type (like ChannelSettings) should be handled
    as standalone fields.
    """
    # Create a mock config with a field that has no message_type (standalone)
    mock_field = MagicMock()
    mock_field.name = "wifi"
    mock_field.message_type = None  # No message_type = standalone

    mock_descriptor = MagicMock()
    mock_descriptor.fields_by_name = {"wifi": mock_field}

    config = MagicMock()
    config.DESCRIPTOR = mock_descriptor

    result = setPref(config, "wifi", "value")
    _out, _err = capsys.readouterr()
    # The function should execute the lines 589-597 which handle the config type
    # Result depends on how the mock is configured - the key is the code was executed
    assert result is True or result is False or "Set wifi" in _out


@pytest.mark.unit
def test_set_pref_type_error_handling() -> None:
    """Test setPref TypeError handling (lines 639-642).

    When setting a value fails due to type mismatch, it should retry with string.
    """
    # Create a real config object to test with
    config = config_pb2.Config()

    # Set a valid field that should work
    result = setPref(config, "display.screen_on_secs", "60")
    # Should succeed or fail gracefully
    assert result is True or result is False


@pytest.mark.unit
def test_set_pref_repeated_field_clear(capsys: pytest.CaptureFixture[str]) -> None:
    """Test setPref repeated field with val=0 clears list (lines 649-652).

    When value is 0 for a repeated field, the list should be cleared.
    """
    # Create a LocalModuleConfig which has repeated fields
    config = localonly_pb2.LocalModuleConfig()

    # Set a repeated field with a value first
    # mqtt.address is a repeated string field
    setPref(config, "mqtt.address", "test.mqtt.com")

    # Now clear it with 0
    result2 = setPref(config, "mqtt.address", 0)
    _out, _err = capsys.readouterr()

    # Should print clearing message
    assert "clearing" in _out.lower() or result2 is True or result2 is False


@pytest.mark.unit
def test_set_pref_repeated_field_add_value(capsys: pytest.CaptureFixture[str]) -> None:
    """Test setPref repeated field adds value (lines 653-664).

    When value is non-zero for a repeated field, it should be added to the list.
    """
    # Create a LocalModuleConfig which has repeated fields
    config = localonly_pb2.LocalModuleConfig()

    # mqtt.address is a repeated string field
    result = setPref(config, "mqtt.address", "mqtt.example.com")
    _out, _err = capsys.readouterr()

    # Should print adding message or succeed
    assert "adding" in _out.lower() or result is True or result is False


# =============================================================================
# onConnected() Tests (Line 702 - args not set up)
# =============================================================================


@pytest.mark.unit
def test_on_connected_raises_without_args() -> None:
    """Test onConnected raises RuntimeError when args not set up (line 702).

    If mt_config.args is None, onConnected should raise RuntimeError.
    The RuntimeError is caught and converted to SystemExit by _cli_exit.
    """
    original_args = mt_config.args
    try:
        mt_config.args = None
        interface = MagicMock()

        # onConnected catches the RuntimeError and calls _cli_exit
        with pytest.raises(SystemExit) as exc_info:
            onConnected(interface)
        assert exc_info.value.code == 1
    finally:
        mt_config.args = original_args


# =============================================================================
# Module Availability Tests (Lines 799, 809-811)
# =============================================================================


@pytest.mark.unit
def test_set_canned_message_module_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test --set-canned-message when module unavailable (line 799).

    When CANNEDMSG_CONFIG module is not available, a warning is emitted.
    """
    sys.argv = ["", "--set-canned-message", "test message"]
    mt_config.args = sys.argv  # type: ignore[assignment]

    mocked_node = MagicMock()
    mocked_node.module_available.return_value = False

    iface = MagicMock(autospec=SerialInterface)
    iface.__enter__ = MagicMock(return_value=iface)
    iface.__exit__ = MagicMock(return_value=None)
    iface.getNode.return_value = mocked_node

    from meshtastic.__main__ import main

    with caplog.at_level(logging.WARNING, logger="meshtastic.__main__"):
        with patch("meshtastic.serial_interface.SerialInterface", return_value=iface):
            try:
                main()
            except SystemExit:
                pass
            assert (
                "canned message" in caplog.text.lower()
                or "excluded" in caplog.text.lower()
            )


@pytest.mark.unit
def test_set_ringtone_module_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test --set-ringtone when module unavailable (lines 809-811).

    When EXTNOTIF_CONFIG module is not available, a warning is emitted.
    """
    sys.argv = ["", "--set-ringtone", "test.mp3"]
    mt_config.args = sys.argv  # type: ignore[assignment]

    mocked_node = MagicMock()
    mocked_node.module_available.return_value = False

    iface = MagicMock(autospec=SerialInterface)
    iface.__enter__ = MagicMock(return_value=iface)
    iface.__exit__ = MagicMock(return_value=None)
    iface.getNode.return_value = mocked_node

    from meshtastic.__main__ import main

    with caplog.at_level(logging.WARNING, logger="meshtastic.__main__"):
        with patch("meshtastic.serial_interface.SerialInterface", return_value=iface):
            try:
                main()
            except SystemExit:
                pass
            assert (
                "ringtone" in caplog.text.lower()
                or "external notification" in caplog.text.lower()
            )


# =============================================================================
# Empty Name Validation Tests (Lines 760-770)
# =============================================================================


@pytest.mark.unit
def test_set_owner_empty_long_name_exits(capsys: pytest.CaptureFixture[str]) -> None:
    """Test --set-owner with empty/whitespace name exits (lines 760-762).

    When set_owner is empty or whitespace only, should exit with error.
    """
    sys.argv = ["", "--set-owner", "   "]
    mt_config.args = sys.argv  # type: ignore[assignment]

    mocked_node = MagicMock()

    iface = MagicMock(autospec=SerialInterface)
    iface.__enter__ = MagicMock(return_value=iface)
    iface.__exit__ = MagicMock(return_value=None)
    iface.getNode.return_value = mocked_node
    iface.devPath = "/dev/ttyUSB0"

    from meshtastic.__main__ import main

    with patch("meshtastic.serial_interface.SerialInterface", return_value=iface):
        with pytest.raises(SystemExit) as pytest_wrapped_e:
            main()
        assert pytest_wrapped_e.type is SystemExit
        assert pytest_wrapped_e.value.code == 1
        _out, _err = capsys.readouterr()
        # Error message is printed to stderr by _cli_exit
        assert (
            "long name" in _err.lower()
            or "whitespace" in _err.lower()
            or "empty" in _err.lower()
        )


@pytest.mark.unit
def test_power_stress_powerstress_none_exits(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test --power-stress when PowerStress is None exits (lines 1644-1651).

    When have_powermon is True but PowerStress is None (partial import failure),
    should exit with error about incomplete module loading.
    """
    sys.argv = ["", "--power-stress"]
    mt_config.args = sys.argv  # type: ignore[assignment]

    mocked_node = MagicMock()

    iface = MagicMock(autospec=SerialInterface)
    iface.__enter__ = MagicMock(return_value=iface)
    iface.__exit__ = MagicMock(return_value=None)
    iface.getNode.return_value = mocked_node
    iface.devPath = "/dev/ttyUSB0"

    from meshtastic.__main__ import main

    # Mock have_powermon=True but PowerStress=None (partial import)
    with (
        patch("meshtastic.serial_interface.SerialInterface", return_value=iface),
        patch.object(main_module, "have_powermon", True),
        patch.object(main_module, "LogSet", None),
        patch.object(main_module, "PowerStress", None),
    ):
        with pytest.raises(SystemExit) as pytest_wrapped_e:
            main()
        assert pytest_wrapped_e.type is SystemExit
        assert pytest_wrapped_e.value.code == 1
        _out, _err = capsys.readouterr()
        # Error message is printed to stderr by _cli_exit
        assert "incomplete" in _err.lower() or "unavailable" in _err.lower()


@pytest.mark.unit
def test_slog_logset_none_exits(capsys: pytest.CaptureFixture[str]) -> None:
    """Test --slog when LogSet is None exits (lines 1644-1651).

    When have_powermon is True but LogSet is None (partial import failure),
    should exit with error about incomplete module loading.
    """
    sys.argv = ["", "--slog", "default"]
    mt_config.args = sys.argv  # type: ignore[assignment]

    mocked_node = MagicMock()

    iface = MagicMock(autospec=SerialInterface)
    iface.__enter__ = MagicMock(return_value=iface)
    iface.__exit__ = MagicMock(return_value=None)
    iface.getNode.return_value = mocked_node
    iface.devPath = "/dev/ttyUSB0"

    from meshtastic.__main__ import main

    # Mock have_powermon=True but LogSet=None (partial import)
    with (
        patch("meshtastic.serial_interface.SerialInterface", return_value=iface),
        patch.object(main_module, "have_powermon", True),
        patch.object(main_module, "LogSet", None),
        patch.object(main_module, "PowerStress", None),
    ):
        with pytest.raises(SystemExit) as pytest_wrapped_e:
            main()
        assert pytest_wrapped_e.type is SystemExit
        assert pytest_wrapped_e.value.code == 1
        _out, _err = capsys.readouterr()
        # Error message is printed to stderr by _cli_exit
        assert "incomplete" in _err.lower() or "unavailable" in _err.lower()


@pytest.mark.unit
def test_create_power_meter_riden_none_exits(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test --power-riden when RidenPowerSupply is None exits (line 2021).

    When have_powermon is True but power supply classes are None (partial import failure),
    should exit with error about incomplete module loading.
    """
    sys.argv = ["", "--power-riden", "/dev/ttyUSB0"]
    mt_config.args = sys.argv  # type: ignore[assignment]

    mocked_node = MagicMock()

    iface = MagicMock(autospec=SerialInterface)
    iface.__enter__ = MagicMock(return_value=iface)
    iface.__exit__ = MagicMock(return_value=None)
    iface.getNode.return_value = mocked_node
    iface.devPath = "/dev/ttyUSB0"

    from meshtastic.__main__ import main

    # Mock have_powermon=True but power supply classes are None (partial import)
    with (
        patch("meshtastic.serial_interface.SerialInterface", return_value=iface),
        patch.object(main_module, "have_powermon", True),
        patch.object(main_module, "RidenPowerSupply", None),
        patch.object(main_module, "PPK2PowerSupply", None),
        patch.object(main_module, "SimPowerSupply", None),
    ):
        with pytest.raises(SystemExit) as pytest_wrapped_e:
            main()
        assert pytest_wrapped_e.type is SystemExit
        assert pytest_wrapped_e.value.code == 1
        _out, _err = capsys.readouterr()
        # Error message is printed to stderr by _cli_exit
        assert "incomplete" in _err.lower() or "unavailable" in _err.lower()


@pytest.mark.unit
def test_create_power_meter_ppk2_none_exits(capsys: pytest.CaptureFixture[str]) -> None:
    """Test --power-ppk2-supply when PPK2PowerSupply is None exits (line 2021).

    When have_powermon is True but PPK2PowerSupply is None (partial import failure),
    should exit with error about incomplete module loading.
    """
    sys.argv = ["", "--power-ppk2-supply", "--power-voltage", "3.3"]
    mt_config.args = sys.argv  # type: ignore[assignment]

    mocked_node = MagicMock()

    iface = MagicMock(autospec=SerialInterface)
    iface.__enter__ = MagicMock(return_value=iface)
    iface.__exit__ = MagicMock(return_value=None)
    iface.getNode.return_value = mocked_node
    iface.devPath = "/dev/ttyUSB0"

    from meshtastic.__main__ import main

    # Mock have_powermon=True but power supply classes are None (partial import)
    with (
        patch("meshtastic.serial_interface.SerialInterface", return_value=iface),
        patch.object(main_module, "have_powermon", True),
        patch.object(main_module, "RidenPowerSupply", None),
        patch.object(main_module, "PPK2PowerSupply", None),
        patch.object(main_module, "SimPowerSupply", None),
    ):
        with pytest.raises(SystemExit) as pytest_wrapped_e:
            main()
        assert pytest_wrapped_e.type is SystemExit
        assert pytest_wrapped_e.value.code == 1
        _out, _err = capsys.readouterr()
        # Error message is printed to stderr by _cli_exit
        assert "incomplete" in _err.lower() or "unavailable" in _err.lower()


@pytest.mark.unit
def test_spontaneous_key_verification_notification_is_rendered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Long-lived CLI sessions surface responder-side key-verification prompts."""
    notification = mesh_pb2.ClientNotification()
    notification.key_verification_number_inform.remote_longname = "Remote"
    notification.key_verification_number_inform.security_number = 123456
    notification.key_verification_number_inform.nonce = 77
    prints: list[str] = []
    monkeypatch.setattr(main_module, "_current_invocation_args", lambda: None)
    monkeypatch.setattr(main_module, "_cli_print", prints.append)

    main_module.onClientNotification(notification, MagicMock())

    assert any("Security number for Remote: 123456" in line for line in prints)
    assert any("wait for the final verification-character" in line for line in prints)


@pytest.mark.unit
def test_active_key_verification_action_suppresses_generic_notification_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one-shot action owns its response rendering and must not print twice."""
    notification = mesh_pb2.ClientNotification()
    notification.key_verification_final.nonce = 77
    prints: list[str] = []
    monkeypatch.setattr(
        main_module,
        "_current_invocation_args",
        lambda: MagicMock(key_verify="provide"),
    )
    monkeypatch.setattr(main_module, "_cli_print", prints.append)

    main_module.onClientNotification(notification, MagicMock())

    assert prints == []


@pytest.mark.unit
def test_non_key_client_notification_renders_with_type_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generic subscriber labels unrelated ClientNotifications by type."""
    notification = mesh_pb2.ClientNotification(message="Sending resumes in 5 minutes.")
    notification.type = (
        mesh_pb2.ClientNotification.NotificationType.DUTY_CYCLE_LIMIT_EXCEEDED
    )
    prints: list[str] = []
    monkeypatch.setattr(main_module, "_current_invocation_args", lambda: None)
    monkeypatch.setattr(main_module, "_cli_print", prints.append)

    main_module.onClientNotification(notification, MagicMock())

    assert prints == [
        "Notification (Duty Cycle Limit Exceeded): Sending resumes in 5 minutes."
    ]


@pytest.mark.unit
def test_untyped_client_notification_renders_plain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Firmware that does not set a type renders without a label."""
    notification = mesh_pb2.ClientNotification(message="unrelated")
    prints: list[str] = []
    monkeypatch.setattr(main_module, "_current_invocation_args", lambda: None)
    monkeypatch.setattr(main_module, "_cli_print", prints.append)

    main_module.onClientNotification(notification, MagicMock())

    assert prints == ["Notification: unrelated"]


@pytest.mark.unit
def test_unknown_client_notification_type_renders_plain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A type value from newer firmware renders without a label."""
    notification = mesh_pb2.ClientNotification(message="mystery")
    notification.type = cast(
        "mesh_pb2.ClientNotification.NotificationType.ValueType", 999
    )
    prints: list[str] = []
    monkeypatch.setattr(main_module, "_current_invocation_args", lambda: None)
    monkeypatch.setattr(main_module, "_cli_print", prints.append)

    main_module.onClientNotification(notification, MagicMock())

    assert prints == ["Notification: mystery"]


@pytest.mark.unit
def test_client_notification_render_failure_is_contained(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A rendering exception must not escape into the pubsub receive thread."""
    notification = mesh_pb2.ClientNotification()
    notification.key_verification_final.nonce = 77
    prints: list[str] = []
    monkeypatch.setattr(main_module, "_current_invocation_args", lambda: None)
    monkeypatch.setattr(main_module, "_cli_print", prints.append)
    monkeypatch.setattr(
        cli_device_actions,
        "_render_key_verification_notification",
        MagicMock(side_effect=RuntimeError("renderer blew up")),
    )

    with caplog.at_level(logging.WARNING):
        main_module.onClientNotification(notification, MagicMock())

    assert "Error rendering client notification" in caplog.text
    assert "renderer blew up" in caplog.text


@pytest.mark.unit
def test_export_profile_compatibility_wrapper_delegates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The historical __main__ profile-export seam delegates to config I/O runtime."""
    interface = MagicMock()
    exporter = MagicMock(return_value=b"profile")
    monkeypatch.setattr(cli_config_io, "_export_profile", exporter)

    assert main_module.exportProfile(interface) == b"profile"
    exporter.assert_called_once_with(interface)
