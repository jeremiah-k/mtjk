"""Record the intentionally supported command spellings of the installed CLI.

Purpose: pin the small familiarity surface this fork keeps — one parser list
for ``--configure`` and ``--import-config``, ``--set``, ``--get``,
``--export-config``, and the rejection of an unsupported spelling.
Transport scope: none. The example is device-free and network-free: it parses
command lines through the installed parser and runs one module-entry
subprocess that exits inside argument parsing, before any transport starts.
Behavior: parse one mixed-order command line and assert the parsed state,
then run ``python -m meshtastic --config-import ...`` and assert exit status
2 with the spelling named on stderr.
Expected output: one ``OK ...`` line per recorded contract and a final
``PASS supported_cli_commands`` line. Any mismatch raises ``AssertionError``
and exits non-zero.

Run against an installed distribution (wheel or sdist in a virtual
environment, outside the source tree); the artifact smoke gate runs it in
exactly that setting. The console scripts and ``python -m meshtastic`` share
one entry point, so the subprocess check covers the installed CLI executable.
"""

from __future__ import annotations

import argparse
import subprocess
import sys

from meshtastic.cli.parser import parse_cli_args
from meshtastic.version import get_active_version

UNSUPPORTED_SPELLING = "--config-import"
SUBPROCESS_TIMEOUT_SECONDS = 60


def _assert_parsed_state() -> None:
    """Parse one mixed-order command line and assert the recorded state."""
    parser = argparse.ArgumentParser(add_help=False)
    args = parse_cli_args(
        parser,
        version=get_active_version(),
        argcomplete_module=None,
        argv=[
            "--import-config",
            "alpha.yaml",
            "--set",
            "lora.hop_limit",
            "3",
            "--configure",
            "beta.yaml",
            "--get",
            "lora.region",
            "--export-config",
        ],
    )
    # --configure and --import-config populate one ordered list.
    assert args.configure == ["alpha.yaml", "beta.yaml"], args.configure
    print("OK configure/import-config share one ordered import list")
    assert args.set == [["lora.hop_limit", "3"]], args.set
    print("OK --set parsed as FIELD VALUE pairs")
    assert args.get == [["lora.region"]], args.get
    print("OK --get parsed")
    assert args.export_config == "-", args.export_config
    print("OK --export-config defaults to stdout ('-')")


def _assert_unsupported_spelling_rejected() -> None:
    """Run the installed module entry and assert the spelling is rejected."""
    completed = subprocess.run(
        [sys.executable, "-m", "meshtastic", UNSUPPORTED_SPELLING, "synthetic.yaml"],
        capture_output=True,
        check=False,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    assert completed.returncode == 2, (completed.returncode, completed.stderr)
    assert UNSUPPORTED_SPELLING in completed.stderr, completed.stderr
    print(f"OK unsupported spelling {UNSUPPORTED_SPELLING} rejected with exit 2")


def main() -> int:
    """Assert every recorded command-spelling contract."""
    if not __debug__:
        raise RuntimeError("Contract examples require assertions to be enabled")
    _assert_parsed_state()
    _assert_unsupported_spelling_rejected()
    print("PASS supported_cli_commands")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:  # pragma: no cover - interactive interrupt
        raise SystemExit(130) from None
