"""Contracts for fork-adjustable product and CLI branding."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from packaging.requirements import Requirement

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from meshtastic import _branding as branding

_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.unit
def test_product_name_is_single_runtime_branding_switch() -> None:
    """Distribution, primary CLI, and display branding should share one source."""
    assert branding.DISTRIBUTION_NAME == branding.PRODUCT_NAME
    assert branding.PRIMARY_CLI_NAME == branding.PRODUCT_NAME
    expected_display_name = (
        branding.UPSTREAM_DISPLAY_NAME
        if branding.PRODUCT_NAME == branding.UPSTREAM_PRODUCT_NAME
        else f"{branding.UPSTREAM_DISPLAY_NAME} ({branding.PRODUCT_NAME} fork)"
    )
    assert branding.PROJECT_DISPLAY_NAME == expected_display_name
    expected_repository = (
        branding.UPSTREAM_REPOSITORY_URL
        if branding.PRODUCT_NAME == branding.UPSTREAM_PRODUCT_NAME
        else branding.FORK_REPOSITORY_URL
    )
    assert branding.PROJECT_REPOSITORY_URL == expected_repository
    assert branding.PROJECT_ISSUE_URL == f"{expected_repository}/issues"

    if branding.PRODUCT_NAME == branding.UPSTREAM_PRODUCT_NAME:
        assert branding.COMPATIBILITY_CLI_NAMES == ()
    else:
        assert branding.COMPATIBILITY_CLI_NAMES == (branding.UPSTREAM_PRODUCT_NAME,)


@pytest.mark.unit
def test_format_cli_version_includes_product_identity() -> None:
    """Version output should identify the distribution, not print a bare version."""
    assert branding._format_cli_version("2.7.11.post5") == (
        f"{branding.PRIMARY_CLI_NAME} 2.7.11.post5"
    )


@pytest.mark.unit
def test_packaging_metadata_tracks_branding_contract() -> None:
    """Static install-time metadata must stay synchronized with runtime branding."""
    pyproject = tomllib.loads(
        (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    project = pyproject["project"]
    scripts = project["scripts"]

    assert project["name"] == branding.DISTRIBUTION_NAME
    expected_cli_names = {
        branding.PRIMARY_CLI_NAME,
        *branding.COMPATIBILITY_CLI_NAMES,
    }
    actual_cli_names = {
        name
        for name, target in scripts.items()
        if target == "meshtastic.__main__:_console_main"
    }
    assert actual_cli_names == expected_cli_names


@pytest.mark.unit
def test_shared_optional_dependency_constraints_stay_synchronized() -> None:
    """Powermon copies of analysis dependencies must retain identical bounds."""
    pyproject = tomllib.loads(
        (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    analysis = {
        requirement.name: str(requirement.specifier)
        for value in pyproject["project"]["optional-dependencies"]["analysis"]
        for requirement in (Requirement(value),)
    }
    powermon = {
        requirement.name: str(requirement.specifier)
        for value in pyproject["dependency-groups"]["powermon"]
        for requirement in (Requirement(value),)
    }

    for shared_name in ("parse", "platformdirs", "pyarrow"):
        assert powermon[shared_name] == analysis[shared_name]


@pytest.mark.unit
def test_analysis_extra_declares_the_direct_numpy_import() -> None:
    """The analysis module imports numpy, so its extra must declare it."""
    pyproject = tomllib.loads(
        (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    extra_names = {
        requirement.name
        for value in pyproject["project"]["optional-dependencies"]["analysis"]
        for requirement in (Requirement(value),)
    }

    assert "numpy" in extra_names


@pytest.mark.unit
def test_pandas_type_stubs_stay_in_development() -> None:
    """pandas-stubs belongs to the dev group, not the published analysis extra."""
    pyproject = tomllib.loads(
        (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    extra_names = {
        requirement.name
        for value in pyproject["project"]["optional-dependencies"]["analysis"]
        for requirement in (Requirement(value),)
    }
    dev_names = {
        requirement.name
        for value in pyproject["dependency-groups"]["dev"]
        for requirement in (Requirement(value),)
    }

    assert "pandas-stubs" not in extra_names
    assert "pandas-stubs" in dev_names


@pytest.mark.unit
def test_uv_build_backend_is_exactly_pinned() -> None:
    """Release artifacts must not drift to a newer build backend implicitly."""
    pyproject = tomllib.loads(
        (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    backend_requirements = pyproject["build-system"]["requires"]

    assert len(backend_requirements) == 1
    backend = Requirement(backend_requirements[0])
    exact_pins = list(backend.specifier)
    assert backend.name == "uv_build"
    assert len(exact_pins) == 1
    assert exact_pins[0].operator == "=="
