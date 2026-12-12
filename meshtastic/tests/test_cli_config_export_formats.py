"""Tests for --export-format and DeviceProfile (.cfg) config round-trips."""

import argparse
import base64
import contextvars
import os
import re
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, cast
from unittest.mock import MagicMock

import pytest
import yaml

from meshtastic.__main__ import setPref
from meshtastic.cli import config_io, configure_actions
from meshtastic.cli.configure_actions import (
    ConfigureActionHooks,
    ConfigureHooks,
    ConfigureReconnectResult,
)
from meshtastic.cli.context import ActionOutcome, CliContext, CliExit
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import clientonly_pb2, config_pb2, localonly_pb2


def _hooks(
    *,
    export_config: Any = None,
    export_profile: Any = None,
    cli_exit: Any = None,
    is_local: bool = True,
) -> ConfigureActionHooks:
    return ConfigureActionHooks(
        handle_set_command=MagicMock(),
        handle_configure_command=MagicMock(return_value=(False, False)),
        export_config=export_config or MagicMock(return_value="yaml: true\n"),
        export_profile=export_profile or MagicMock(return_value=b"\x00profile"),
        cli_exit=cli_exit or cast(CliExit, lambda message, code=0: None),
        cli_print=MagicMock(),
        is_local_destination=MagicMock(return_value=is_local),
    )


def _context(
    interface: Any, *, export_config: Any, export_format: Any = "auto"
) -> CliContext:
    return CliContext(
        interface=interface,
        args=argparse.Namespace(
            set=None,
            configure=None,
            export_config=export_config,
            export_format=export_format,
            dest="^local",
        ),
        get_node_kwargs={},
        outcome=ActionOutcome(),
    )


@pytest.mark.unit
def test_configure_action_hooks_preserve_legacy_positional_constructor() -> None:
    """The new binary-export hook must not shift historical positional fields."""
    handle_set = MagicMock()
    handle_configure = MagicMock(return_value=(False, False))
    export_yaml = MagicMock(return_value="yaml: true\n")
    cli_exit = cast(CliExit, MagicMock())
    cli_print = MagicMock()
    is_local = MagicMock(return_value=True)

    hooks = ConfigureActionHooks(
        handle_set, handle_configure, export_yaml, cli_exit, cli_print, is_local
    )

    assert hooks.handle_set_command is handle_set
    assert hooks.handle_configure_command is handle_configure
    assert hooks.export_config is export_yaml
    assert hooks.cli_exit is cli_exit
    assert hooks.cli_print is cli_print
    assert hooks.is_local_destination is is_local
    assert hooks.export_profile is config_io._export_profile


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fmt", "destination", "expected"),
    [
        ("auto", "out.cfg", "binary"),
        ("auto", "out.bin", "binary"),
        ("auto", "out.CFG", "binary"),
        ("auto", "out.yaml", "yaml"),
        ("auto", "-", "yaml"),
        ("yaml", "out.cfg", "yaml"),
        ("binary", "out.txt", "binary"),
        ("protobuf", "-", "binary"),
    ],
)
def test_resolve_export_format(fmt: str, destination: str, expected: str) -> None:
    """Format resolution honors explicit choices and extension auto-detection."""
    assert config_io._resolve_export_format(fmt, destination) == expected


@pytest.mark.unit
def test_export_writes_binary_profile_for_cfg_extension(tmp_path: Path) -> None:
    """Auto format with a .cfg destination writes serialized DeviceProfile bytes."""
    interface = cast(MeshInterface, MagicMock())
    payload = clientonly_pb2.DeviceProfile()
    payload.long_name = "Binary Owner"
    raw = payload.SerializeToString()
    export_path = tmp_path / "node.cfg"
    context = _context(interface, export_config=str(export_path))
    hooks = _hooks(export_profile=MagicMock(return_value=raw))

    configure_actions._handle_configure_actions(context, hooks)

    assert export_path.read_bytes() == raw
    assert (os.stat(export_path).st_mode & 0o777) == 0o600


@pytest.mark.unit
def test_export_binary_to_stdout_is_rejected() -> None:
    """Binary payloads must not be spewed to a text console."""
    interface = cast(MeshInterface, MagicMock())
    export_profile = MagicMock(return_value=b"\x00profile")
    exits: list[tuple[str, int]] = []

    def fake_exit(message: str, code: int = 0) -> None:
        exits.append((message, code))
        raise SystemExit(code)

    context = _context(interface, export_config="-", export_format="binary")
    hooks = _hooks(cli_exit=fake_exit, export_profile=export_profile)

    with pytest.raises(SystemExit):
        configure_actions._handle_configure_actions(context, hooks)
    assert exits and exits[0][1] == 1
    assert "Binary export requires a file path" in exits[0][0]
    # The payload is built lazily: termination must happen before the device
    # round-trip that get_payload() performs for a stdout export.
    export_profile.assert_not_called()


