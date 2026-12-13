"""The device-free local contract examples pass against this tree.

The artifact smoke gate runs these examples against installed wheel and sdist
cells where only the distribution is importable. Here they run against the
working tree so a regression surfaces in the fast test lane without building
artifacts.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
EXAMPLES_DIR: Path = REPO_ROOT / "examples"
EXAMPLE_TIMEOUT_SECONDS = 120

CONTRACT_EXAMPLES = (
    "configuration_round_trip.py",
    "delivery_outcomes.py",
    "supported_cli_commands.py",
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("example", CONTRACT_EXAMPLES)
def test_contract_example_passes(example: str) -> None:
    """One device-free example asserts its recorded expectations and passes."""
    result = subprocess.run(
        [sys.executable, str(EXAMPLES_DIR / example)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=EXAMPLE_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == 0, (
        f"{example} failed with exit {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert f"PASS {Path(example).stem}" in result.stdout.splitlines(), result.stdout


@pytest.mark.parametrize("example", CONTRACT_EXAMPLES)
def test_contract_example_refuses_disabled_assertions(example: str) -> None:
    """Direct optimized execution must not silently report a false PASS."""
    result = subprocess.run(
        [sys.executable, "-O", str(EXAMPLES_DIR / example)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=EXAMPLE_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode != 0
    assert "Contract examples require assertions to be enabled" in result.stderr
    assert f"PASS {Path(example).stem}" not in result.stdout.splitlines()
