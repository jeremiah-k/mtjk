# Copilot Instructions for Meshtastic Python

> **Canonical policy lives elsewhere.** `AGENTS.md` (naming, compatibility,
> deprecation markers), `docs/contributing.md` (workflow, validation,
> quality-tool ownership), `docs/compatibility.md` (the authoritative
> compatibility inventory) and `docs/architecture.md` (responsibilities and
> resource ownership) are the sources of truth. This file is orientation only:
> it must not restate or contradict them.

## Project Overview

This is the Meshtastic Python library and CLI - a Python API for interacting with Meshtastic mesh radio devices. It supports communication via Serial, TCP, and BLE interfaces.

## Technology Stack

- **Language**: Python 3.11+ (3.11–3.15 supported)
- **Package Manager**: uv (`uv sync --locked`, `uv run --locked`)
- **Testing**: pytest with hypothesis for property-based testing
- **Linting**: pylint (library and examples), Ruff (tests and maintained Python surfaces)
- **Type Checking**: mypy `--strict`, enforced in CI and by `make ci`
- **Documentation**: pdoc 16 (`make docs`)
- **License**: GPL-3.0

## Project Structure

```text
meshtastic/           # Main library package
├── __init__.py       # Core interface classes and pub/sub topics
├── __main__.py       # CLI entry point (compatibility facade)
├── mesh_interface.py # Base interface class for all connection types
├── serial_interface.py
├── tcp_interface.py
├── ble_interface.py  # BLE compatibility facade (includes legacy Bleak exports)
├── interfaces/       # Modular interface implementations
│   └── ble/          # BLE subsystem — large and internal; read the directory
├── node.py           # Node representation and configuration
├── protobuf/         # Generated Protocol Buffer files (*_pb2.py, *_pb2.pyi)
├── powermon/         # Power monitoring tools
├── analysis/         # Data analysis tools
├── cli/              # Internal CLI runtime (parser, bootstrap, actions)
├── mesh_interface_runtime/  # Internal MeshInterface runtime decomposition
└── node_runtime/     # Internal Node runtime decomposition
examples/             # Usage examples
protobufs/            # Protocol Buffer source definitions
tests/                # Root test tree (BLE-focused)
```

Tests live in two trees: `meshtastic/tests/` (library and CLI tests) and `tests/`
(BLE-focused suites).

## Coding Standards

### Style Guidelines

- Follow PEP 8 style conventions
- Use type hints for function parameters and return values
- Document public functions and classes with docstrings
- Use NumPy-style docstrings for new and edited docstrings (Ruff pydocstyle convention)
- Prefer explicit imports over wildcard imports
- Use `logging` module instead of print statements for debug output

### Type Annotations

- Project typing baseline is Python 3.11+.
- Use PEP 604 unions (`X | None`, `A | B`) and built-in generics (`dict[K, V]`, `list[T]`, `tuple[T, ...]`) in new and edited annotations.
- Protobuf types are in `meshtastic.protobuf.*_pb2` modules.
- Full rules, including when _not_ to churn annotations: `docs/contributing.md`,
  "Python and typing baseline".

### Naming and compatibility

See `AGENTS.md` ("Naming Conventions", "Deprecation Tracking") and
`docs/compatibility.md` for naming rules, exceptions, marker scope, and BLE
collaborator rules. Follow the canonical documents rather than introducing
additional naming or compatibility rules here.

### Error Handling

- Use custom exception classes when appropriate (e.g., `MeshInterface.MeshInterfaceError`)
- Provide meaningful error messages
- `**/__main__.py`: Use `our_exit()` from `meshtastic.util` for CLI exits with error codes.
- Treat local `_cli_exit()` helpers as internal/local wrappers only (for module-specific formatting or context).
- Library code raises; the CLI translates failures into user-facing messages and exit codes.

## Testing

`docs/contributing.md` ("Local setup and validation") owns the commands;
`pytest.ini` declares the markers (`unit`, `unitslow`, `int`, `smoke1`,
`smoke2`, `smokevirt`, `smokewifi`, `simradio`, `examples`). Tests use fixtures
from the `conftest.py` in each tree, `hypothesis` for property-based tests, and
mocks for serial ports and network connections. Test files are named
`test_<module_name>.py`.