@pytest.mark.unit
def test_export_yaml_still_writes_text(tmp_path: Path) -> None:
    """Explicit yaml format keeps the historical text export path."""
    interface = cast(MeshInterface, MagicMock())
    export_path = tmp_path / "node.yaml"
    context = _context(interface, export_config=str(export_path), export_format="yaml")
    hooks = _hooks(export_config=MagicMock(return_value="owner: Someone\n"))

    configure_actions._handle_configure_actions(context, hooks)

    assert export_path.read_text(encoding="utf8") == "owner: Someone\n"


@pytest.mark.unit
def test_decode_prefers_yaml_mappings() -> None:
    """UTF-8 YAML mappings decode as YAML."""
    decoded = configure_actions._decode_configure_document(
        MagicMock(), b"owner: Tester\n", "config.yaml"
    )
    assert decoded == {"owner": "Tester"}


@pytest.mark.unit
@pytest.mark.parametrize("suffix", [".cfg", ".bin"])
def test_decode_accepts_explicit_yaml_export_with_binary_extension(suffix: str) -> None:
    """An explicitly requested YAML export remains importable regardless of suffix."""
    decoded = configure_actions._decode_configure_document(
        MagicMock(), b"owner: YAML In CFG\n", f"profile{suffix}"
    )

    assert decoded == {"owner": "YAML In CFG"}


@pytest.mark.unit
def test_decode_accepts_binary_profiles() -> None:
    """Serialized DeviceProfile bytes decode through the profile adapter."""
    payload = clientonly_pb2.DeviceProfile()
    payload.long_name = "Binary Owner"
    payload.config.lora.region = config_pb2.Config.LoRaConfig.RegionCode.US

    decoded = configure_actions._decode_configure_document(
        MagicMock(), payload.SerializeToString(), "node.cfg"
    )

    assert decoded is not None
    assert decoded["owner"] == "Binary Owner"
    assert decoded["config"]


@pytest.mark.unit
def test_decode_accepts_printable_binary_profile_without_cfg_extension() -> None:
    """A protobuf made only of YAML-safe UTF-8 bytes still auto-detects."""
    payload = clientonly_pb2.DeviceProfile(long_name="123456789")

    decoded = configure_actions._decode_configure_document(
        MagicMock(), payload.SerializeToString(), "profile.data"
    )

    assert decoded == {"owner": "123456789"}


@pytest.mark.unit
def test_decode_rejects_non_mapping_yaml() -> None:
    """Valid YAML that is not a mapping keeps the historical shape error."""
    exits: list[str] = []

    def fake_exit(message: str, code: int = 0) -> None:
        exits.append(message)
        raise SystemExit(code)

    hooks = MagicMock()
    hooks.cli_exit = fake_exit
    with pytest.raises(SystemExit):
        configure_actions._decode_configure_document(hooks, b"[]", "bad.yaml")
    assert any("mapping/dictionary" in message for message in exits)


@pytest.mark.unit
def test_decode_rejects_garbage_with_combined_error() -> None:
    """Files that are neither YAML nor DeviceProfile fail with both formats named."""
    exits: list[str] = []

    def fake_exit(message: str, code: int = 0) -> None:
        exits.append(message)
        raise SystemExit(code)

    hooks = MagicMock()
    hooks.cli_exit = fake_exit
    with pytest.raises(SystemExit):
        configure_actions._decode_configure_document(
            hooks, b"\xff\xfe\xfd\xfc\xfb\xfa", "garbage.cfg"
        )
    assert exits
    assert "YAML config" in exits[0]
    assert "DeviceProfile" in exits[0]


@pytest.mark.unit
def test_decode_yaml_failure_reports_location_without_document_text() -> None:
    """Marked YAML failures report line and column without the offending line."""
    secret = "synthetic-secret-marker"
    exits: list[str] = []

    def fake_exit(message: str, code: int = 0) -> None:
        exits.append(message)
        raise SystemExit(code)

    hooks = MagicMock()
    hooks.cli_exit = fake_exit
    document = f"config:\n  lora:\n    psk: [{secret}\n".encode("utf-8")

    with pytest.raises(SystemExit) as excinfo:
        configure_actions._decode_configure_document(hooks, document, "bad.yaml")

    assert excinfo.value.code == 1
    assert len(exits) == 1
    assert re.search(
        r"Failed to parse YAML configuration at line \d+, column \d+", exits[0]
    )
    assert secret not in exits[0]
    assert "psk" not in exits[0]


