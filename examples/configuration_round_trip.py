"""Round-trip synthetic configuration through the installed library.

Purpose: record the configuration contract a maintainer relies on — CLI
conversion semantics on write, atomic rejection of an invalid edit, YAML
export, document import, deterministic wire bytes, and a device-free dry run.
Transport scope: none. The example is device-free and network-free: it drives
the installed conversion, export, and import paths against in-process
protobuf state and a controlled node double; files live in a temporary
directory and the dry run performs zero writes.
Behavior: write synthetic settings into a fresh ``LocalConfig``, reject an
out-of-bounds edit after valid siblings, parse the deterministic wire bytes
back, export to YAML and import it into a fresh message, and preview a valid
and a rejected ``--configure`` document against a controlled node whose
serialized configuration must be preserved, with the rejection naming the
offending field and value.
Expected output: one ``OK ...`` line per recorded contract and a final
``PASS configuration_round_trip`` line. Any mismatch raises
``AssertionError`` and exits non-zero.

The synthetic values avoid the behaviors other branches are landing
separately (literal string preservation, hex integer decoding): an enum
token, an in-bounds integer, and a boolean.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import tempfile
from pathlib import Path
from typing import Any, NoReturn, cast

from meshtastic.__main__ import setPref
from meshtastic.cli import config_io, configure_actions, preference_runtime
from meshtastic.cli.configure_actions import (
    CONFIGURE_PREVIEW_HEADER,
    ConfigureHooks,
    ConfigureReconnectResult,
)
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import localonly_pb2

VALID_DOCUMENT = """\
config:
  lora:
    region: US
    hop_limit: 3
  security:
    serial_enabled: true
"""
REJECTED_DOCUMENT = """\
config:
  lora:
    region: US
    hop_limit: 99
  security:
    serial_enabled: true
"""


def _cli_exit(message: str, return_value: int = 1) -> NoReturn:
    """Terminate like the production CLI exit hook."""
    del message
    raise SystemExit(return_value)


class ControlledNode:
    """In-memory node exposing real protobuf state and recording mutations."""

    def __init__(self, local_config: localonly_pb2.LocalConfig | None = None) -> None:
        self.localConfig = (
            localonly_pb2.LocalConfig() if local_config is None else local_config
        )
        self.moduleConfig = localonly_pb2.LocalModuleConfig()
        self.recorded_writes: list[str] = []
        # Mark the sections the documents write as present, the way a
        # responsive radio would present them, so the preview never requests
        # a section read.
        for section in ("lora", "security"):
            getattr(self.localConfig, section).SetInParent()

    def getURL(self) -> str:
        """Report no channel URL, like an unconfigured radio's channel state."""
        return ""

    def setOwner(self, *args: Any, **kwargs: Any) -> None:
        """Record a would-be owner write."""
        del args, kwargs
        self.recorded_writes.append("setOwner")

    def setURL(self, *args: Any, **kwargs: Any) -> None:
        """Record a would-be channel URL write."""
        del args, kwargs
        self.recorded_writes.append("setURL")

    def setFixedPosition(self, *args: Any, **kwargs: Any) -> None:
        """Record a would-be fixed position write."""
        del args, kwargs
        self.recorded_writes.append("setFixedPosition")

    def set_canned_message(self, *args: Any, **kwargs: Any) -> None:
        """Record a would-be canned message write."""
        del args, kwargs
        self.recorded_writes.append("set_canned_message")

    def set_ringtone(self, *args: Any, **kwargs: Any) -> None:
        """Record a would-be ringtone write."""
        del args, kwargs
        self.recorded_writes.append("set_ringtone")

    def beginSettingsTransaction(self, *args: Any, **kwargs: Any) -> None:
        """Record a would-be settings transaction start."""
        del args, kwargs
        self.recorded_writes.append("beginSettingsTransaction")

    def writeConfig(self, *args: Any, **kwargs: Any) -> None:
        """Record a would-be configuration section write."""
        del args, kwargs
        self.recorded_writes.append("writeConfig")

    def commitSettingsTransaction(self, *args: Any, **kwargs: Any) -> None:
        """Record a would-be settings transaction commit."""
        del args, kwargs
        self.recorded_writes.append("commitSettingsTransaction")

    def requestConfig(self, *args: Any, **kwargs: Any) -> None:
        """Record a would-be configuration section read request."""
        del args, kwargs
        self.recorded_writes.append("requestConfig")


