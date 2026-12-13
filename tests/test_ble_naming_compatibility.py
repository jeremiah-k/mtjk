"""Naming compatibility checks for the BLE public surface."""

import asyncio
import warnings
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from meshtastic.interfaces.ble import BLEClient, BLEInterface
from meshtastic.interfaces.ble.constants import (
    FROMNUM_UUID,
    LEGACY_LOGRADIO_UUID,
    LOGRADIO_UUID,
)
from meshtastic.interfaces.ble.notifications import (
    BLENotificationDispatcher,
    NotificationManager,
)

pytestmark = pytest.mark.unit


class _RecordingNotifyClient:
    """BLE client double that records callbacks registered via start_notify."""

    def __init__(self) -> None:
        self.registered: dict[str, Any] = {}

    def has_characteristic(self, uuid: str) -> bool:
        """Report all notification characteristics as supported."""
        return uuid in (LEGACY_LOGRADIO_UUID, LOGRADIO_UUID, FROMNUM_UUID)

    def start_notify(
        self,
        characteristic: str,
        callback: Any,
        *,
        timeout: float | None = None,
    ) -> None:
        """Record the callback a backend notification would deliver to."""
        self.registered[characteristic] = callback

    def stop_notify(self, characteristic: str, *, timeout: float | None = None) -> None:
        """Forget the callback for a stopped notification."""
        self.registered.pop(characteristic, None)


def test_ble_notification_callbacks_receive_positional_arguments() -> None:
    """BLE callbacks are invoked positionally; any first-parameter name works."""
    dispatcher = BLENotificationDispatcher(
        notification_manager=NotificationManager(),
        error_handler_provider=lambda: None,
        trigger_read_event=lambda: None,
        registration_current_provider=lambda _client, _epoch: True,
    )
    received: dict[str, tuple[object, object]] = {}

    def legacy_log_handler(ble_session: object, payload: object) -> None:
        received["legacy"] = (ble_session, payload)

    def log_handler(notice_source: object, raw_payload: object) -> None:
        received["log"] = (notice_source, raw_payload)

    def from_num_handler(any_first_name: object, bytes_in: object) -> None:
        received["fromnum"] = (any_first_name, bytes_in)

    iface_stub = SimpleNamespace(BLEError=RuntimeError, _connection_session_epoch=0)
    client = _RecordingNotifyClient()
    dispatcher.register_notifications(
        cast(Any, iface_stub),
        cast(Any, client),
        legacy_log_handler=legacy_log_handler,
        log_handler=log_handler,
        from_num_handler=from_num_handler,
    )

    sender = object()
    payload = b"\x01\x02\x03\x04"
    for uuid in (LEGACY_LOGRADIO_UUID, LOGRADIO_UUID, FROMNUM_UUID):
        handler = client.registered[uuid]
        # The BLE backend invokes notification callbacks positionally.
        handler(sender, payload)

    assert received["legacy"] == (sender, payload)
    assert received["log"] == (sender, payload)
    assert received["fromnum"] == (sender, payload)


def test_ble_interface_naming_compatibility() -> None:
    """Verify BLEInterface exposes the intended compatibility/public method names."""
    # We don't need to actually connect, just check for attribute existence
    assert hasattr(BLEInterface, "findDevice")
    assert hasattr(BLEInterface, "find_device")
    # Legacy public callbacks from master must remain available
    assert hasattr(BLEInterface, "from_num_handler")
    assert hasattr(BLEInterface, "log_radio_handler")
    assert hasattr(BLEInterface, "legacy_log_radio_handler")


def test_ble_client_naming_compatibility() -> None:
    """Verify BLEClient exposes pre-refactor-compatible names plus selected promotions."""
    # Established public API on master
    assert hasattr(BLEClient, "discover")
    assert hasattr(BLEClient, "pair")
    assert hasattr(BLEClient, "connect")
    assert hasattr(BLEClient, "disconnect")
    assert hasattr(BLEClient, "read_gatt_char")
    assert hasattr(BLEClient, "write_gatt_char")
    assert hasattr(BLEClient, "has_characteristic")
    assert hasattr(BLEClient, "start_notify")
    assert hasattr(BLEClient, "close")
    # Legacy master methods must remain callable for backward compatibility
    assert hasattr(BLEClient, "async_await")
    assert hasattr(BLEClient, "async_run")
    # Explicit low-risk promotions
    assert hasattr(BLEClient, "isConnected")
    assert hasattr(BLEClient, "stopNotify")
    assert hasattr(BLEClient, "is_connected")
    assert hasattr(BLEClient, "stop_notify")