@pytest.mark.unit
def test_decode_unmarked_yaml_failure_uses_fixed_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """YAML failures without location marks fail with a fixed diagnostic."""
    secret = "synthetic-secret-marker"
    exits: list[str] = []

    def fake_exit(message: str, code: int = 0) -> None:
        exits.append(message)
        raise SystemExit(code)

    def _raise_unmarked(_text: str) -> None:
        """Simulate a YAML failure that carries no location mark."""
        raise yaml.YAMLError()

    hooks = MagicMock()
    hooks.cli_exit = fake_exit
    document = f"owner: {secret}\n".encode("utf-8")
    monkeypatch.setattr("yaml.safe_load", _raise_unmarked)

    with pytest.raises(SystemExit):
        configure_actions._decode_configure_document(hooks, document, "bad.yaml")

    assert exits == ["ERROR: Failed to parse YAML configuration: invalid YAML syntax"]
    assert secret not in exits[0]


@pytest.mark.unit
def test_decode_binary_profile_round_trips_marker_values() -> None:
    """The location-only diagnostic does not restrict valid DeviceProfile files."""
    secret = "synthetic-secret-marker"
    payload = clientonly_pb2.DeviceProfile(long_name=secret)

    decoded = configure_actions._decode_configure_document(
        MagicMock(), payload.SerializeToString(), "node.cfg"
    )

    assert decoded == {"owner": secret}


@pytest.mark.unit
def test_profile_export_round_trip() -> None:
    """Exported profile bytes parse back into the YAML document shape."""
    mock = MagicMock(spec=MeshInterface)
    mock.localNode = MagicMock()
    mock.getLongName.return_value = "Jeremiah K"
    mock.getShortName.return_value = "JK"
    mock.localNode.getURL.return_value = "https://meshtastic.org/e/#ABC"
    mock.getCannedMessage.return_value = "ping||pong"
    mock.getRingtone.return_value = "ring"
    mock.getMyUser.return_value = {
        "isUnmessagable": False,
        "isLicensed": True,
    }
    mock.getMyNodeInfo.return_value = {
        "position": {"latitude": 37.5, "longitude": -122.1, "altitude": 52}
    }
    mock.localNode.localConfig = localonly_pb2.LocalConfig()
    mock.localNode.localConfig.lora.region = config_pb2.Config.LoRaConfig.RegionCode.US
    mock.localNode.moduleConfig = localonly_pb2.LocalModuleConfig()
    interface = cast(MeshInterface, mock)

    raw = config_io._export_profile(interface)
    configuration = config_io._profile_to_configuration(
        config_io._parse_profile_bytes(raw)
    )

    assert configuration["owner"] == "Jeremiah K"
    assert configuration["owner_short"] == "JK"
    assert configuration["channel_url"] == "https://meshtastic.org/e/#ABC"
    assert configuration["canned_messages"] == "ping||pong"
    assert configuration["ringtone"] == "ring"
    assert configuration["is_unmessagable"] is False
    assert configuration["is_licensed"] is True
    assert configuration["location"]["alt"] == 52
    assert configuration["config"]


@pytest.mark.unit
def test_profile_export_does_not_synthesize_location_from_altitude_only() -> None:
    """Binary export matches YAML and ignores an unusable altitude-only position."""
    mock = MagicMock()
    mock.getLongName.return_value = None
    mock.getShortName.return_value = None
    mock.localNode.getURL.return_value = None
    mock.getCannedMessage.return_value = None
    mock.getRingtone.return_value = None
    mock.getMyUser.return_value = {}
    mock.getMyNodeInfo.return_value = {"position": {"altitude": 123}}
    mock.localNode.localConfig = localonly_pb2.LocalConfig()
    mock.localNode.moduleConfig = localonly_pb2.LocalModuleConfig()

    profile = config_io._parse_profile_bytes(
        config_io._export_profile(cast(MeshInterface, mock))
    )

    assert not profile.HasField("fixed_position")


@pytest.mark.unit
def test_profile_conversion_preserves_present_zero_fixed_position() -> None:
    """An explicitly stored (0, 0, 0) position is not mistaken for absence."""
    profile = clientonly_pb2.DeviceProfile()
    profile.fixed_position.SetInParent()

    configuration = config_io._profile_to_configuration(profile)

    assert configuration["location"] == {"lat": 0.0, "lon": 0.0, "alt": 0}


@pytest.mark.unit
def test_profile_conversion_normalizes_bytes_and_true_defaults() -> None:
    """Binary config sections use the same bytes/default normalization as YAML."""
    profile = clientonly_pb2.DeviceProfile()
    profile.config.security.private_key = b"\x01\x02"
    profile.module_config.mqtt.address = "mqtt.example"

    configuration = config_io._profile_to_configuration(profile)

    security = configuration["config"]["security"]
    assert security["privateKey"] == "base64:AQI="
    assert security["serialEnabled"] is False
    mqtt = configuration["module_config"]["mqtt"]
    assert mqtt["encryptionEnabled"] is False


