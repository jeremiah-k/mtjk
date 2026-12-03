"""Test coverage for the meshtastic/websocket_interface.py dependency guard."""

import builtins
import importlib
import sys
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.unit

# pylint: disable=import-outside-toplevel

_WS_IMPORT_TEST_MODULE_PREFIXES = (
    "websockets",
    "meshtastic.websocket_interface",
)


def _module_matches_prefix(name: str, prefixes: tuple[str, ...]) -> bool:
    """Return True when a module name is in or under one of the prefixes."""
    return any(name == prefix or name.startswith(f"{prefix}.") for prefix in prefixes)


def _snapshot_modules(prefixes: tuple[str, ...]) -> dict[str, ModuleType]:
    """Capture module objects for the provided prefixes."""
    return {
        name: module
        for name, module in sys.modules.items()
        if _module_matches_prefix(name, prefixes)
    }


def _restore_modules(
    snapshot: dict[str, ModuleType], prefixes: tuple[str, ...]
) -> None:
    """Restore captured modules and remove any modules created during the test."""
    for name in list(sys.modules.keys()):
        if _module_matches_prefix(name, prefixes):
            del sys.modules[name]
    sys.modules.update(snapshot)


def _forget_test_modules() -> None:
    """Remove the websocket modules so the guarded import runs again."""
    if "meshtastic.websocket_interface" in sys.modules:
        del sys.modules["meshtastic.websocket_interface"]
    for name in [
        m for m in sys.modules if m == "websockets" or m.startswith("websockets.")
    ]:
        del sys.modules[name]


class TestWebsocketInterfaceImportFailure:
    """Test import failure paths - these must be separate to not pollute imports."""

    def test_websockets_import_failure_raises_import_error(self) -> None:
        """Test that missing websockets raises ImportError with helpful message."""
        module_snapshot = _snapshot_modules(_WS_IMPORT_TEST_MODULE_PREFIXES)
        _forget_test_modules()

        # Mock import to raise ModuleNotFoundError for websockets
        original_import = builtins.__import__

        def mock_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "websockets" or name.startswith("websockets."):
                exc = ModuleNotFoundError(f"No module named '{name}'")
                exc.name = name.split(".")[0] if "." in name else name
                raise exc
            return original_import(name, *args, **kwargs)

        try:
            builtins.__import__ = mock_import
            with pytest.raises(ImportError) as ctx:
                importlib.import_module("meshtastic.websocket_interface")

            assert "WebSocket support requires the 'websockets' package" in str(
                ctx.value
            )
            assert "uv sync --locked" in str(ctx.value)
        finally:
            builtins.__import__ = original_import
            _restore_modules(module_snapshot, _WS_IMPORT_TEST_MODULE_PREFIXES)

    def test_non_websockets_module_not_found_raises_original(self) -> None:
        """Test that missing non-websockets modules re-raise the original error."""
        # Simulate a dependency of the websockets package failing under a
        # different module name; the guard must not swallow it.
        module_snapshot = _snapshot_modules(_WS_IMPORT_TEST_MODULE_PREFIXES)
        _forget_test_modules()

        original_import = builtins.__import__

        def mock_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "websockets":
                # The top-level package import succeeds
                return original_import(name, *args, **kwargs)
            if name == "websockets.asyncio.client":
                # But the sub-module import fails with a different module name
                exc = ModuleNotFoundError("No module named 'some_other_dep'")
                exc.name = "some_other_dep"
                raise exc
            return original_import(name, *args, **kwargs)

        try:
            builtins.__import__ = mock_import
            # This should raise the original ModuleNotFoundError, not an ImportError
            with pytest.raises(ModuleNotFoundError) as ctx:
                importlib.import_module("meshtastic.websocket_interface")

            assert "some_other_dep" in str(ctx.value)
        finally:
            builtins.__import__ = original_import
            _restore_modules(module_snapshot, _WS_IMPORT_TEST_MODULE_PREFIXES)
