"""Error contract when the optional websocket extra is absent.

``meshtastic.websocket_interface`` must stay importable without the
``websockets`` package so the CLI import graph keeps working, and a
connection attempt without the package must fail with an ``ImportError``
naming the extra, matching the missing-optional-dependency convention of
``meshtastic.ble_interface``.

The subprocess probe blocks every ``websockets`` module through a meta path
finder so the contract holds regardless of what the running environment has
installed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from meshtastic.cli import bootstrap
from meshtastic.cli.parser import parse_cli_args
from meshtastic.mesh_interface import MeshInterface
from meshtastic.websocket_interface import WebSocketInterface

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]

_BLOCKER_PROBE = """
import json
import sys


class _Block:
    \"\"\"Report every websockets module as missing.\"\"\"

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "websockets" or fullname.startswith("websockets."):
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None


sys.meta_path.insert(0, _Block())

report: dict = {}
module = None
try:
    import meshtastic.websocket_interface as module
    report["module_import"] = "ok"
except BaseException as exc:
    report["module_import"] = f"{type(exc).__name__}: {exc}"

try:
    import meshtastic.cli.bootstrap
    import meshtastic.cli.runtime

    report["cli_import"] = "ok"
except BaseException as exc:
    report["cli_import"] = f"{type(exc).__name__}: {exc}"

if module is not None:
    try:
        module.WebSocketInterface(
            "ws://127.0.0.1:1", connectNow=True, timeout=2.0, connectTimeout=2.0
        )
        report["construct"] = "ok"
    except BaseException as exc:
        report["construct"] = {
            "type": f"{type(exc).__module__}.{type(exc).__qualname__}",
            "message": str(exc),
            "is_import_error": isinstance(exc, ImportError),
            "is_stream_interface_error": isinstance(
                exc, module.StreamInterface.StreamInterfaceError
            ),
        }

print(json.dumps(report))
"""


def _run_blocked_probe() -> dict[str, Any]:
    """Import and connect with every websockets module reporting missing."""
    env = dict(os.environ)
    parts = [str(_REPO_ROOT)]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    proc = subprocess.run(
        [sys.executable, "-c", _BLOCKER_PROBE],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report: dict[str, Any] = json.loads(proc.stdout.strip().splitlines()[-1])
    return report


def test_module_and_cli_import_without_websockets_package() -> None:
    """The module and the CLI import graph import with the extra absent."""
    report = _run_blocked_probe()
    assert report["module_import"] == "ok"
    assert report["cli_import"] == "ok"


def test_connect_without_extra_raises_import_error_naming_extra() -> None:
    """A connect attempt without the extra raises an actionable ImportError."""
    report = _run_blocked_probe()["construct"]
    assert isinstance(report, dict)
    assert report["is_import_error"] is True
    assert "mtjk[websocket]" in str(report["message"])
    # Existing interface-error catchers keep working.
    assert report["is_stream_interface_error"] is True


def test_cli_websocket_transport_reports_missing_extra_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI websocket seam exits cleanly and names the missing extra."""
    # Prime the import cache first, then block, so the simulation is
    # deterministic regardless of test order.
    pytest.importorskip("websockets")
    import importlib

    importlib.import_module("websockets")
    for name in [m for m in sys.modules if m.startswith("websockets")]:
        monkeypatch.setitem(sys.modules, name, None)
    parser = argparse.ArgumentParser(add_help=False)
    args = parse_cli_args(
        parser,
        version="test",
        argv=["--websocket", "ws://127.0.0.1:1", "--info"],
    )
    hooks = MagicMock()
    hooks.cli_exit.side_effect = SystemExit(1)
    hooks.mesh_interface_error = MeshInterface.MeshInterfaceError
    hooks.websocket_interface = WebSocketInterface
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.run_common(args, parser, hooks)
    assert exc_info.value.code == 1
    message = hooks.cli_exit.call_args[0][0]
    assert message.startswith("[WebSocket]")
    assert "mtjk[websocket]" in message