@pytest.mark.unit
def test_profile_repeated_message_section_reapplies_through_configure_engine() -> None:
    """DeviceProfile repeated submessages survive conversion and preference apply."""
    profile = clientonly_pb2.DeviceProfile()
    target = profile.module_config.mesh_beacon.broadcast_targets.add()
    target.preset = config_pb2.Config.LoRaConfig.ModemPreset.SHORT_FAST
    target.region = config_pb2.Config.LoRaConfig.RegionCode.US
    target.channel_index = 4

    configuration = config_io._profile_to_configuration(profile)
    raw_targets = configuration["module_config"]["mesh_beacon"]["broadcastTargets"]
    local = localonly_pb2.LocalModuleConfig()

    assert setPref(local, "mesh_beacon.broadcastTargets", raw_targets) is True

    assert len(local.mesh_beacon.broadcast_targets) == 1
    restored = local.mesh_beacon.broadcast_targets[0]
    assert restored.preset == config_pb2.Config.LoRaConfig.ModemPreset.SHORT_FAST
    assert restored.region == config_pb2.Config.LoRaConfig.RegionCode.US
    assert restored.channel_index == 4


@pytest.mark.unit
def test_profile_conversion_preserves_optional_ringtone() -> None:
    """An explicitly present ringtone survives DeviceProfile conversion."""
    profile = clientonly_pb2.DeviceProfile(ringtone="ring")
    assert config_io._profile_to_configuration(profile)["ringtone"] == "ring"


@pytest.mark.unit
def test_parse_profile_rejects_empty_payload() -> None:
    """An empty protobuf payload is not accepted as a valid DeviceProfile."""
    with pytest.raises(ValueError, match="no recognized fields"):
        config_io._parse_profile_bytes(b"")


@pytest.mark.unit
def test_decode_control_byte_garbage_without_profile_suffix_exits_cleanly() -> None:
    """Binary-looking garbage without a profile extension still gets a clear failure."""
    exits: list[str] = []

    def fake_exit(message: str, code: int = 0) -> None:
        exits.append(message)
        raise SystemExit(code)

    with pytest.raises(SystemExit):
        config_io._decode_configure_document(
            b"\x00", "profile.data", cli_exit=cast(CliExit, fake_exit)
        )
    assert any("DeviceProfile" in message for message in exits)


@pytest.mark.unit
def test_binary_profile_write_reports_open_failure(
    tmp_path: Path,
) -> None:
    """Filesystem open errors terminate through the CLI error surface."""
    exits: list[str] = []

    def fake_exit(message: str, code: int = 0) -> None:
        exits.append(message)
        raise SystemExit(code)

    with pytest.raises(SystemExit):
        config_io._write_binary_profile(
            str(tmp_path / "missing_dir" / "profile.cfg"),
            lambda: b"payload",
            cast(CliExit, fake_exit),
            MagicMock(),
        )
    assert "Failed to write config file" in exits[0]