def test_ble_module_level_naming_compatibility() -> None:
    """Verify internal gating helpers are not leaked as interface module aliases."""
    from meshtastic.interfaces.ble import interface

    assert not hasattr(interface, "addr_key")
    assert not hasattr(interface, "is_currently_connected_elsewhere")


def test_reconnect_policy_naming_compatibility() -> None:
    """ReconnectPolicy is internal and uses snake_case canonical names."""
    from meshtastic.interfaces.ble.policies import ReconnectPolicy

    assert hasattr(ReconnectPolicy, "next_attempt")
    assert hasattr(ReconnectPolicy, "get_attempt_count")
    assert not hasattr(ReconnectPolicy, "nextAttempt")
    assert not hasattr(ReconnectPolicy, "getAttemptCount")


def test_ble_client_legacy_async_aliases_delegate() -> None:
    """Legacy BLEClient async aliases should delegate to canonical underscored methods."""
    client = object.__new__(BLEClient)
    async_await_mock = MagicMock(return_value="await-ok")
    async_run_mock = MagicMock(return_value="run-ok")
    cast(Any, client)._async_await = async_await_mock
    cast(Any, client)._async_run = async_run_mock

    coro_await = asyncio.sleep(0)
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            assert client.async_await(coro_await, timeout=1.5) == "await-ok"
        assert not any(issubclass(w.category, DeprecationWarning) for w in caught)
        async_await_mock.assert_called_once_with(coro_await, timeout=1.5)
    finally:
        coro_await.close()

    coro_run = asyncio.sleep(0)
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            assert cast(Any, client.async_run(coro_run)) == "run-ok"
        assert not any(issubclass(w.category, DeprecationWarning) for w in caught)
        async_run_mock.assert_called_once_with(coro_run)
    finally:
        coro_run.close()


def test_ble_interface_legacy_handler_aliases_delegate() -> None:
    """Legacy BLEInterface handler aliases should delegate to canonical underscored handlers."""
    iface = object.__new__(BLEInterface)
    sender = object()
    payload = b"\x01\x02\x03\x04"

    from_num_mock = MagicMock()
    log_mock = MagicMock()
    legacy_log_mock = MagicMock()

    cast(Any, iface)._from_num_handler = from_num_mock
    cast(Any, iface)._log_radio_handler = log_mock
    cast(Any, iface)._legacy_log_radio_handler = legacy_log_mock

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        iface.from_num_handler(sender, payload)
    assert not any(issubclass(w.category, DeprecationWarning) for w in caught)
    from_num_mock.assert_called_once_with(sender, payload)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(iface.log_radio_handler(sender, payload))
    assert not any(issubclass(w.category, DeprecationWarning) for w in caught)
    log_mock.assert_called_once_with(sender, payload)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(iface.legacy_log_radio_handler(sender, payload))
    assert not any(issubclass(w.category, DeprecationWarning) for w in caught)
    legacy_log_mock.assert_called_once_with(sender, payload)


def test_ble_find_device_shim_is_silent_and_delegates() -> None:
    """find_device should remain callable, delegate to findDevice, and stay silent."""
    iface = object.__new__(BLEInterface)
    delegate = MagicMock(return_value=object())
    cast(Any, iface).findDevice = delegate

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = iface.find_device("abc")

    delegate.assert_called_once_with("abc")
    assert result is delegate.return_value
    assert not any(issubclass(w.category, DeprecationWarning) for w in caught)


def test_ble_interface_ble_address_shim_delegates_to_ble_address() -> None:
    """ble_address should delegate to bleAddress and remain silent."""
    iface = object.__new__(BLEInterface)
    iface.address = "AA:BB:CC:DD:EE:FF"
    iface.client = None

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        camel = iface.bleAddress
        snake = iface.ble_address

    assert camel == "AA:BB:CC:DD:EE:FF"
    assert snake is camel
    assert not any(issubclass(w.category, DeprecationWarning) for w in caught)


def test_ble_client_ble_address_shim_delegates_to_ble_address() -> None:
    """ble_address should delegate to bleAddress on BLEClient and remain silent."""
    client = object.__new__(BLEClient)
    client.address = "11:22:33:44:55:66"

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        camel = client.bleAddress
        snake = client.ble_address

    assert camel == "11:22:33:44:55:66"
    assert snake is camel
    assert not any(issubclass(w.category, DeprecationWarning) for w in caught)
