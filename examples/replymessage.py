"""Auto-reply to received text messages.

Purpose: demonstrate receive callback + generated reply flow.
Transport scope: Serial default, optional TCP/BLE.
Behavior: listens for text, prints message metadata, and sends one short,
content-free acknowledgment addressed to the sending node on the channel
the message arrived on. Only messages addressed to this node or broadcast
are acknowledged. Direct and broadcast messages are treated the
same way: every acknowledgment is addressed to its sender, which is
deliberately stricter than the CLI ``--reply`` behavior, where a broadcast
message keeps a quoted reply to the whole channel. Addressing a message
to one node does not by itself guarantee confidentiality.
Expected output: "Connected..." plus message/acknowledgment lines while running.
Cleanup/error handling: clear connect failures and graceful Ctrl+C close.
"""

import argparse
import time
from typing import Any, TypeGuard

from pubsub import pub

import meshtastic.ble_interface
import meshtastic.serial_interface
import meshtastic.tcp_interface
from meshtastic import BROADCAST_NUM
from meshtastic.mesh_interface import MeshInterface

# Type alias for the union of supported interface types
Interface = (
    meshtastic.serial_interface.SerialInterface
    | meshtastic.ble_interface.BLEInterface
    | meshtastic.tcp_interface.TCPInterface
)

# Prefix shared by generated replies so a peer's auto-reply echo guard
# drops this example's acknowledgment instead of answering it with
# another reply.
_REPLY_ECHO_PREFIX = "got msg '"
# Fixed, content-free acknowledgment. It starts with _REPLY_ECHO_PREFIX,
# so neither this example nor a peer's echo guard answers an
# acknowledgment with another reply.
_REPLY_ACK_TEXT = "got msg 'ack'"
# Node numbers reserved for future protocol use never identify a peer.
_RESERVED_NODE_NUM_MAX = 3


def _is_replyable_sender(value: object) -> TypeGuard[int]:
    """Report whether a packet source can receive a directed reply.

    Booleans are ``int`` subclasses but never valid node numbers. The
    broadcast number, the reserved low node numbers, and negative values
    never identify a single reachable peer.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return _RESERVED_NODE_NUM_MAX < value < BROADCAST_NUM


def onReceive(packet: dict[str, Any], interface: MeshInterface) -> None:
    """Acknowledge each received text message directly to its sender."""
    text: str | None = packet.get("decoded", {}).get("text")
    if not text:
        return
    my_info = interface.myInfo
    if my_info is None:
        return
    # Prevent infinite loop: ignore own messages and auto-reply echoes
    if packet.get("from") == my_info.my_node_num:
        return
    if text.startswith(_REPLY_ECHO_PREFIX):
        return
    destination = packet.get("to")
    if (
        not isinstance(destination, int)
        or isinstance(destination, bool)
        or destination not in (my_info.my_node_num, BROADCAST_NUM)
    ):
        return
    sender = packet.get("from")
    if not _is_replyable_sender(sender):
        return
    channel_index = packet.get("channel", 0)
    print(f"message: {text}")
    print(f"Sending acknowledgment to {sender} on channel {channel_index}")
    interface.sendText(
        _REPLY_ACK_TEXT,
        destinationId=sender,
        channelIndex=channel_index,
    )


def onConnection(  # pylint: disable=unused-argument
    interface: MeshInterface, topic: Any = pub.AUTO_TOPIC
) -> None:
    """Handle a connection established event."""
    print("Connected. Will acknowledge received messages while running.")


def main() -> int:
    """Parse args, connect to a radio, and acknowledge received messages."""
    parser = argparse.ArgumentParser(description="Meshtastic Auto-Reply Feature Demo")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--host", help="Connect via TCP to this hostname or IP")
    group.add_argument("--ble", help="Connect via BLE to this MAC address")

    args = parser.parse_args()

    pub.subscribe(onReceive, "meshtastic.receive")
    pub.subscribe(onConnection, "meshtastic.connection.established")

    iface: Interface | None = None

    # defaults to serial, use --host for TCP or --ble for Bluetooth
    try:
        if args.host:
            # note: timeout only applies after connection, not during the initial connect attempt
            # TCPInterface.myConnect() calls socket.create_connection() without a timeout
            iface = meshtastic.tcp_interface.TCPInterface(
                hostname=args.host, timeout=10
            )
        elif args.ble:
            iface = meshtastic.ble_interface.BLEInterface(address=args.ble, timeout=10)
        else:
            iface = meshtastic.serial_interface.SerialInterface(timeout=10)
    except KeyboardInterrupt as exc:
        raise SystemExit(0) from exc
    except Exception as exc:
        print(f"Error: Could not connect. {exc}")
        return 1

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        if iface:
            iface.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