class ControlledInterface:
    """Read-only interface double resolving to a controlled node."""

    def __init__(self, node: ControlledNode) -> None:
        self.localNode = node

    def getNode(
        self, destination: str, request_channels: bool = True
    ) -> ControlledNode:
        """Resolve the one controlled node."""
        del destination, request_channels
        return self.localNode

    # Reads used by the library's export path; controlled to stay empty so
    # the export carries only the configuration sections.
    def getMyNodeInfo(self) -> dict[str, Any] | None:
        """Report no local node info."""
        return None

    def getMyUser(self) -> dict[str, Any]:
        """Report no local user record."""
        return {}

    def getLongName(self) -> str | None:
        """Report no owner long name."""
        return None

    def getShortName(self) -> str | None:
        """Report no owner short name."""
        return None

    def getCannedMessage(self) -> str | None:
        """Report no canned message."""
        return None

    def getRingtone(self) -> str | None:
        """Report no ringtone."""
        return None


def _write_settings() -> localonly_pb2.LocalConfig:
    """Apply synthetic settings through the installed conversion runtime."""
    config = localonly_pb2.LocalConfig()
    assert setPref(config, "lora.region", "US")
    assert setPref(config, "lora.hop_limit", 3)
    assert setPref(config, "security.serial_enabled", True)
    print("OK synthetic settings applied to a fresh configuration message")
    return config


def _assert_rejected_edit_is_atomic(config: localonly_pb2.LocalConfig) -> bytes:
    """Reject an out-of-bounds edit after valid siblings; bytes must not move."""
    wire = config.SerializeToString(deterministic=True)
    assert not setPref(config, "lora.hop_limit", 99)
    assert config.SerializeToString(deterministic=True) == wire
    assert config.lora.hop_limit == 3
    print("OK out-of-bounds edit rejected without touching the message")
    return wire


def _assert_wire_round_trip(config: localonly_pb2.LocalConfig, wire: bytes) -> None:
    """Parse the deterministic wire bytes back and re-serialize identically."""
    parsed = localonly_pb2.LocalConfig()
    consumed = parsed.ParseFromString(wire)
    assert consumed == len(wire)
    assert parsed == config
    assert parsed.SerializeToString(deterministic=True) == wire
    print("OK wire bytes parse back to an equal message and re-serialize")


def _exported_document(node: ControlledNode) -> str:
    """Export one controlled node's configuration through the export path."""
    interface = cast(MeshInterface, ControlledInterface(node))
    return config_io.export_config(interface, camel_case=False)


def _assert_document_round_trip(config: localonly_pb2.LocalConfig) -> None:
    """Export, decode, reapply into a fresh message, and compare."""
    yaml_text = _exported_document(ControlledNode(config))
    assert "region: US" in yaml_text
    assert "hopLimit: 3" in yaml_text
    assert "serialEnabled: true" in yaml_text
    print("OK export carries the synthetic settings")

    document = config_io._decode_configure_document(
        yaml_text, "exported.yaml", cli_exit=_cli_exit
    )
    assert isinstance(document, dict) and "config" in document, document
    fresh = localonly_pb2.LocalConfig()
    for section, values in document["config"].items():
        assert preference_runtime.traverse_config(
            section,
            values,
            fresh,
            resolve_pref_fn=preference_runtime.resolve_pref,
            set_pref_fn=setPref,
        )
    assert fresh.lora == config.lora
    assert fresh.security == config.security
    assert fresh.lora.SerializeToString(
        deterministic=True
    ) == config.lora.SerializeToString(deterministic=True)
    assert fresh.security.SerializeToString(
        deterministic=True
    ) == config.security.SerializeToString(deterministic=True)
    print("OK import reproduces canonical values and section wire bytes")

    assert _exported_document(ControlledNode(fresh)) == yaml_text
    print("OK re-exporting the imported state is byte-identical")


