"""The checked-in example configure documents validate through the CLI preflight.

Both real sample files are driven through the ``--configure`` dry-run path
against a controlled node so descriptor validation, value rendering, and the
absence of device writes are checked without mocking file contents.
"""

from __future__ import annotations

import argparse
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, cast
from unittest.mock import MagicMock, create_autospec

import pytest
import yaml

from meshtastic.__main__ import setPref
from meshtastic.cli import configure_actions, preference_runtime
from meshtastic.cli.configure_actions import (
    CONFIGURE_PREVIEW_HEADER,
    ConfigureHooks,
)
from meshtastic.cli.context import CliExit
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import localonly_pb2
from meshtastic.util import camel_to_snake

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
CAMEL_SAMPLE_PATH: Path = REPO_ROOT / "exampleConfig.yaml"
SNAKE_SAMPLE_PATH: Path = REPO_ROOT / "example_config.yaml"

EXPECTED_OWNER = "Bob TBeam"
EXPECTED_OWNER_SHORT = "BOB"
EXPECTED_LATITUDE = "35.88888"
EXPECTED_LONGITUDE = "-93.88888"
EXPECTED_ALTITUDE = "304"


def _cli_exit(_message: str, return_value: int = 1) -> NoReturn:
    """Raise ``SystemExit`` in place of the production CLI-exit hook.

    Parameters
    ----------
    _message : str
        Ignored user-facing message.
    return_value : int
        Exit status carried by the raised exception.

    Returns
    -------
    NoReturn
        This function never returns.
    """
    raise SystemExit(return_value)


def _hooks() -> ConfigureHooks:
    """Build configure hooks wired to the real traversal runtime.

    Returns
    -------
    ConfigureHooks
        Dependency seams using the same traversal implementation as
        production dispatch.
    """
    return ConfigureHooks(
        cli_exit=cast(CliExit, _cli_exit),
        cli_print=MagicMock(),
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
        is_local_destination=MagicMock(return_value=True),
        post_seturl_stability_check=MagicMock(return_value=True),
        post_configure_reconnect_and_verify=MagicMock(),
        channel_url_matches_current_device_state=MagicMock(return_value=False),
        pace_configure_write=MagicMock(),
    )


def _unconfigured_node() -> Any:
    """Build a node double exposing real cached protobuf state.

    Returns
    -------
    Any
        Node double whose ``localConfig`` and ``moduleConfig`` hold factory
        default values, the way an unconfigured radio presents itself.
    """
    node = MagicMock()
    node.localConfig = localonly_pb2.LocalConfig()
    node.moduleConfig = localonly_pb2.LocalModuleConfig()
    # Marking each section the samples write as present in the cached
    # protobuf keeps the preview from requesting a section read.
    for name in (
        "bluetooth",
        "security",
        "display",
        "lora",
        "network",
        "position",
        "power",
    ):
        getattr(node.localConfig, name).SetInParent()
    node.moduleConfig.telemetry.SetInParent()
    return node


def _interface(node: Any) -> MagicMock:
    """Build a specced interface resolving to *node*.

    Parameters
    ----------
    node : Any
        Target node returned by ``getNode``.

    Returns
    -------
    MagicMock
        Autospecced ``MeshInterface`` double with a set connection event.
    """
    iface = create_autospec(MeshInterface, instance=True)
    iface.isConnected = threading.Event()
    iface.isConnected.set()
    iface.getNode.return_value = node
    return cast(MagicMock, iface)


