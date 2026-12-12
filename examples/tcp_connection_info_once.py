"""Connect over TCP, print connection info once, then exit.

Purpose: demonstrate pubsub connection lifecycle callback with a bounded wait.
Transport scope: TCP only.
Behavior: subscribe to `meshtastic.connection.established`, wait up to
CONNECTION_WAIT_TIMEOUT_SEC for the callback, print `myInfo` once, and close
the interface. Exit 0 on success, TIMEOUT_EXIT_CODE if the callback never
arrives, and 1 if connecting fails or the session ends with an error.
Expected output: one object/line showing local radio info after connect, or a
timeout error line on stderr.
Cleanup/error handling: single close in the owning scope, unsubscribe in
`finally`, and a deterministic timeout exit code.
"""

import argparse
import sys
import threading

from pubsub import pub

from meshtastic.tcp_interface import TCPInterface

CONNECTION_WAIT_TIMEOUT_SEC = 30
# argparse exits with status 2 on a usage error, so the timeout needs its own.
TIMEOUT_EXIT_CODE = 3


def main() -> int:
    """Parse args, connect, and wait for the established callback."""
    parser = argparse.ArgumentParser(
        description="Print radio info on TCP connect and exit"
    )
    parser.add_argument("host", help="TCP hostname or IP of the Meshtastic node")
    args = parser.parse_args()

    topic = "meshtastic.connection.established"
    # TCPInterface can publish before its constructor returns. Keep the
    # identities until the caller can match its own interface.
    ready = threading.Condition()
    announced: list[object] = []

    def on_connection(interface: object) -> None:
        """Wake this invocation when a connection is announced."""
        with ready:
            announced.append(interface)
            ready.notify()

    pub.subscribe(on_connection, topic)
    connected_to_radio = False
    try:
        radio = TCPInterface(args.host)
        connected_to_radio = True
        try:
            with ready:
                connected = ready.wait_for(
                    lambda: any(item is radio for item in announced),
                    timeout=CONNECTION_WAIT_TIMEOUT_SEC,
                )
            if connected:
                print(radio.myInfo)
        finally:
            radio.close()
        if not connected:
            print(
                "Error: timed out waiting for connection callback",
                file=sys.stderr,
            )
            return TIMEOUT_EXIT_CODE
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        if connected_to_radio:
            print(f"Error: {exc}", file=sys.stderr)
        else:
            print(f"Error: Could not connect to {args.host}: {exc}", file=sys.stderr)
        return 1
    finally:
        pub.unsubscribe(on_connection, topic)


if __name__ == "__main__":
    raise SystemExit(main())