@pytest.mark.unit
def test_binary_profile_write_closes_raw_descriptor_on_fdopen_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A descriptor acquired before fdopen failure is closed exactly once.

    ``mkstemp`` stays real so the descriptor is a genuine open file. Only
    config_io-owned aliases for ``fdopen`` and ``close`` are replaced, so the
    fault injection cannot affect unrelated threads or test code.
    """
    exits: list[str] = []
    real_path = tmp_path / "profile.cfg"
    close_calls: list[int] = []
    real_close = os.close

    def spying_close(fd: int) -> None:
        close_calls.append(fd)
        real_close(fd)

    def failing_fdopen(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("fdopen forced")

    monkeypatch.setattr(config_io, "_os_fdopen", failing_fdopen)
    monkeypatch.setattr(config_io, "_os_close", spying_close)

    def fake_exit(message: str, return_value: int = 1) -> None:
        exits.append(message)
        raise SystemExit(return_value)

    with pytest.raises(SystemExit):
        config_io._write_binary_profile(
            str(real_path), lambda: b"payload", cast(CliExit, fake_exit), MagicMock()
        )

    # The helper acquired exactly one real descriptor via mkstemp and the
    # ownership-transfer bookkeeping closed it exactly once on the failure.
    assert len(close_calls) == 1
    assert "Failed to write config file" in exits[0]


_PREVIOUS_EXPORT_BYTES = b"config:\n  security:\n    privateKey: original\n"
_REPLACEMENT_EXPORT_BYTES = b"config:\n  security:\n    privateKey: replacement\n"

_EXPORT_FAILURE_STAGES = (
    "create",
    "fdopen",
    "short-write",
    "write",
    "flush",
    "close",
    "replace",
)


def _recording_cli_exit() -> tuple[CliExit, list[str]]:
    """Return an exit seam recording every user-facing failure message."""
    exits: list[str] = []

    def fake_exit(message: str, code: int = 0) -> None:
        exits.append(message)
        raise SystemExit(code)

    return cast(CliExit, fake_exit), exits


class _FaultInjectionFile:
    """Writable file wrapper injecting one failure into the staged export."""

    def __init__(
        self, target: BinaryIO, fail_at: str, close_attempts: list[str]
    ) -> None:
        """Wrap one real staging file with a single failure point."""
        self._target = target
        self._fail_at = fail_at
        self._close_attempts = close_attempts

    def write(self, data: bytes) -> int:
        """Forward the staged write or raise at the injected stage."""
        if self._fail_at == "write":
            raise OSError("staged write forced")
        if self._fail_at == "short-write":
            return self._target.write(data[:-1])
        return self._target.write(data)

    def flush(self) -> None:
        """Forward the staged flush or raise at the injected stage."""
        if self._fail_at == "flush":
            raise OSError("staged flush forced")
        self._target.flush()

    def close(self) -> None:
        """Close the real file or raise at the injected stage, exactly once."""
        self._close_attempts.append(self._fail_at)
        self._target.close()
        if self._fail_at == "close":
            raise OSError("staged close forced")

    def __enter__(self) -> "_FaultInjectionFile":
        """Enter the wrapped file's context and expose this wrapper."""
        self._target.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Exit by closing this wrapper once."""
        self.close()


@pytest.mark.unit
@pytest.mark.skipif(not hasattr(os, "fchmod"), reason="requires POSIX file modes")
@pytest.mark.parametrize("fail_at", _EXPORT_FAILURE_STAGES)
def test_failed_export_preserves_previous_contents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fail_at: str
) -> None:
    """A failure at any staging stage leaves the previous export untouched."""
    destination = tmp_path / "config.yaml"
    destination.write_bytes(_PREVIOUS_EXPORT_BYTES)
    wrapper_closes: list[str] = []
    raw_closes: list[int] = []

    def spying_close(fd: int) -> None:
        raw_closes.append(fd)
        os.close(fd)

    monkeypatch.setattr(config_io, "_os_close", spying_close)

    if fail_at == "create":

        def failing_mkstemp(*_args: Any, **_kwargs: Any) -> Any:
            raise PermissionError("staging creation forced")

        monkeypatch.setattr(config_io, "_mkstemp", failing_mkstemp)
    else:

        def wrapping_fdopen(descriptor: int, *_args: Any, **_kwargs: Any) -> Any:
            if fail_at == "fdopen":
                raise OSError("staged fdopen forced")
            return _FaultInjectionFile(
                cast(BinaryIO, os.fdopen(descriptor, "wb")),
                fail_at,
                wrapper_closes,
            )

        monkeypatch.setattr(config_io, "_os_fdopen", wrapping_fdopen)

    if fail_at == "replace":

        def failing_replace(source: str, destination_path: str) -> None:
            raise OSError("staged replace forced")

        monkeypatch.setattr(config_io, "_os_replace", failing_replace)

    cli_exit, exits = _recording_cli_exit()
    with pytest.raises(SystemExit):
        config_io._write_export_file(
            str(destination), _REPLACEMENT_EXPORT_BYTES, cli_exit
        )

    assert "Failed to write config file" in exits[0]
    assert destination.read_bytes() == _PREVIOUS_EXPORT_BYTES
    assert [entry.name for entry in tmp_path.iterdir()] == ["config.yaml"]
    if fail_at == "create":
        assert not wrapper_closes and not raw_closes
    elif fail_at == "fdopen":
        assert not wrapper_closes and len(raw_closes) == 1
    else:
        assert wrapper_closes == [fail_at] and not raw_closes


@pytest.mark.unit
@pytest.mark.skipif(not hasattr(os, "fchmod"), reason="requires POSIX file modes")
def test_export_new_destination_writes_owner_only_file(tmp_path: Path) -> None:
    """A first export lands owner-only with the exact payload bytes."""
    destination = tmp_path / "config.yaml"
    cli_exit, exits = _recording_cli_exit()

    config_io._write_export_file(str(destination), "config: true\n", cli_exit)

    assert exits == []
    assert destination.read_text(encoding="utf-8") == "config: true\n"
    assert destination.stat().st_mode & 0o777 == config_io.EXPORT_FILE_MODE


@pytest.mark.unit
@pytest.mark.skipif(not hasattr(os, "fchmod"), reason="requires POSIX file modes")
def test_export_restores_owner_permissions_under_restrictive_umask(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A staging file created with no mode bits still lands with mode 0600."""
    real_mkstemp = config_io._mkstemp

    def restrictive_mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        descriptor, name = real_mkstemp(*args, **kwargs)
        os.chmod(name, 0)
        return descriptor, name

    monkeypatch.setattr(config_io, "_mkstemp", restrictive_mkstemp)
    destination = tmp_path / "config.yaml"
    cli_exit, exits = _recording_cli_exit()

    config_io._write_export_file(str(destination), b"config: true\n", cli_exit)

    assert exits == []
    assert destination.stat().st_mode & 0o777 == config_io.EXPORT_FILE_MODE
    assert destination.read_bytes() == b"config: true\n"