def _configure_hooks(printed: list[str]) -> ConfigureHooks:
    """Build configure hooks wired to the real traversal runtime."""
    return ConfigureHooks(
        cli_exit=_cli_exit,
        cli_print=printed.append,
        traverse_config=lambda section, section_values, candidate, **kwargs: (
            preference_runtime.traverse_config(
                section,
                section_values,
                candidate,
                resolve_pref_fn=preference_runtime.resolve_pref,
                set_pref_fn=setPref,
                **kwargs,
            )
        ),
        preflight_mode=preference_runtime.CONFIGURE_PREFLIGHT_MODE,
        is_local_destination=lambda interface, destination: True,
        post_seturl_stability_check=_fail_unexpected_seam("seturl stability"),
        post_configure_reconnect_and_verify=_fail_unexpected_reconnect,
        channel_url_matches_current_device_state=_fail_unexpected_seam(
            "channel URL comparison"
        ),
        pace_configure_write=_fail_unexpected_seam("write pacing"),
    )


def _fail_unexpected_seam(name: str) -> Any:
    """Fail loudly when a dry run calls an apply-only seam."""

    def _fail(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError(f"dry run must not call the {name} seam")

    return _fail


def _fail_unexpected_reconnect(*args: Any, **kwargs: Any) -> ConfigureReconnectResult:
    """Fail loudly when a dry run tries to reconnect."""
    del args, kwargs
    raise AssertionError("dry run must not reconnect")


def _run_preview(node: ControlledNode, printed: list[str], document: Path) -> None:
    """Preview one document against a controlled node."""
    interface = cast(MeshInterface, ControlledInterface(node))
    args = argparse.Namespace(configure=[str(document)], dest="^local")
    configure_actions._preview_configure_command(
        _configure_hooks(printed), interface, args, {}
    )


def _serialized_configuration(node: ControlledNode) -> bytes:
    """Return the node's full serialized configuration state."""
    return node.localConfig.SerializeToString(
        deterministic=True
    ) + node.moduleConfig.SerializeToString(deterministic=True)


def _assert_dry_run_performs_zero_writes(work_dir: Path) -> None:
    """Preview the valid document; the plan prints and nothing writes."""
    document = work_dir / "valid.yaml"
    document.write_text(VALID_DOCUMENT, encoding="utf-8")
    node = ControlledNode()
    printed: list[str] = []
    state_before = _serialized_configuration(node)
    _run_preview(node, printed, document)
    assert printed[0] == CONFIGURE_PREVIEW_HEADER, printed
    assert "Would set lora.region = US (current: UNSET)" in printed
    assert "Would set lora.hop_limit = 3 (current: 0)" in printed
    assert "Would set security.serial_enabled = true (current: false)" in printed
    assert not node.recorded_writes, node.recorded_writes
    assert _serialized_configuration(node) == state_before
    print("OK dry run previews the plan and performs zero writes")


def _assert_rejected_document_performs_zero_writes(work_dir: Path) -> None:
    """Reject a bad child after valid siblings; nothing writes and no plan."""
    document = work_dir / "rejected.yaml"
    document.write_text(REJECTED_DOCUMENT, encoding="utf-8")
    node = ControlledNode()
    printed: list[str] = []
    state_before = _serialized_configuration(node)
    rejection: SystemExit | None = None
    captured_stdout = io.StringIO()
    with contextlib.redirect_stdout(captured_stdout):
        try:
            _run_preview(node, printed, document)
        except SystemExit as exit_signal:
            rejection = exit_signal
    assert rejection is not None and rejection.code == 1, rejection
    rejection_text = captured_stdout.getvalue()
    assert "lora.hop_limit" in rejection_text, rejection_text
    assert "99" in rejection_text, rejection_text
    assert CONFIGURE_PREVIEW_HEADER not in printed, printed
    assert not node.recorded_writes, node.recorded_writes
    assert _serialized_configuration(node) == state_before
    print("OK rejected document names lora.hop_limit 99 and performs zero writes")


def main() -> int:
    """Run every recorded configuration contract check."""
    if not __debug__:
        raise RuntimeError("Contract examples require assertions to be enabled")
    config = _write_settings()
    wire = _assert_rejected_edit_is_atomic(config)
    _assert_wire_round_trip(config, wire)
    _assert_document_round_trip(config)
    with tempfile.TemporaryDirectory() as work_dir:
        _assert_dry_run_performs_zero_writes(Path(work_dir))
        _assert_rejected_document_performs_zero_writes(Path(work_dir))
    print("PASS configuration_round_trip")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:  # pragma: no cover - interactive interrupt
        raise SystemExit(130) from None
