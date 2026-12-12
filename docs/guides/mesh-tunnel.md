# IP tunnel over the mesh

The tunnel connects the Linux network stack to the mesh through a TUN
interface. It forwards outgoing IP packets to the mesh node matching the
destination address and writes incoming packets to the TUN interface.

## Requirements

The core package includes the tunnel. The Linux host needs all three of
the following.

- A kernel with TUN support and access to `/dev/net/tun`.
- An architecture supported by the adapter’s asm-generic TUN ioctl
  encoding, such as x86, Arm or RISC-V.
- The `ip` utility from iproute2 to configure the interface address and MTU.

Creating the TUN interface requires elevated privileges. Run the command
with `sudo` or use a launcher that grants `CAP_NET_ADMIN` only to the
tunnel process. Granting capabilities to a shared Python interpreter
would give them to every script it runs.

## Entry points

Choose one of these commands and substitute your radio’s serial port.

```shell
# CLI tunnel mode on Linux
sudo mtjk --port /dev/ttyUSB0 --tunnel

# Installed console script
sudo mesh-tunnel --port /dev/ttyUSB0
```

Both commands accept the CLI connection options, including `--port`,
`--host` and `--ble`. Use `--subnet` to select a two-octet subnet prefix.
This example sets the default prefix explicitly.

```shell
sudo mtjk --port /dev/ttyUSB0 --tunnel --subnet 10.115
```

## Addressing

The final two octets come from the low 16 bits of the node number, high
octet first. For example, node `0xabcd1234` maps to `10.115.18.52` on
the default subnet. An address ending in `.255.255` maps to the mesh
broadcast address `^all`. If several nodes share the same suffix, the
lookup uses the first matching node with a usable ID in database order.
Check for collisions before relying on a tunnel address.

The tunnel sets the MTU to the maximum mesh data payload. Keep packets
within that limit when the sender requires delivery without fragmentation.

## Lifecycle

One tunnel can own the process slot at a time. Opening a second tunnel
during startup, operation or shutdown raises `Tunnel.TunnelError`. The
[compatibility contract](../compatibility.md) describes how long a reader
or an in-flight send can keep the slot reserved.

Press Ctrl+C to close the CLI session. Python callers should call
`close()` on the `meshtastic.tunnel.Tunnel` instance in a `finally` block.
Linux assigns the interface a numeric suffix. Use `ip link show` to
inspect the actual interface name, which may differ from `mesh0`.