@pytest.mark.unit
def test_binary_profile_new_destination_writes_payload(tmp_path: Path) -> None:
    """A first binary export writes the serialized payload and reports success."""
    destination = tmp_path / "profile.cfg"
    cli_exit, exits = _recording_cli_exit()
    cli_print = MagicMock()

    config_io._write_binary_profile(
        str(destination), lambda: b"profile-bytes", cli_exit, cli_print
    )

    assert exits == []
    assert destination.read_bytes() == b"profile-bytes"
    cli_print.assert_called_once_with(f"Exported configuration to {destination}")


@pytest.mark.unit
def test_failed_binary_export_reports_no_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed binary export never reaches the success line."""
    destination = tmp_path / "profile.cfg"
    destination.write_bytes(_PREVIOUS_EXPORT_BYTES)

    def failing_replace(source: str, destination_path: str) -> None:
        raise OSError("staged replace forced")

    monkeypatch.setattr(config_io, "_os_replace", failing_replace)
    cli_exit, exits = _recording_cli_exit()
    cli_print = MagicMock()

    with pytest.raises(SystemExit):
        config_io._write_binary_profile(
            str(destination), lambda: b"profile-bytes", cli_exit, cli_print
        )

    cli_print.assert_not_called()
    assert "Failed to write config file" in exits[0]
    assert destination.read_bytes() == _PREVIOUS_EXPORT_BYTES
    assert [entry.name for entry in tmp_path.iterdir()] == ["profile.cfg"]


@pytest.mark.unit
def test_failed_string_export_keeps_previous_utf8_contents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed textual export leaves the prior document's bytes in place."""
    previous = "config:\n  owner: original\n"
    destination = tmp_path / "config.yaml"
    destination.write_text(previous, encoding="utf-8")

    def failing_replace(source: str, destination_path: str) -> None:
        raise OSError("staged replace forced")

    monkeypatch.setattr(config_io, "_os_replace", failing_replace)
    cli_exit, exits = _recording_cli_exit()

    with pytest.raises(SystemExit):
        config_io._write_export_file(str(destination), "config: true\n", cli_exit)

    assert "Failed to write config file" in exits[0]
    assert destination.read_text(encoding="utf-8") == previous
    assert [entry.name for entry in tmp_path.iterdir()] == ["config.yaml"]


@pytest.mark.unit
def test_yaml_export_includes_all_optional_local_snapshot_fields() -> None:
    """YAML export exercises every populated direct-state field from one snapshot."""
    mock = MagicMock(spec=MeshInterface)
    mock.localNode = MagicMock()
    mock.getLongName.return_value = "Owner"
    mock.getShortName.return_value = "OS"
    mock.localNode.getURL.return_value = "https://meshtastic.org/e/#ABC"
    mock.getCannedMessage.return_value = "one|two"
    mock.getRingtone.return_value = "ring"
    mock.getMyUser.return_value = {"isUnmessagable": True, "isLicensed": False}
    mock.getMyNodeInfo.return_value = {
        "position": {"latitude": 1.25, "longitude": -2.5, "altitude": 33}
    }
    mock.localNode.localConfig = localonly_pb2.LocalConfig()
    mock.localNode.moduleConfig = localonly_pb2.LocalModuleConfig()

    rendered = config_io.export_config(cast(MeshInterface, mock), camel_case=False)
    configuration = yaml.safe_load(rendered.split("\n", 1)[1])

    assert configuration["canned_messages"] == "one|two"
    assert configuration["ringtone"] == "ring"
    assert configuration["is_unmessagable"] is True
    assert configuration["is_licensed"] is False
    assert configuration["location"] == {"lat": 1.25, "lon": -2.5, "alt": 33}


@pytest.mark.unit
def test_yaml_export_renders_camel_case_keys_on_request() -> None:
    """YAML export renders the channel URL alias in camelCase on request."""
    mock = MagicMock(spec=MeshInterface)
    mock.localNode = MagicMock()
    mock.getLongName.return_value = "Owner"
    mock.getShortName.return_value = ""
    mock.localNode.getURL.return_value = "https://meshtastic.org/e/#ABC"
    mock.getMyNodeInfo.return_value = {}
    mock.getMyUser.return_value = {}
    mock.getCannedMessage.return_value = ""
    mock.getRingtone.return_value = ""
    mock.localNode.localConfig = localonly_pb2.LocalConfig()
    mock.localNode.moduleConfig = localonly_pb2.LocalModuleConfig()

    rendered = config_io.export_config(cast(MeshInterface, mock), camel_case=True)
    configuration = yaml.safe_load(rendered.split("\n", 1)[1])

    assert configuration["channelUrl"] == "https://meshtastic.org/e/#ABC"
    assert "channel_url" not in configuration


