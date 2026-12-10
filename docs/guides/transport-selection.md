# Select local transport interfaces

Run `mtjk --list-interfaces` to list local NIC names, assigned addresses, and
Linux BlueZ controllers. Inventory does not scan for or connect to radios.
Malformed or unassigned interface IPs are omitted; a controller with incomplete
BlueZ properties is shown with a fallback name and unknown address/power state
rather than aborting the entire listing.

Select a Bluetooth controller for ordinary BLE commands or scans:

```bash
mtjk --ble-adapter hci0 --ble AA:BB:CC:DD:EE:FF --info
mtjk --ble-adapter hci1 --ble-scan
```

The Python equivalent is `BLEInterface(address, bleAdapter="hci0")` or
`BLEInterface.scan(adapter="hci0")`. Selection is retained across discovery
and reconnects. Explicit BLE controller selection requires Linux/BlueZ;
omitting it preserves the backend's normal default behavior.

For TCP, select a local NIC or one of its IP addresses:

```bash
mtjk --host radio.example:4403 --tcp-interface wlan0 --info
mtjk --host 100.100.100.100 --tcp-interface tailscale0 --info
mtjk --host 127.0.0.1:4403 --tcp-interface 127.0.0.1 --info
```

`TCPInterface(host, networkInterface="wlan0")` provides the same selection in
Python. Each connection attempt binds an address from that interface, matching
the destination's IP family. Names and assigned addresses depend on the host;
use the inventory instead of assuming the example names exist. Source binding
does not override the operating system's routes or enforce a VPN kill switch.

## Serial port selection

Without `--port`, the CLI auto-detects a serial port: it scans for candidate
ports and connects to the single candidate found, refusing to guess when more
than one is present. An auto-detected port must produce a Meshtastic response
within five seconds of the configuration request, so a silent port (radio
powered off, wrong cable, or a non-Meshtastic device) fails quickly with the
port named in the error instead of waiting out the full connection timeout.
A radio that is still booting can miss that window; select its port
explicitly to use the full timeout:

```bash
mtjk --port /dev/ttyACM0 --info
```

`SerialInterface(devPath="/dev/ttyACM0")` is the Python equivalent; construct
with no `devPath` to auto-detect.

## WebSocket PhoneAPI

Use the radio's web listener and a `ws://` or `wss://` URL. A bare server URL
uses `/api/v1/ws`.

```bash
mtjk --websocket wss://radio.example --info
mtjk --websocket wss://radio.example --websocket-ca ./radio-ca.pem --info
mtjk --websocket ws://127.0.0.1:9080 --info
```

Python callers can use `meshtastic.websocket_interface.WebSocketInterface`
with the same URL. Pass an SSL context through `tlsContext` to trust a local
CA. Use the direct listener URL because the transport rejects redirects.
Certificate and hostname verification are enabled by default for secure
connections. Use a cleartext listener only where its exposure is appropriate.
The underlying WebSocket API takes one client per endpoint. When another client
takes the slot, the interface ends its session. Call `connect()` explicitly to
reopen it.

`--websocket-ca` requires a nonempty CA path and a `wss://` URL. The
`--websocket` selector cannot be combined with `--noproto` or `--ble-scan`.
`WebSocketInterface` bounds its opening handshake with `connectTimeout`, which
defaults to ten seconds; the `timeout` argument is the budget for replies and
configuration operations.

The interface proxy accepts the same WebSocket URLs as a radio **source**
through `--interface-proxy-in`, bridging the packets to a different local
endpoint instead of speaking the PhoneAPI itself:

```bash
mtjk --interface-proxy-in wss://radio.example \
  --interface-proxy-ws-ca ./radio-ca.pem \
  --interface-proxy-out tcp:127.0.0.1:4403
```

In that mode the proxy is the radio's one WebSocket client; see
[interface proxy](interface-proxy.md) for the input scheme and the proxy-only
`--interface-proxy-ws-ca` flag. WebSocket remains unavailable as proxy output.

Proxy input and output can use different interfaces:

```bash
mtjk --interface-proxy-in tcp:127.0.0.1:4403 --tcp-interface lo \
  --interface-proxy-out ble-peripheral --interface-proxy-ble-adapter hci1 \
  --interface-proxy-ble-name MT_037b --interface-proxy-allow-public

mtjk --interface-proxy-in ble:AA:BB:CC:DD:EE:FF --ble-adapter hci0 \
  --interface-proxy-out tcp:127.0.0.1:4403 --interface-proxy-bind-interface lo
```

`--interface-proxy-bind-interface` overrides the host in the output URI with
one address from the selected NIC. It prefers the URI's IPv4/IPv6 family and
otherwise uses an available address. This creates one listener address;
it does not bind all addresses on the interface. Non-loopback binds still
require `--interface-proxy-allow-public`, checked against the selected address.
A selected listener that matches the upstream TCP endpoint and port is refused
rather than recursively connecting to itself.

For BLE-to-BLE relays, give the central and peripheral separate controllers
when the hardware cannot support both roles concurrently. A selected controller
must exist and be powered on; the backend reports unavailable controllers.

Hardware qualification on 2026-10-22: inventory listed both physical Bluetooth
adapters and the host's network interfaces. T1000-E USB serial → TCP with
`--interface-proxy-bind-interface lo`, followed by ordinary `--info` using
`--tcp-interface lo`, completed the real radio's configuration download.
A normal CLI BLE `--info` also completed against Docker meshtasticd with
`--ble-adapter hci1`, using a proxy started with
`--interface-proxy-ble-adapter hci0 --tcp-interface lo`. This test used the
unmodified CLI and explicit adapter flags, without overriding Bleak defaults.
