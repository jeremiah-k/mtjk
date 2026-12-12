"""Offline unit tests for the pubsub listener contract of the example scripts.

The library publishes ``meshtastic.receive`` with ``packet`` and ``interface``
keyword arguments (receive pipeline) and ``meshtastic.connection.established``
with an ``interface`` keyword argument. These tests load the example modules
straight from their files and exercise their listeners on a private pubsub
topic tree in both publication orders, so the keyword contract is checked
without hardware, without the ``examples`` marker, and without touching the
process-global topic tree.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest
from pubsub.core.publisher import Publisher

_EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "examples"

_RECEIVE_TOPIC = "meshtastic.receive"
_CONNECTION_TOPIC = "meshtastic.connection.established"

_EXAMPLE2_MODULE_NAME = "tests_pubsub_example2_example"
_SEND_RECEIVE_MODULE_NAME = "tests_tcp_pubsub_send_receive_example"


def _load_example(path: Path, module_name: str) -> ModuleType:
    """Load an example script as a module without executing its main entry."""
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_example2() -> ModuleType:
    """Load the pub_sub_example2 script."""
    return _load_example(_EXAMPLES_DIR / "pub_sub_example2.py", _EXAMPLE2_MODULE_NAME)


def _load_send_receive() -> ModuleType:
    """Load the tcp_pubsub_send_and_receive script."""
    return _load_example(
        _EXAMPLES_DIR / "tcp_pubsub_send_and_receive.py", _SEND_RECEIVE_MODULE_NAME
    )


@pytest.fixture
def publisher() -> Publisher:
    """Provide a pubsub publisher backed by a private topic tree."""
    return Publisher()


def _publish_receive_packet(publisher: Publisher) -> MagicMock:
    """Publish one receive packet the way the receive pipeline does."""
    facade = MagicMock()
    publisher.sendMessage(
        _RECEIVE_TOPIC, packet={"decoded": {"text": "hi"}}, interface=facade
    )
    return facade


def test_example2_receive_listener_accepts_published_keywords(
    publisher: Publisher, capsys: pytest.CaptureFixture[str]
) -> None:
    """Subscribe-first delivery reaches the example2 receive listener by keyword."""
    example = _load_example2()

    publisher.subscribe(example.onReceive, _RECEIVE_TOPIC)
    _publish_receive_packet(publisher)

    assert "Received:" in capsys.readouterr().out


def test_example2_receive_listener_survives_defined_topic_subscription(
    publisher: Publisher, capsys: pytest.CaptureFixture[str]
) -> None:
    """The example2 receive listener validates against the publication-defined topic."""
    example = _load_example2()

    # Publish first so the topic definition carries the runtime keyword set.
    publisher.sendMessage(_RECEIVE_TOPIC, packet={}, interface=None)
    publisher.subscribe(example.onReceive, _RECEIVE_TOPIC)
    _publish_receive_packet(publisher)

    assert "Received:" in capsys.readouterr().out


def test_send_receive_listener_accepts_published_keywords(
    publisher: Publisher, capsys: pytest.CaptureFixture[str]
) -> None:
    """Subscribe-first delivery reaches the send-and-receive listener by keyword."""
    example = _load_send_receive()

    publisher.subscribe(example.on_receive, _RECEIVE_TOPIC)
    _publish_receive_packet(publisher)

    assert "Received:" in capsys.readouterr().out


def test_send_receive_listener_survives_defined_topic_subscription(
    publisher: Publisher, capsys: pytest.CaptureFixture[str]
) -> None:
    """The send-and-receive listener validates against the publication-defined topic."""
    example = _load_send_receive()

    publisher.sendMessage(_RECEIVE_TOPIC, packet={}, interface=None)
    publisher.subscribe(example.on_receive, _RECEIVE_TOPIC)
    _publish_receive_packet(publisher)

    assert "Received:" in capsys.readouterr().out


def test_example2_connection_listener_receives_interface_and_sends_greeting(
    publisher: Publisher,
) -> None:
    """The example2 connection listener sends its greeting on the delivered interface."""
    example = _load_example2()

    publisher.subscribe(example.onConnection, _CONNECTION_TOPIC)

    facade = MagicMock()
    publisher.sendMessage(_CONNECTION_TOPIC, interface=facade)

    facade.sendText.assert_called_once_with("hello mesh")


def test_send_receive_connection_listener_receives_interface_and_sends_greeting(
    publisher: Publisher,
) -> None:
    """The send-and-receive connection listener sends on the delivered interface."""
    example = _load_send_receive()

    publisher.subscribe(example.on_connection, _CONNECTION_TOPIC)

    facade = MagicMock()
    publisher.sendMessage(_CONNECTION_TOPIC, interface=facade)

    facade.sendText.assert_called_once_with("hello mesh")