@pytest.mark.unit
def test_partial_profile_import_does_not_invent_absent_sections() -> None:
    """Firmware-true defaults materialize only inside sections the profile carries.

    A partial binary profile naming a single config section must not gain the
    other sections with disabled flags: the configure path writes every
    section of the converted document, so invented sections would disable
    settings the profile never specified.
    """
    profile = clientonly_pb2.DeviceProfile()
    profile.config.network.wifi_ssid = "ssid"

    configuration = config_io._profile_to_configuration(profile)

    assert configuration["config"]["network"]["wifiSsid"] == "ssid"
    assert "bluetooth" not in configuration["config"]
    assert "lora" not in configuration["config"]
    assert "position" not in configuration["config"]
    assert "security" not in configuration["config"]


@pytest.mark.unit
def test_partial_profile_keeps_defaults_within_present_sections() -> None:
    """A section present in the profile still gains its omitted true defaults."""
    profile = clientonly_pb2.DeviceProfile()
    profile.config.lora.region = config_pb2.Config.LoRaConfig.RegionCode.US

    configuration = config_io._profile_to_configuration(profile)

    assert configuration["config"]["lora"]["usePreset"] is False


@pytest.mark.unit
def test_profile_export_retains_raw_neighbor_info_and_security_keys() -> None:
    """Export keeps raw values; equivalence lives only in verification.

    A stored NeighborInfo ``update_interval`` of 0 stays 0 in the binary
    profile and is never rewritten to 21600. Proto3 implicit presence omits
    the zero-valued leaf from dict exports, which is itself proof that no
    fabricated 21600 is written. Security key bytes survive untouched.
    """
    mock = MagicMock(spec=MeshInterface)
    mock.localNode = MagicMock()
    mock.getLongName.return_value = "Profile Owner"
    mock.getShortName.return_value = "PO"
    mock.localNode.getURL.return_value = "https://meshtastic.org/e/#ABC"
    mock.getCannedMessage.return_value = None
    mock.getRingtone.return_value = None
    mock.getMyUser.return_value = {"isUnmessagable": True, "isLicensed": False}
    mock.getMyNodeInfo.return_value = {
        "position": {"latitude": 1.25, "longitude": -2.5, "altitude": 33}
    }
    mock.localNode.localConfig = localonly_pb2.LocalConfig()
    mock.localNode.localConfig.security.private_key = bytes(range(32))
    mock.localNode.localConfig.security.admin_key.append(b"\xaa" * 32)
    mock.localNode.moduleConfig = localonly_pb2.LocalModuleConfig()
    mock.localNode.moduleConfig.neighbor_info.update_interval = 0
    mock.localNode.moduleConfig.neighbor_info.transmit_over_lora = True

    yaml_text = config_io.export_config(cast(MeshInterface, mock), camel_case=False)
    profile = config_io._parse_profile_bytes(
        config_io._export_profile(cast(MeshInterface, mock))
    )
    configuration = yaml.safe_load(yaml_text.split("\n", 1)[1])
    converted = config_io._profile_to_configuration(profile)

    assert mock.localNode.moduleConfig.neighbor_info.update_interval == 0
    assert profile.module_config.neighbor_info.update_interval == 0
    yaml_neighbor = configuration["module_config"]["neighbor_info"]
    converted_neighbor = converted["module_config"]["neighbor_info"]
    assert "updateInterval" not in yaml_neighbor
    assert "updateInterval" not in converted_neighbor
    assert yaml_neighbor["transmitOverLora"] is True
    private_b64 = "base64:" + base64.b64encode(bytes(range(32))).decode()
    admin_b64 = "base64:" + base64.b64encode(b"\xaa" * 32).decode()
    assert configuration["config"]["security"]["privateKey"] == private_b64
    assert configuration["config"]["security"]["adminKey"] == [admin_b64]
    assert profile.config.security.private_key == bytes(range(32))
    assert list(profile.config.security.admin_key) == [b"\xaa" * 32]


def _configure_exit_recorder() -> tuple[CliExit, list[str]]:
    """Return an exit seam recording every user-facing failure message."""
    exits: list[str] = []

    def fake_exit(message: str, code: int = 0) -> None:
        exits.append(message)
        raise SystemExit(code)

    return cast(CliExit, fake_exit), exits


def _configure_runtime_hooks(cli_exit: CliExit) -> ConfigureHooks:
    """Build configure-runtime hooks for direct prepare and apply calls."""
    return ConfigureHooks(
        cli_exit=cli_exit,
        cli_print=MagicMock(),
        traverse_config=MagicMock(return_value=True),
        preflight_mode=contextvars.ContextVar(
            "export_formats_preflight", default=False
        ),
        is_local_destination=MagicMock(return_value=True),
        post_seturl_stability_check=MagicMock(return_value=True),
        post_configure_reconnect_and_verify=MagicMock(
            return_value=ConfigureReconnectResult.VERIFIED
        ),
        channel_url_matches_current_device_state=MagicMock(return_value=False),
        pace_configure_write=MagicMock(),
    )