## Development Workflow

`docs/contributing.md` owns the workflow. CI-parity install:
`uv sync --locked --all-extras --group powermon`, then `make ci` (pytest with
coverage, pylint, ruff on tests, strict mypy) or the individual commands it
lists. Trunk is the linter orchestrator and pins standalone tools such as Ruff;
uv pins Pylint and Mypy.

## Pub/Sub Events

The library uses pypubsub for event handling. Key topics:

- `meshtastic.connection.established` - Connection successful
- `meshtastic.connection.lost` - Connection lost
- `meshtastic.receive.text(packet)` - Text message received
- `meshtastic.receive.position(packet)` - Position update received
- `meshtastic.receive.data.portnum(packet)` - Data packet by port number
- `meshtastic.node.updated(node)` - Node database changed
- `meshtastic.log.line(line)` - Raw log line from device

## Protocol Buffers

- Protobuf definitions are in `protobufs/meshtastic/`
- Generated Python files are in `meshtastic/protobuf/`
- Never edit `*_pb2.py` or `*_pb2.pyi` files directly
- Regenerate with: `make protobufs` or `./bin/regen-protobufs.sh`

## Common Patterns

### Creating an Interface

```python
import meshtastic.serial_interface

# Auto-detect device
iface = meshtastic.serial_interface.SerialInterface()

# Specific device
iface = meshtastic.serial_interface.SerialInterface(devPath="/dev/ttyUSB0")

# Always close when done
iface.close()

# Or use context manager
with meshtastic.serial_interface.SerialInterface() as iface:
    iface.sendText("Hello mesh")
```

### Sending Messages

```python
# Text message (broadcast)
iface.sendText("Hello")

# Text message to specific node
iface.sendText("Hello", destinationId="!abcd1234")

# Binary data
iface.sendData(data, portNum=portnums_pb2.PRIVATE_APP)
```

### Subscribing to Events

```python
from pubsub import pub

def on_receive(packet, interface):
    print(f"Received: {packet}")

pub.subscribe(on_receive, "meshtastic.receive")
```

## CLI Development

The CLI is in `meshtastic/__main__.py`, with the implementation in the internal
`meshtastic.cli` package. When adding new CLI commands:

- Use argparse for argument parsing
- Support `--dest` for specifying target node
- Provide `--help` documentation
- Handle errors gracefully with meaningful messages

## Dependencies

### Required

- `pyserial` - Serial port communication
- `protobuf` - Protocol Buffers
- `pypubsub` - Pub/sub messaging
- `bleak` - BLE communication
- `tabulate` - Table formatting
- `pyyaml` - YAML config support
- `requests` - HTTP requests
- `packaging` - Version parsing and comparison helpers
- `websockets` - WebSocket transport for the interface proxy
- `ifaddr`, `dbus-fast` (Linux), `typing-extensions` (Python < 3.13)
- CLI niceties are core dependencies: `segno`, `print-color`, `argcomplete`, `wcwidth`

### Optional

- The `cli` extra is a historical no-op; its packages are core dependencies.
- `analysis` extra: `dash`, `dash-bootstrap-components`, `numpy`, `plotly`, `pandas`, `pyarrow`, `parse`, `platformdirs`
- `pandas-stubs` lives in the `dev` dependency group, not the `analysis` extra; applications that type-check against the analysis module install `pandas-stubs` themselves
- tunnel support is built in (in-tree `LinuxTunDevice`, stdlib only)
- `powermon` dependency group (`--group powermon`): `riden`, `ppk2-api`, `parse`, `pyarrow`, `platformdirs`

## Important Notes

- Always test with actual Meshtastic hardware when possible
- Be mindful of radio regulations in your region
- The node database (`interface.nodes`) stays mutable for historical callers; `queryNodes()` returns detached observations
- Packet IDs are random 32-bit integers
- Default timeout is 300 seconds for operations
