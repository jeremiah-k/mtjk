"""Offline unit tests for the directed auto-reply example.

The example module is loaded straight from its file so the tests exercise
the exact module a user runs, without hardware and without the
``examples`` marker.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from meshtastic import BROADCAST_NUM

_EXAMPLE_PATH = Path(__file__).resolve().parents[2] / "examples" / "replymessage.py"

_LOCAL_NODE_NUM = 123
_SENDER_NODE_NUM = 456


def _load_example() -> ModuleType:
    """Load the reply example as a module without executing its main entry."""
    spec = importlib.util.spec_from_file_location(
        "tests_replymessage_example", _EXAMPLE_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reply_message: ModuleType = _load_example()


def _packet(text: str, **overrides: Any) -> dict[str, Any]:
    """Build a received-text packet shaped like the runtime delivers."""
    packet: dict[str, Any] = {
        "decoded": {"text": text},
        "from": _SENDER_NODE_NUM,
        "to": _LOCAL_NODE_NUM,
        "channel": 0,
        "rxSnr": 6.0,
        "hopLimit": 3,
    }
    packet.update(overrides)
    return packet


def _interface(my_node_num: int | None = _LOCAL_NODE_NUM) -> MagicMock:
    """Build an interface double with a controllable local identity."""
    interface = MagicMock()
    if my_node_num is None:
        interface.myInfo = None
    else:
        interface.myInfo = SimpleNamespace(my_node_num=my_node_num)
    return interface


@pytest.mark.unit
def test_direct_message_gets_directed_acknowledgment() -> None:
    """A direct message gets the fixed acknowledgment addressed to its sender."""
    interface = _interface()

    reply_message.onReceive(_packet("private hello"), interface)

    interface.sendText.assert_called_once_with(
        reply_message._REPLY_ACK_TEXT, destinationId=_SENDER_NODE_NUM, channelIndex=0
    )
    sent_text = interface.sendText.call_args[0][0]
    assert sent_text == reply_message._REPLY_ACK_TEXT
    assert "private hello" not in sent_text


@pytest.mark.unit
def test_broadcast_origin_message_also_gets_directed_acknowledgment() -> None:
    """A channel-broadcast message is acknowledged to its sender, not the channel."""
    interface = _interface()

    reply_message.onReceive(
        _packet("hello everyone", to=BROADCAST_NUM, channel=2), interface
    )

    interface.sendText.assert_called_once()
    call = interface.sendText.call_args
    assert call.args[0] == reply_message._REPLY_ACK_TEXT
    assert call.kwargs["destinationId"] == _SENDER_NODE_NUM
    assert call.kwargs["destinationId"] != BROADCAST_NUM
    assert call.kwargs["channelIndex"] == 2


@pytest.mark.unit
def test_acknowledgment_is_fixed_short_content_free_text() -> None:
    """Every acknowledgment is the same short string and quotes nothing."""
    interface = _interface()

    long_text = "\U0001f6f0" * 4000
    reply_message.onReceive(_packet(long_text), interface)

    interface.sendText.assert_called_once()
    sent_text = interface.sendText.call_args[0][0]
    assert sent_text == reply_message._REPLY_ACK_TEXT
    assert len(sent_text) < 64
    assert long_text not in sent_text


@pytest.mark.unit
def test_missing_sender_gets_no_reply() -> None:
    """A packet without a source node number is not answered."""
    interface = _interface()
    packet = _packet("hello")
    del packet["from"]

    reply_message.onReceive(packet, interface)

    interface.sendText.assert_not_called()


@pytest.mark.unit
def test_boolean_sender_gets_no_reply() -> None:
    """A boolean source node number is not answered."""
    interface = _interface()

    reply_message.onReceive(_packet("hello", **{"from": True}), interface)

    interface.sendText.assert_not_called()


@pytest.mark.unit
def test_broadcast_sender_gets_no_reply() -> None:
    """A packet sourced from the broadcast node number is not answered."""
    interface = _interface()

    reply_message.onReceive(_packet("hello", **{"from": BROADCAST_NUM}), interface)

    interface.sendText.assert_not_called()


@pytest.mark.unit
def test_reserved_sender_gets_no_reply() -> None:
    """A packet sourced from a reserved low node number is not answered."""
    interface = _interface()

    reply_message.onReceive(_packet("hello", **{"from": 2}), interface)

    interface.sendText.assert_not_called()


@pytest.mark.unit
def test_self_message_gets_no_reply() -> None:
    """A packet sourced from our own node number is not answered."""
    interface = _interface()

    reply_message.onReceive(
        _packet("self hello", **{"from": _LOCAL_NODE_NUM}), interface
    )

    interface.sendText.assert_not_called()


@pytest.mark.unit
def test_missing_local_identity_gets_no_reply() -> None:
    """Without a known local identity no reply is sent."""
    interface = _interface(my_node_num=None)

    reply_message.onReceive(_packet("hello"), interface)

    interface.sendText.assert_not_called()


@pytest.mark.unit
def test_empty_text_gets_no_reply() -> None:
    """A packet without text content is not answered."""
    interface = _interface()

    reply_message.onReceive(_packet(""), interface)

    interface.sendText.assert_not_called()


@pytest.mark.unit
def test_legacy_quoted_echo_gets_no_reply() -> None:
    """The historical quoted auto-reply format is dropped by the echo guard."""
    interface = _interface()
    echo = "got msg 'hello' with rxSnr: 6.0 and hopLimit: 3"

    reply_message.onReceive(_packet(echo), interface)

    interface.sendText.assert_not_called()


@pytest.mark.unit
def test_acknowledgment_echo_gets_no_reply() -> None:
    """The fixed acknowledgment itself is dropped by the echo guard."""
    assert reply_message._REPLY_ACK_TEXT.startswith("got msg '")
    interface = _interface()

    reply_message.onReceive(_packet(reply_message._REPLY_ACK_TEXT), interface)

    interface.sendText.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("sender", [-1, 0x100000000])
def test_out_of_range_sender_gets_no_reply(sender: int) -> None:
    """A source outside the wire address range cannot receive an acknowledgment."""
    interface = _interface()

    reply_message.onReceive(_packet("hello", **{"from": sender}), interface)

    interface.sendText.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("destination", [None, True, "123", 789, 0x100000000])
def test_unrelated_or_invalid_destination_gets_no_reply(destination: object) -> None:
    """Only packets addressed to this node or broadcast get an acknowledgment."""
    interface = _interface()

    reply_message.onReceive(_packet("hello", to=destination), interface)

    interface.sendText.assert_not_called()