def _apply_profile_document(
    tmp_path: Path, profile: clientonly_pb2.DeviceProfile, filename: str
) -> tuple[MagicMock, ConfigureHooks]:
    """Prepare and apply one binary profile file through the real seams.

    Returns the node double and the hooks, so assertions can capture the
    fixed-position arguments and the user-facing output.
    """
    path = tmp_path / filename
    path.write_bytes(profile.SerializeToString())
    cli_exit, _exits = _configure_exit_recorder()
    hooks = _configure_runtime_hooks(cli_exit)
    prepared = configure_actions._load_and_validate_configure_document(hooks, str(path))
    node = MagicMock()
    configure_actions._apply_direct_configuration(hooks, node, prepared)
    return node, hooks


def _fixed_position_profile(
    latitude_i: int, longitude_i: int, altitude: int = 7
) -> clientonly_pb2.DeviceProfile:
    """Build a DeviceProfile carrying one fixed position."""
    profile = clientonly_pb2.DeviceProfile()
    profile.fixed_position.latitude_i = latitude_i
    profile.fixed_position.longitude_i = longitude_i
    profile.fixed_position.altitude = altitude
    return profile


@pytest.mark.unit
@pytest.mark.parametrize(
    ("latitude_i", "longitude_i"),
    [
        (400000040, -400000040),
        (-400000040, 400000040),
        (0, 0),
        (900000000, -1800000000),
        (-900000000, 1800000000),
    ],
)
def test_profile_apply_passes_scaled_coordinates_through(
    tmp_path: Path, latitude_i: int, longitude_i: int
) -> None:
    """A binary profile's exact scaled coordinates reach setFixedPosition."""
    node, _hooks = _apply_profile_document(
        tmp_path, _fixed_position_profile(latitude_i, longitude_i), "profile.cfg"
    )

    node.setFixedPosition.assert_called_once_with(latitude_i, longitude_i, 7)


@pytest.mark.unit
def test_suffixless_binary_profile_applies_scaled_coordinates(
    tmp_path: Path,
) -> None:
    """A binary profile without a profile suffix still applies exact integers."""
    node, _hooks = _apply_profile_document(
        tmp_path, _fixed_position_profile(400000040, -400000040), "profile.data"
    )

    node.setFixedPosition.assert_called_once_with(400000040, -400000040, 7)


@pytest.mark.unit
def test_textual_cfg_document_applies_degree_floats(
    tmp_path: Path,
) -> None:
    """A YAML document inside a .cfg file applies degree floats unchanged."""
    path = tmp_path / "profile.cfg"
    path.write_text(
        "location:\n  lat: 40.5\n  lon: -122.25\n  alt: 7\n", encoding="utf-8"
    )
    cli_exit, _exits = _configure_exit_recorder()
    hooks = _configure_runtime_hooks(cli_exit)
    prepared = configure_actions._load_and_validate_configure_document(hooks, str(path))
    node = MagicMock()
    configure_actions._apply_direct_configuration(hooks, node, prepared)

    node.setFixedPosition.assert_called_once_with(40.5, -122.25, 7)


@pytest.mark.unit
def test_yaml_float_coordinates_keep_degree_floats(
    tmp_path: Path,
) -> None:
    """YAML coordinates stay degree floats with the writer's truncation."""
    path = tmp_path / "profile.yaml"
    path.write_text(
        "location:\n  lat: 40.5\n  lon: -122.25\n  alt: 7\n", encoding="utf-8"
    )
    cli_exit, _exits = _configure_exit_recorder()
    hooks = _configure_runtime_hooks(cli_exit)
    prepared = configure_actions._load_and_validate_configure_document(hooks, str(path))
    node = MagicMock()
    configure_actions._apply_direct_configuration(hooks, node, prepared)

    node.setFixedPosition.assert_called_once_with(40.5, -122.25, 7)
    sent = node.setFixedPosition.call_args[0]
    assert isinstance(sent[0], float)
    assert isinstance(sent[1], float)


@pytest.mark.unit
def test_malformed_profile_out_of_range_latitude_rejected_like_yaml(
    tmp_path: Path,
) -> None:
    """An out-of-range binary latitude gets the YAML geographic bounds error."""
    cli_exit, exits = _configure_exit_recorder()
    hooks = _configure_runtime_hooks(cli_exit)
    path = tmp_path / "profile.cfg"
    path.write_bytes(_fixed_position_profile(2000000000, 0).SerializeToString())

    with pytest.raises(SystemExit):
        configure_actions._load_and_validate_configure_document(hooks, str(path))

    assert any("must be between -90 and 90" in message for message in exits)