def _install_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Install a no-op configure-runtime clock that records sleep requests.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Fixture used to swap the configure-runtime clock.

    Returns
    -------
    list[float]
        Sleep durations requested by the code under test.
    """
    current_time = time
    sleeps: list[float] = []
    monkeypatch.setattr(
        configure_actions,
        "time",
        SimpleNamespace(
            monotonic=current_time.monotonic,
            sleep=sleeps.append,
        ),
    )
    return sleeps


def _configure_args(path: Path) -> argparse.Namespace:
    """Build parsed ``--configure`` arguments for a preview call.

    Parameters
    ----------
    path : Path
        Configure document path.

    Returns
    -------
    argparse.Namespace
        Namespace without a ``dry_run`` attribute, matching focused doubles.
    """
    return argparse.Namespace(configure=[str(path)], dest="^local")


def _printed_lines(hooks: ConfigureHooks) -> list[str]:
    """Return every positional string printed through the hook reporter.

    Parameters
    ----------
    hooks : ConfigureHooks
        Hooks whose ``cli_print`` mock is inspected.

    Returns
    -------
    list[str]
        Printed positional arguments in order.
    """
    cli_print = cast(MagicMock, hooks.cli_print)
    return [str(call.args[0]) for call in cli_print.call_args_list if call.args]


def _assert_no_mutations(node: Any, sleeps: list[float]) -> None:
    """Assert that a preview run issued no device writes and no sleeps.

    Parameters
    ----------
    node : Any
        Target node double whose mutating seams are inspected.
    sleeps : list[float]
        Recorded sleep durations.
    """
    node.setOwner.assert_not_called()
    node.setURL.assert_not_called()
    node.setFixedPosition.assert_not_called()
    node.set_canned_message.assert_not_called()
    node.set_ringtone.assert_not_called()
    node.beginSettingsTransaction.assert_not_called()
    node.writeConfig.assert_not_called()
    node.commitSettingsTransaction.assert_not_called()
    node.requestConfig.assert_not_called()
    assert sleeps == []


def _load_sample(path: Path) -> dict[str, Any]:
    """Load one real sample document as a mapping.

    Parameters
    ----------
    path : Path
        Sample document path.

    Returns
    -------
    dict[str, Any]
        Parsed YAML mapping.
    """
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), f"{path.name} must be a mapping"
    return cast(dict[str, Any], document)


def _snake_case_key(key: str) -> str:
    """Normalize one mapping key to its snake_case spelling.

    Parameters
    ----------
    key : str
        Raw mapping key.

    Returns
    -------
    str
        Snake_case spelling of *key*.
    """
    return camel_to_snake(key)


def _normalize_keys(value: Any) -> Any:
    """Recursively rewrite mapping keys to snake_case.

    Parameters
    ----------
    value : Any
        Parsed YAML value.

    Returns
    -------
    Any
        Value whose mapping keys all use snake_case spellings.
    """
    if isinstance(value, dict):
        return {
            _snake_case_key(str(key)): _normalize_keys(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_normalize_keys(item) for item in value]
    return value


@pytest.mark.unit
@pytest.mark.parametrize(
    "sample_path", [CAMEL_SAMPLE_PATH, SNAKE_SAMPLE_PATH], ids=lambda p: p.name
)
def test_sample_previews_cleanly_on_unconfigured_node(
    sample_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real sample document previews its full plan without any device write.

    Parameters
    ----------
    sample_path : Path
        Checked-in sample document under test.
    monkeypatch : pytest.MonkeyPatch
        Fixture used to install the no-op configure-runtime clock.
    """
    node = _unconfigured_node()
    iface = _interface(node)
    hooks = _hooks()
    sleeps = _install_clock(monkeypatch)

    configure_actions._preview_configure_command(
        hooks, iface, _configure_args(sample_path), {}
    )

    printed = _printed_lines(hooks)
    assert printed[0] == CONFIGURE_PREVIEW_HEADER
    assert f"Would set device owner to {EXPECTED_OWNER}" in printed
    assert f"Would set device owner short to {EXPECTED_OWNER_SHORT}" in printed
    assert f"Would fix altitude at {EXPECTED_ALTITUDE} meters" in printed
    assert f"Would fix latitude at {EXPECTED_LATITUDE} degrees" in printed
    assert f"Would fix longitude at {EXPECTED_LONGITUDE} degrees" in printed
    assert "Would set device position" in printed
    assert "Would set lora.region = US (current: UNSET)" in printed
    assert "Would set position.gps_mode = ENABLED (current: DISABLED)" in printed
    assert "Would set security.serial_enabled = true (current: false)" in printed
    assert "Would set power.wait_bluetooth_secs = 60 (current: 0)" in printed
    _assert_no_mutations(node, sleeps)
    iface.getNode.assert_called_once()


@pytest.mark.unit
def test_samples_carry_the_same_supported_configuration() -> None:
    """Both samples describe one configuration with no unsupported writes.

    The camelCase and snake_case samples compare equal after key-name
    normalization, and neither document requests a channel URL, an unknown
    top-level key, or a field the schema marks deprecated.
    """
    camel = _normalize_keys(_load_sample(CAMEL_SAMPLE_PATH))
    snake = _normalize_keys(_load_sample(SNAKE_SAMPLE_PATH))

    assert camel == snake

    for document in (camel, snake):
        assert "user_prefs" not in document
        assert "channel_url" not in document
        config = document["config"]
        assert "device" not in config
        position = config["position"]
        assert "gps_enabled" not in position
        assert "gps_attempt_time" not in position
        assert config["security"]["serial_enabled"] is True
        assert config["position"]["gps_mode"] == "ENABLED"
        assert config["lora"]["region"] == "US"
