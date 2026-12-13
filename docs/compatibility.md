# Compatibility Policy and Inventory

`mtjk` is intended to remain familiar to developers who already use Meshtastic
Python. This document defines the compatibility surface that is deliberately
maintained while the implementation evolves.

The goal is **replacement compatibility**, not byte-for-byte or behavior-for-
behavior identity with every upstream release. Public names, common calling
patterns, import paths, callbacks, and documented aliases are preserved where
practical. Internal implementation details remain free to change unless they
are explicitly promoted here or in the machine-readable
`meshtastic/_runtime_compatibility.json` manifest consumed by API-baseline
tooling.

If a compatibility alias is not listed here, or a runtime import guarantee is
not present in that manifest, it should not be treated as a new stability
commitment by default.

## Scope and Policy

- Runtime baseline is Python 3.11+.
- Existing public API names and established calling patterns take priority over
  naming cleanup.
- New public API names generally follow the project's historical `camelCase`
  convention unless an existing protocol/library convention makes another name
  more appropriate.
- Historical compatibility shims remain callable where documented below.
- Internal helpers prefer underscore-prefixed `snake_case`. Module-level
  functions in internal packages may use `snake_case` without a leading
  underscore; see `AGENTS.md`.
- Naming-only compatibility aliases are silent unless explicitly marked deprecated.
- Naming-only deprecations must be warn-once.
- Semantic deprecations may warn on every invalid usage.
- Compatibility changes should be backed by API-shape or behavioral regression
  tests, not only by documentation.
- Incidental implementation imports are not public API merely because an imported
  module happens to be reachable as an attribute of `meshtastic`.

## Intentional Behavioral Differences

Some older Meshtastic Python behavior is intentionally not reproduced when doing
so would make the library unsafe or difficult to embed.

### Library failures raise instead of exiting

Older library paths sometimes called `sys.exit()` through `our_exit()` when a
configuration, transport, or validation operation failed. In `mtjk`, reusable
library code generally raises `MeshInterface.MeshInterfaceError`,
`BLEInterface.BLEError`, or a more specific exception instead. CLI code remains
responsible for translating failures into user-facing output and process exit
codes.

This is a deliberate semantic difference. Applications that previously relied
on a library call terminating the whole process should catch exceptions instead.
The historical `meshtastic.util.our_exit()` helper itself remains available for
CLI-style callers that explicitly want exit behavior.

### Fixed-position fields preserve explicit zero and allow omission

`Node.setFixedPosition(lat, lon, alt)` accepts `None` for any of its three
arguments to omit that field from the outgoing `Position` protobuf. Explicit
zero coordinates and zero altitude are sent, not treated as missing values.
Latitude and longitude floats are converted from degrees to integer units of
1e-7 degrees; integer coordinates are already in those units. Altitude is in
meters. The three arguments remain required; omission refers to the encoded
field, not the Python argument. Firmware determines how omitted position fields
are applied; this API does not promise to retain an existing device value.

### Structured BLE exceptions preserve the historical catch surface

`BLEInterface.BLEError` remains the compatibility base for BLE failures. Typed
subclasses add structured context without requiring downstream code to adopt
new exception classes. The historical string classification API is also
preserved:

- `BLEInterface.BLEError.DEVICE_NOT_FOUND`
- `BLEInterface.BLEError.MULTIPLE_DEVICES`
- `BLEInterface.BLEError.READ_ERROR`
- `BLEInterface.BLEError.WRITE_ERROR`
- `BLEInterface.BLEError.UNKNOWN`
- `error.kind`

The base exception continues to accept the historical second positional
`kind` argument.

### Safer defaults may differ

A small number of defaults were intentionally made safer for embedding. For
example, the analysis web application binds to loopback by default rather than
all network interfaces. Such differences should be documented when they are
observable to callers.

### `meshtastic.test.DotMap` is always the in-tree implementation

The third-party `dotmap` package was removed as a dependency
(2026-09). `meshtastic.test.DotMap` now always refers to the in-tree
attribute-access mapping that previously served as its fallback, even in
environments where `dotmap` happens to be installed. The in-tree subset covers
everything `meshtastic.test` uses (attribute access, nested auto-vivification,
dict wrapping); features unique to the third-party class (such as `toDict()` or
its copy/plug-in behaviors) are intentionally not reproduced.

### `adminIndex` resolution prefers a channel literally named `admin`

`Node.writeChannel`, `Node.requestConfig`, and `Node.ensureSessionKey` accept
an optional `adminIndex` defaulting to `None`. Upstream's `writeChannel`
defaulted `adminIndex` to `0`, and upstream's `requestConfig`/`ensureSessionKey`
took no admin-index argument at all; `mtjk` adds the optional parameter so
callers can pick a channel explicitly. `None` resolves through the node's
authoritative channel lookup: the first enabled channel literally named
`admin` (case-insensitive) when one exists, otherwise channel `0`. An explicit
`adminIndex=0` always selects channel `0`. When a channel is deleted on the
local node, the pre/post-delete admin indexes are re-derived through the same
rule; deleting a channel on a remote node uses the local node's admin index.

This differs from upstream only in the case where a channel literally named
`admin` exists at a nonzero index: upstream's `writeChannel` addressed
channel `0` there, while `mtjk` routes admin traffic to the named channel.
Nodes without a channel named `admin`, and callers passing an explicit index,
behave identically to upstream.

### `MeshInterface.showInfo` resolves stdout at call time

`showInfo(file=None)` defaults to `None` and resolves the effective stdout
stream when the method runs, rather than capturing `sys.stdout` as a default
value at definition time as upstream does. The returned string is unchanged.
Two observable differences follow: signature introspection (for example
`inspect.signature`) shows `file=None` instead of a bound stream, and a
`sys.stdout` redirection installed after import (such as
`contextlib.redirect_stdout`) is honored — upstream's definition-time capture
wrote to the original stream instead.

### Local CLI configuration applies verify before reporting success

Local `--set` and `--configure` runs against the directly connected node no
longer report an unqualified success after the write is sent. The CLI now
re-reads the affected `LocalConfig`/`LocalModuleConfig` sections from the device
and compares them to the requested values. A value mismatch, a section that
never reloads, or a verification readback failure exits 1 with an error naming
the affected fields/sections (`ERROR: --set was sent, but fresh device state
reports different values for: <fields>. The device did not apply the requested
value(s).`, `ERROR: --set was sent, but the device did not return the
<sections> configuration section(s) within 12 seconds; the requested value(s)
could not be verified.`, `ERROR: local --set verification could not read fresh
device state: <detail>.`, or the `ERROR: configuration was sent, but ...`
messages such as `... the device did not reconnect, so the requested settings
could not be verified.`). Previously these CLI paths exited 0 once the write
was sent. A verified apply prints a confirming line.

Explicitly unchanged: noProto `--set` runs skip verification (exit 0) and
never claim it (`--debug` only changes logging and runs the normal verified
path), `--dry-run` previews neither write nor verify, remote (`--dest`)
targets keep their historical informational output, public library setter
timing and signatures are unchanged, `requestConfig` compatibility paths are
unchanged, and remote-node behavior is unchanged.

### String-typed preferences store raw strings and reject non-string values

A raw string written to a string-typed preference through `setPref`, `--set`,
or `--configure` is stored byte for byte. The generic literal converter
(`meshtastic.util.fromStr`) does not run on string fields, so numeric-looking
strings keep their leading zeros, boolean-looking words keep their spelling,
and hex (`0x…`) and base64 (`base64:…`) forms are stored as written instead of
being decoded to bytes. This applies to scalar string fields, to elements of
repeated string fields (in list and comma-separated form), and to the value
that dry-run previews show and post-apply verification compares.

A non-string value aimed at a string-typed field is rejected instead of being
stringified into the field. YAML documents must quote scalars for string
fields (for example `ntp_server: "0.pool.ntp.org"`): an unquoted scalar the
YAML loader converts to an int, float, bool, or null cannot be recovered as
text, so it is rejected. The diagnostic names the field, expects a string,
and shows the quoted YAML form for non-secret fields; secret-bearing fields
never echo the value.

### Integer-typed preferences decode plain decimals and hex only

Integer-typed preference fields (protobuf `int32`/`int64`/`uint32`/`uint64`/
`sint32`/`sint64`/`fixed32`/`fixed64`/`sfixed32`/`sfixed64`) no longer run
the generic literal converter (`meshtastic.util.fromStr`) on their raw
values. A string of plain ASCII digits with an optional sign parses as
decimal, leading zeros included (`"0123"` is `123`), and a `0x`-prefixed
hexadecimal string parses as an integer (`"0x7c5a37e0"`, prefix and digits
in either case). Hex is accepted for integer fields only — this is a decided
product choice: on bytes fields it still decodes to bytes, and on string
fields it stays a literal string.

Everything else `fromStr` would have converted is refused on integer fields:
boolean words (`true`, `t`, `yes`, `no`), float forms (`1e3`, `3.0`),
`base64:…`, empty strings, and Python's extra `int()` forms (underscores,
surrounding whitespace, non-ASCII digits). Typed `int` values pass; typed
`bool`, `float`, and `bytes` values are refused, so a bool can no longer
become `1`.

A converted integer must fit the storage range implied by the protobuf field
type and the firmware storage width declared by nanopb `int_size` (for
example `lora.tx_power` is stored in 8 bits and refuses `128` and `-129`;
`power.ocv` elements are 16 bits and refuse `65536`). The firmware would
truncate or reject such values, so the client refuses the whole edit before
sending.

This decoding is one shared conversion used by scalar writes, by every
repeated-field form (list, comma-separated, single-value append), and by
post-apply verification, so a value written from a hexadecimal string
verifies equal and a refused value verifies as a mismatch. Repeated edits
convert and validate every element before one atomic swap: a refused element
anywhere, including the last, rejects the edit with a diagnostic naming the
field and the offending element (redacted for secret fields) and leaves the
target message byte-identical. Scalar zero (`0` or `"0"`) on a repeated
field remains the explicit clear; a list containing zero stays an ordinary
assignment. Bool, bytes, float, and enum fields keep their historical
`fromStr` decoding and enum-name resolution.

Repeated protobuf message values retain protobuf JSON (`ParseDict`) input
semantics, including integral numeric forms that protobuf accepts. Readback
uses the same decoding for those messages. Repeated scalar verification
compares the resulting list after append, deduplication, clear, or replacement,
rather than treating an input token as the complete requested list.

## CLI Compatibility

CLI branding is intentionally separate from the Python import namespace:

- `mtjk` is the preferred command for this distribution.
- `meshtastic` remains an installed compatibility command and runs the same
  implementation.
- `meshtastic` is a silent naming-only compatibility command; documentation may
  recommend `mtjk`, but invoking the compatibility name does not emit a warning.
- `--import-config` is a silent compatibility spelling of the `--configure`
  option: both names register on the same `append` argument action and feed the
  same configuration loader, with the identical once-per-invocation limit.
- `import meshtastic` remains the stable Python namespace; no `mtjk`
  import package exists.
- Runtime distribution/display/CLI branding is centralized in
  `meshtastic._branding.PRODUCT_NAME`. Install-time metadata such as
  console-script names in `pyproject.toml` must remain synchronized and is
  covered by tests.
- Side-by-side installation with the upstream distribution in one environment is
  not a supported isolation mechanism: both distributions use the `meshtastic`
  import namespace and historical CLI name. Use separate environments when both
  are needed.

When `PRODUCT_NAME` is switched back to `meshtastic` for upstream use, the
runtime compatibility-command list collapses automatically.

## Status Legend

- `PRIMARY`: canonical symbol for new code.
- `COMPAT_STABLE_SHIM`: maintained compatibility alias; callable and silent.
- `COMPAT_DEPRECATE`: maintained compatibility alias that emits
  `DeprecationWarning` (warn-once unless explicitly noted).
- `SEMANTIC_DEPRECATE`: behavioral migration warning (not naming-only).
- `INTERNAL_COMPAT`: compatibility entrypoint intentionally retained for
  integrations, but not considered public API growth.

## Runtime Import Compatibility

This section documents the stability guarantees for runtime decomposition modules
(`mesh_interface_runtime`, `node_runtime`). These modules contain internal
implementation details that are NOT part of the public stable API.

### Stability Categories

1. **Public Stable API** - Guaranteed stable, use for production code:
   - `meshtastic.Node` → from `meshtastic.node`
   - `meshtastic.MeshInterface` → from `meshtastic.mesh_interface`
   - `MeshInterface.requestTraceRoute()` → structured traceroute results
   - `meshtastic.traceroute.TraceRouteHop`, `TraceRouteResult`
   - `meshtastic.BROADCAST_ADDR`, `meshtastic.LOCAL_ADDR`

2. **Runtime Modules** - Internal implementation, NOT guaranteed stable:
   - `meshtastic.mesh_interface_runtime.*` - Internal runtime decomposition
   - `meshtastic.node_runtime.*` - Internal runtime decomposition
   - These modules may change without deprecation warnings

3. **Compatibility Exports** - Specific exports retained for mocking/testing:
   - `meshtastic.node_runtime.settings_runtime.toNodeNum` - For test mocking compatibility
   - Documented individually below

4. **Private Internals** - Underscore-prefixed, NOT guaranteed stable:
   - Any symbol starting with `_` (e.g., `_NodeSettingsRuntime`)
   - May change at any time without notice
   - Do not import directly in production code

### Documented Runtime Compatibility Exports

The machine-readable manifest `meshtastic/_runtime_compatibility.json` is the
source of truth consumed by API-baseline tooling for runtime import guarantees.
It currently guarantees only:

| Module Path                                | Export      | Purpose                    | Status               |
| ------------------------------------------ | ----------- | -------------------------- | -------------------- |
| `meshtastic.node_runtime.settings_runtime` | `toNodeNum` | Test mocking compatibility | `COMPAT_STABLE_SHIM` |

Adding a runtime compatibility guarantee requires updating the manifest and this
policy together. Internal test imports do not become compatibility commitments
merely because they exist in the repository.

### Policy for External Test Authors

If you need to mock or patch Meshtastic internals in your tests:

1. **Prefer public API** - Mock at the public API level when possible
2. **Use documented compatibility exports** - Only these are guaranteed stable
3. **Accept breakage risk** - Importing underscore-prefixed internals may break in any release
4. **Open an issue** - If you need a specific internal for mocking, request it be added as `INTERNAL_COMPAT`

### Import Stability Matrix

```markdown
meshtastic.Node STABLE (public API)
meshtastic.mesh_interface.MeshInterface STABLE (public API)
meshtastic.traceroute.TraceRouteResult STABLE (public API)
meshtastic.node_runtime.settings_runtime.toNodeNum COMPAT (testing)
meshtastic.node_runtime.settings_runtime.\_NodeSettingsRuntime INTERNAL (may change)
meshtastic.mesh_interface_runtime.\_RequestWaitRuntime INTERNAL (may change)
```

---

## Authoritative Baselines

- BLE historical baseline tag: `2.7.7`
- BLE baseline commit: `b26d80f1866ffa765467e5cb7688c59dee7f2bb2`
- Baseline file: `meshtastic/ble_interface.py`

## BLE Historical Baseline (2.7.7)

The following historical BLE symbols are required compatibility surface and must
remain callable and silent.

| Symbol                                  | Status               | Warning policy | Notes                                  |
| --------------------------------------- | -------------------- | -------------- | -------------------------------------- |
| `BLEClient.async_await`                 | `COMPAT_STABLE_SHIM` | Silent         | Delegates to `_async_await`.           |
| `BLEClient.async_run`                   | `COMPAT_STABLE_SHIM` | Silent         | Delegates to `_async_run`.             |
| `BLEInterface.from_num_handler`         | `COMPAT_STABLE_SHIM` | Silent         | Delegates to `_from_num_handler`.      |
| `BLEInterface.log_radio_handler`        | `COMPAT_STABLE_SHIM` | Silent         | Keep historical `async def` signature. |
| `BLEInterface.legacy_log_radio_handler` | `COMPAT_STABLE_SHIM` | Silent         | Keep historical `async def` signature. |

Notification callbacks (FROMNUM, LOGRADIO, and legacy LOGRADIO) are always
invoked positionally as `handler(sender, payload)`. The 2.7.7 baseline spelled
the first parameter `_`; `mtjk` spells it `sender` in the wrapper signatures.
The rename is signature-only: because the library passes arguments
positionally, a callback or override works regardless of what its first
parameter is named. Callers should keep invoking these handlers positionally.

Additional approved BLE compatibility and promotions:

| Symbol                                                            | Status               | Warning policy | Notes                                                                              |
| ----------------------------------------------------------------- | -------------------- | -------------- | ---------------------------------------------------------------------------------- |
| `BLEClient.find_device`                                           | `COMPAT_STABLE_SHIM` | Silent         | Historical snake_case.                                                             |
| `BLEClient.findDevice`                                            | `PRIMARY`            | Silent         | Approved promoted camelCase name.                                                  |
| `BLEClient.read_gatt_char`                                        | `PRIMARY`            | Silent         | Historical snake_case BLE API; no promoted camelCase alias.                        |
| `BLEClient.start_notify`                                          | `PRIMARY`            | Silent         | Historical snake_case BLE API; no promoted camelCase alias.                        |
| `BLEClient.is_connected`                                          | `COMPAT_STABLE_SHIM` | Silent         | Shim for `isConnected`.                                                            |
| `BLEClient.isConnected`                                           | `PRIMARY`            | Silent         | Approved promoted camelCase name.                                                  |
| `BLEClient.stop_notify`                                           | `COMPAT_STABLE_SHIM` | Silent         | Shim for `stopNotify`.                                                             |
| `BLEClient.stopNotify`                                            | `PRIMARY`            | Silent         | Approved promoted camelCase name.                                                  |
| `BLEErrorHandler.safe_execute`                                    | `COMPAT_STABLE_SHIM` | Silent         | Wrapper alias for `_safe_execute`.                                                 |
| `BLEErrorHandler.safe_cleanup`                                    | `COMPAT_STABLE_SHIM` | Silent         | Wrapper alias for `_safe_cleanup`.                                                 |
| `BLECompatibilityEventService.publish_connection_status_legacy`   | `COMPAT_STABLE_SHIM` | Silent         | Wrapper alias for `publish_connection_status`.                                     |
| `BLECompatibilityEventPublisher.publish_connection_status_legacy` | `COMPAT_STABLE_SHIM` | Silent         | Bound wrapper alias for `publish_connection_status`.                               |
| `BLEInterface.find_device`                                        | `COMPAT_STABLE_SHIM` | Silent         | Historical snake_case wrapper.                                                     |
| `BLEInterface.findDevice`                                         | `PRIMARY`            | Silent         | Approved promoted camelCase name.                                                  |
| `BLEInterface._from_num_handler`                                  | `COMPAT_STABLE_SHIM` | Silent         | Preserved compatibility entrypoint (shim).                                         |
| `BLEInterface._log_radio_handler`                                 | `COMPAT_STABLE_SHIM` | Silent         | Preserved compatibility entrypoint (shim).                                         |
| `BLEInterface._legacy_log_radio_handler`                          | `COMPAT_STABLE_SHIM` | Silent         | Preserved compatibility entrypoint (shim).                                         |
| `BLENotificationDispatcher._log_radio_handler`                    | `COMPAT_STABLE_SHIM` | Silent         | Preserved compatibility entrypoint (shim).                                         |
| `BLENotificationDispatcher._legacy_log_radio_handler`             | `COMPAT_STABLE_SHIM` | Silent         | Preserved compatibility entrypoint (shim).                                         |
| `BLEClient._discover`                                             | `COMPAT_STABLE_SHIM` | Silent         | Historical internal discovery entrypoint.                                          |
| `BLEReceiveRecoveryService`                                       | `COMPAT_STABLE_SHIM` | Silent         | Legacy receive-service class alias re-exported from `receive_service`.             |
| `BLEStateManager.current_state`                                   | `INTERNAL_COMPAT`    | Silent         | Compatibility alias for `_current_state`.                                          |
| `BLEStateManager.is_connected`                                    | `INTERNAL_COMPAT`    | Silent         | Compatibility alias for `_is_connected`.                                           |
| `BLEStateManager.is_closing`                                      | `INTERNAL_COMPAT`    | Silent         | Compatibility alias for `_is_closing`.                                             |
| `BLEStateManager.can_connect`                                     | `INTERNAL_COMPAT`    | Silent         | Compatibility alias for `_can_connect`.                                            |
| `BLEStateManager.is_connecting`                                   | `INTERNAL_COMPAT`    | Silent         | Public property alias for `_is_connecting`.                                        |
| `BLEStateManager.is_active`                                       | `INTERNAL_COMPAT`    | Silent         | Compatibility alias for `_is_active`.                                              |
| `BLEStateManager.transition_to()`                                 | `INTERNAL_COMPAT`    | Silent         | Compatibility wrapper for `_transition_to()`.                                      |
| `BLEStateManager.reset_to_disconnected()`                         | `INTERNAL_COMPAT`    | Silent         | Compatibility wrapper for `_reset_to_disconnected()`.                              |
| `BLEStateManager._lock`                                           | `INTERNAL_COMPAT`    | Silent         | Legacy alias for `lock` property.                                                  |
| `BLEManagementCommandHandler._start_management_phase()`           | `INTERNAL_COMPAT`    | Silent         | Internal compatibility alias for `start_management_phase()`.                       |
| `BLEManagementCommandHandler._resolve_management_target()`        | `INTERNAL_COMPAT`    | Silent         | Internal compatibility alias for `resolve_management_target()`.                    |
| `BLEManagementCommandHandler._acquire_client_for_target()`        | `INTERNAL_COMPAT`    | Silent         | Internal compatibility alias for `acquire_client_for_target()`.                    |
| `BLEManagementCommandHandler._execute_with_client()`              | `INTERNAL_COMPAT`    | Silent         | Internal compatibility alias for `execute_with_client()`.                          |
| `BLEInterface._fromnum_notify_enabled`                            | `INTERNAL_COMPAT`    | Silent         | Internal compatibility bridge to dispatcher-backed FROMNUM notify state.           |
| `BLEInterface._malformed_notification_count`                      | `INTERNAL_COMPAT`    | Silent         | Internal compatibility bridge to dispatcher-backed malformed-notification counter. |
| `BLEInterface._malformed_notification_lock`                       | `INTERNAL_COMPAT`    | Silent         | Internal compatibility bridge to dispatcher-backed malformed-notification lock.    |
| `meshtastic.ble_interface.BleakClient`                            | `COMPAT_STABLE_SHIM` | Silent         | Legacy module-level import compatibility.                                          |
| `meshtastic.ble_interface.BleakScanner`                           | `COMPAT_STABLE_SHIM` | Silent         | Legacy module-level import compatibility.                                          |
| `meshtastic.ble_interface.BLEDevice`                              | `COMPAT_STABLE_SHIM` | Silent         | Legacy module-level import compatibility.                                          |
| `meshtastic.ble_interface.BleakError`                             | `COMPAT_STABLE_SHIM` | Silent         | Legacy module-level import compatibility.                                          |
| `meshtastic.ble_interface.BleakDBusError`                         | `COMPAT_STABLE_SHIM` | Silent         | Legacy module-level import compatibility.                                          |

Approved BLE deprecation:

| Symbol                                                      | Status             | Warning policy                | Notes                            |
| ----------------------------------------------------------- | ------------------ | ----------------------------- | -------------------------------- |
| `BLECoroutineRunner._run_coroutine_threadsafe(timeout=...)` | `COMPAT_DEPRECATE` | Warn-once per runner instance | Alias for `startup_timeout=...`. |

## Additional Public API Promotions

The following additive APIs are intentionally public and follow the repository's
normal backwards-compatibility policy.

| Symbol                                                              | Status    | Notes                                                                             |
| ------------------------------------------------------------------- | --------- | --------------------------------------------------------------------------------- |
| `meshtastic.slog.SlogHealthSnapshot`                                | `PRIMARY` | Immutable structured/power logging health snapshot.                               |
| `PowerLogger.getHealth()`                                           | `PRIMARY` | Current power-logging degradation plus cumulative failure history.                |
| `StructuredLogger.getHealth()`                                      | `PRIMARY` | Current structured/raw/correlated-power degradation plus failure history.         |
| `LogSet.getHealth()`                                                | `PRIMARY` | Aggregate health that remains available after owned loggers close.                |
| `meshtastic.schema_metadata.FieldMetadata`                          | `PRIMARY` | Immutable declared presentation metadata for one schema field.                    |
| `meshtastic.schema_metadata.getFieldMetadata(path)`                 | `PRIMARY` | Config-path lookup of declared field metadata (bounds, unit, label, deprecation). |
| `meshtastic.schema_metadata.FieldLimits`                            | `PRIMARY` | Immutable firmware-side size/count limits for one schema field.                   |
| `meshtastic.schema_metadata.getFieldLimits(path)`                   | `PRIMARY` | Config-path lookup of declared nanopb limits (max_size, max_count, int_size).     |
| `meshtastic.schema_metadata.getEnumValueMetadata(path, value_name)` | `PRIMARY` | Enum-value metadata lookup with case-insensitive name resolution.                 |

## Deprecated Compatibility Aliases

These are intentionally maintained deprecated aliases.

| Symbol                                | Canonical replacement               | Status             | Warning policy                             |
| ------------------------------------- | ----------------------------------- | ------------------ | ------------------------------------------ |
| `mt_config.tunnelInstance`            | `mt_config.tunnel_instance`         | `COMPAT_DEPRECATE` | Warn-once per process (read/write/delete). |
| `util.dotdict`                        | `util.DotDict`                      | `COMPAT_DEPRECATE` | Warn-once per process.                     |
| `slog.root_dir()`                     | `slog.rootDir()`                    | `COMPAT_DEPRECATE` | Warn-once per process.                     |
| `PowerLogger.store_current_reading()` | `PowerLogger.storeCurrentReading()` | `COMPAT_DEPRECATE` | Warn-once per instance.                    |
| `PowerMeter.getAverageCurrentmA()`    | `PowerMeter.getAverageCurrentMA()`  | `COMPAT_DEPRECATE` | Warn-once per process key.                 |
| `PowerMeter.getMinCurrentmA()`        | `PowerMeter.getMinCurrentMA()`      | `COMPAT_DEPRECATE` | Warn-once per process key.                 |
| `PowerMeter.getMaxCurrentmA()`        | `PowerMeter.getMaxCurrentMA()`      | `COMPAT_DEPRECATE` | Warn-once per process key.                 |

Semantic deprecation:

| Behavior                                                                                | Status               | Warning policy               | Notes                                          |
| --------------------------------------------------------------------------------------- | -------------------- | ---------------------------- | ---------------------------------------------- |
| `MeshInterface.sendTelemetry(telemetryType=<unsupported>)` fallback to `device_metrics` | `SEMANTIC_DEPRECATE` | Warn every unsupported input | Behavioral migration warning, not naming-only. |

## Stable Compatibility Aliases (Silent)

Note: underscore-prefixed canonical symbols listed here are implementation
details. For `COMPAT_STABLE_SHIM` rows, treat the compatibility symbol column as
the intended external entrypoint. `INTERNAL_COMPAT` rows are retained for
compatibility/patching and are not recommended public surface.

### Core Package and CLI

| Module                | Compatibility symbol                                       | Canonical symbol                                                                      |
| --------------------- | ---------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| `meshtastic.__init__` | `meshtastic.serial` (lazy module alias)                    | third-party `serial` (pyserial) module                                                |
| `meshtastic.__init__` | `fixme`                                                    | `meshtastic.util.fixme`                                                               |
| `meshtastic.__init__` | `publishingThread`                                         | `meshtastic._publishing.publishing_thread`                                            |
| `meshtastic.__init__` | `REDACTED_TEXT`, `REDACTED_BYTES`                          | `meshtastic._protocol_runtime` equivalents                                            |
| `meshtastic.__init__` | `DECODE_ERROR_KEY`                                         | `meshtastic._core_constants.DECODE_ERROR_KEY`                                         |
| `meshtastic.__init__` | `ResponseCallback`, `ResponseHandler`                      | `meshtastic._response_types` equivalents                                              |
| `meshtastic.__init__` | `ProtobufFactory`, `OnReceive`, `KnownProtocol`            | `meshtastic._protocol_runtime` equivalents                                            |
| `meshtastic.__init__` | `protocols`                                                | `meshtastic._protocol_runtime.protocols`                                              |
| `meshtastic.__main__` | `support_info()`                                           | `supportInfo()`                                                                       |
| `meshtastic.__main__` | `export_config`                                            | `exportConfig`                                                                        |
| `meshtastic.__main__` | `create_power_meter`                                       | `_create_power_meter`                                                                 |
| `meshtastic.__main__` | `traverseConfig()`                                         | `meshtastic.cli.preference_runtime.traverse_config()`                                 |
| `meshtastic.__main__` | `getPref()`                                                | `meshtastic.cli.preference_runtime.get_pref()`                                        |
| `meshtastic.__main__` | `splitCompoundName()`                                      | `meshtastic.cli.preference_runtime.split_compound_name()`                             |
| `meshtastic.__main__` | `setPref()`                                                | `meshtastic.cli.preference_runtime.set_pref()`                                        |
| `meshtastic.__main__` | `printConfig()`                                            | `meshtastic.cli.config_io.print_config()`                                             |
| `meshtastic.__main__` | `printAvailableConfigFields()`                             | `meshtastic.cli.config_io.print_available_config_fields()`                            |
| `meshtastic.__main__` | `_PREFERENCE_FIELD_ALIASES` legacy keys                    | canonical protobuf preference names                                                   |
| `meshtastic.__main__` | `build_lockdown_auth()`                                    | `meshtastic.lockdown.build_lockdown_auth()`                                           |
| `meshtastic.__main__` | `read_lockdown_passphrase_file()`                          | `meshtastic.lockdown.read_lockdown_passphrase_file()`                                 |
| `meshtastic.__main__` | `send_lockdown_auth()`                                     | `meshtastic.lockdown.send_lockdown_auth()`                                            |
| `meshtastic.__main__` | `validate_lockdown_passphrase()`                           | `meshtastic.lockdown.validate_lockdown_passphrase()`                                  |
| `meshtastic.__main__` | `BROADCAST_ADDR`, `LOCAL_ADDR`                             | `meshtastic._core_constants`                                                          |
| `meshtastic.__main__` | legacy `cli.parser` imports (`add*Args`, `parse_cli_args`) | `meshtastic.cli.parser` equivalents                                                   |
| `meshtastic.version`  | `get_active_version()`                                     | `getActiveVersion()`                                                                  |
| `meshtastic.version`  | `PACKAGE_NAME`, `PROJECT_DISPLAY_NAME`                     | `meshtastic._branding.DISTRIBUTION_NAME`, `meshtastic._branding.PROJECT_DISPLAY_NAME` |
| `meshtastic.test`     | `subscribe()`                                              | `subscribeToNodeUpdates()`                                                            |
| `meshtastic.test`     | `_FallbackDotMap`                                          | `DotMap` (in-tree)                                                                    |

`traverseConfig`, `getPref`, `setPref`, `splitCompoundName`, `printConfig`, and
`printAvailableConfigFields` are historical public module-level names of
`meshtastic.__main__` and remain importable; their implementations live in the
`meshtastic.cli` runtime packages.

The legacy `meshtastic.__main__` parser imports are `addChannelConfigArgs`,
`addConfigArgs`, `addConnectionArgs`, `addImportExportArgs`,
`addLocalActionArgs`, `addPositionConfigArgs`, `addRemoteActionArgs`,
`addRemoteAdminArgs`, `addSelectionArgs` and `parse_cli_args`. `BROADCAST_ADDR`
and `LOCAL_ADDR` are re-exported from `meshtastic._core_constants`.

### `meshtastic.__main__` internal wrapper layer

`meshtastic/__main__.py` also retains a layer of underscore-prefixed
one-line delegates whose docstrings say "Compatibility wrapper" (for example
`_preflight_configure_sections`, `_handle_ota_update`, `_parse_host_port`,
`_handle_configure_command`, and the configure-verification helpers). These
are internal CLI orchestration seams: they exist so the CLI facade wiring and
this repository's tests keep working against one implementation while the
names are not promoted by this inventory and follow the Non-Public rules
below: they may change or be removed once their callers are migrated, without
deprecation warnings. A few carry older docstrings claiming the name is
"retained for external callers" (for example
`_validate_non_empty_mapping_sections`); this inventory does not convert those
claims into public stability commitments — treat them as historical notes
until the callers are migrated.

### Runtime Module Compatibility Exports

The following runtime module exports are explicitly retained for test ecosystem
compatibility. These are the ONLY runtime module imports with stability guarantees:

| Module                                     | Compatibility symbol | Canonical symbol | Notes                                           |
| ------------------------------------------ | -------------------- | ---------------- | ----------------------------------------------- |
| `meshtastic.node_runtime.settings_runtime` | `toNodeNum`          | `util.toNodeNum` | Test mocking compatibility. COMPAT_STABLE_SHIM. |

All other runtime module internals (especially underscore-prefixed) are NOT
considered stable API and may change without deprecation warnings.

`_PREFERENCE_FIELD_ALIASES` currently normalizes:

- `display.use_12_hour -> display.use_12h_clock`
- `display.use12_hour -> display.use_12h_clock`
- `display.use12h_clock -> display.use_12h_clock`
- `display.use12_h_clock -> display.use_12h_clock`

### Utility and Config

| Module                 | Compatibility symbol      | Canonical symbol       |
| ---------------------- | ------------------------- | ---------------------- |
| `meshtastic.host_port` | `parse_host_and_port()`   | `parseHostAndPort()`   |
| `meshtastic.util`      | `blacklistVids`           | `BLACKLIST_VIDS`       |
| `meshtastic.util`      | `whitelistVids`           | `WHITELIST_VIDS`       |
| `meshtastic.util`      | `our_exit()`              | `ourExit()`            |
| `meshtastic.util`      | `remove_keys_from_dict()` | `removeKeysFromDict()` |
| `meshtastic.util`      | `detect_windows_port()`   | `detectWindowsPort()`  |
| `meshtastic.util`      | `message_to_json()`       | `messageToJson()`      |
| `meshtastic.util`      | `to_node_num()`           | `toNodeNum()`          |
| `meshtastic.util`      | `flags_to_list()`         | `flagsToList()`        |
| `meshtastic.util`      | `flags_from_list()`       | `flagsFromList()`      |

`DeferredExecution.stop()` closes admission, and repeated calls can restart a
failed worker to drain accepted work. After stop, `join()` returns true only
when the same worker finished draining. A replaced worker or an incomplete
terminal drain returns false.

### Node and Tunnel

| Module                                   | Compatibility symbol                                   | Canonical symbol                             |
| ---------------------------------------- | ------------------------------------------------------ | -------------------------------------------- |
| `meshtastic.mesh_interface`              | `_generatePacketId()`                                  | `_generate_packet_id()`                      |
| `meshtastic.mesh_interface`              | `_sendPacket()`                                        | `_send_packet()`                             |
| `meshtastic.node`                        | `position_flags_list()`                                | `positionFlagsList()`                        |
| `meshtastic.node`                        | `excluded_modules_list()`                              | `excludedModulesList()`                      |
| `meshtastic.node`                        | `module_available()`                                   | `moduleAvailable()`                          |
| `meshtastic.node`                        | `get_ringtone()`                                       | `getRingtone()`                              |
| `meshtastic.node`                        | `set_ringtone()`                                       | `setRingtone()`                              |
| `meshtastic.node`                        | `get_canned_message()`                                 | `getCannedMessage()`                         |
| `meshtastic.node`                        | `set_canned_message()`                                 | `setCannedMessage()`                         |
| `meshtastic.node`                        | `get_channels_with_hash()`                             | `getChannelsWithHash()`                      |
| `meshtastic.node`                        | `startOTA(ota_mode=..., ota_hash=..., hash=...)`       | `startOTA(mode=..., ota_file_hash=...)`      |
| `meshtastic.node`                        | 13 re-exported constants (see below)                   | `meshtastic.node_runtime.shared` equivalents |
| `meshtastic.node`                        | live-channel semantics of `getChannelByChannelIndex()` | historical mutate-then-write behavior        |
| `meshtastic.node_runtime.seturl_runtime` | historical module path                                 | `meshtastic.node_runtime.seturl`             |
| `meshtastic.tunnel`                      | `udpBlacklist`                                         | `UDP_BLACKLIST`                              |
| `meshtastic.tunnel`                      | `tcpBlacklist`                                         | `TCP_BLACKLIST`                              |
| `meshtastic.tunnel`                      | `protocolBlacklist`                                    | `PROTOCOL_BLACKLIST`                         |
| `meshtastic.tunnel`                      | `_shouldFilterPacket()`                                | `_should_filter_packet()`                    |
| `meshtastic.tunnel`                      | `_ipToNodeId()`                                        | `_ip_to_node_id()`                           |
| `meshtastic.tunnel`                      | `_nodeNumToIp()`                                       | `_node_num_to_ip()`                          |
| `meshtastic.tunnel`                      | `sendPacket()`                                         | `_send_packet()`                             |

The 13 constants re-exported from `meshtastic.node` are `EMPTY_LONG_NAME_MSG`,
`EMPTY_SHORT_NAME_MSG`, `MAX_CANNED_MESSAGE_LENGTH`,
`FACTORY_RESET_REQUEST_VALUE`, `MAX_CHANNELS`, `MAX_DELETE_FILE_PATH_BYTES`,
`MAX_LONG_NAME_LEN`, `MAX_RINGTONE_LENGTH`, `MAX_SHORT_NAME_LEN`,
`MAX_INPUT_EVENT_CODE`, `MAX_INPUT_KB_CHAR`, `MAX_INPUT_TOUCH_X` and
`MAX_INPUT_TOUCH_Y`; their owners live in `meshtastic.node_runtime.shared`.

For `Node.startOTA`, use canonical call style in first-party code and docs:
`startOTA(mode=..., ota_file_hash=...)`. The legacy `hash` keyword is resolved
in `meshtastic.node_runtime.settings_runtime.admin.start_ota` (`legacy_hash`).
Legacy aliases (`ota_mode`, `ota_hash`,
and legacy `hash`) remain accepted silently for compatibility. Positional
calls keep the historical binding: the first argument is the transport mode
and the second is the firmware hash. When one logical argument arrives
through two spellings with the same value, it resolves silently; genuinely
different values raise `ValueError` before any packet is sent. On the local
node, required arguments and unknown keyword arguments are validated inside
the call before any packet is sent (raising `TypeError` for missing or
unknown arguments), rather than at function-binding time; a non-local
destination fails the pre-existing locality check first.

The Linux `Tunnel` supports one active instance per process, bound to the
interface passed at construction. Constructing another tunnel while the slot is
owned (including setup and teardown) raises `Tunnel.TunnelError`; close the
existing tunnel before opening a replacement. The `mt_config.tunnel_instance`
attribute and its historical alias expose the instance after setup completes.
Assignment and `mt_config.reset()` only change this compatibility attribute.
Keep the original instance and call `close()` to retire its ownership. Closing
an initializing tunnel requests cancellation; its constructor retains the
slot until rollback finishes. Closing an active tunnel wakes idle TUN reads,
retires receive dispatch, and admits no further sends. If a reader or an
admitted send does not drain within shutdown, the slot remains reserved
until it finishes. Receive callbacks keep their existing signature and only
forward packets from the bound interface.

### BLE and Related Exports

| Module                                            | Compatibility symbol                                                | Canonical symbol                                             |
| ------------------------------------------------- | ------------------------------------------------------------------- | ------------------------------------------------------------ |
| `meshtastic.interfaces.ble.client`                | `BLEClient.find_device()`                                           | `BLEClient.findDevice()`                                     |
| `meshtastic.interfaces.ble.client`                | `BLEClient._discover()`                                             | `BLEClient.discover()`                                       |
| `meshtastic.interfaces.ble.client`                | `BLEClient.is_connected()`                                          | `BLEClient.isConnected()`                                    |
| `meshtastic.interfaces.ble.client`                | `BLEClient.stop_notify()`                                           | `BLEClient.stopNotify()`                                     |
| `meshtastic.interfaces.ble.client`                | `BLEClient.async_await()`                                           | `BLEClient._async_await()`                                   |
| `meshtastic.interfaces.ble.client`                | `BLEClient.async_run()`                                             | `BLEClient._async_run()`                                     |
| `meshtastic.interfaces.ble.errors`                | `BLEErrorHandler.safe_execute()`                                    | `BLEErrorHandler._safe_execute()`                            |
| `meshtastic.interfaces.ble.errors`                | `BLEErrorHandler.safe_cleanup()`                                    | `BLEErrorHandler._safe_cleanup()`                            |
| `meshtastic.interfaces.ble.compatibility_service` | `BLECompatibilityEventPublisher.publish_connection_status_legacy()` | `BLECompatibilityEventPublisher.publish_connection_status()` |
| `meshtastic.ble_interface`                        | `BleakClient`                                                       | `bleak.BleakClient`                                          |
| `meshtastic.ble_interface`                        | `BleakScanner`                                                      | `bleak.BleakScanner`                                         |
| `meshtastic.ble_interface`                        | `BLEDevice`                                                         | `bleak.backends.device.BLEDevice`                            |
| `meshtastic.ble_interface`                        | `BleakError`                                                        | `bleak.exc.BleakError`                                       |
| `meshtastic.ble_interface`                        | `BleakDBusError`                                                    | `bleak.exc.BleakDBusError`                                   |
| `meshtastic.ble_interface`                        | `BleakGATTProtocolError`                                            | `bleak.exc.BleakGATTProtocolError`                           |
| `meshtastic.interfaces.ble.client`                | `BLEClient.ble_address`                                             | `BLEClient.bleAddress()`                                     |
| `meshtastic.interfaces.ble.interface`             | `BLEInterface.ble_address`                                          | `BLEInterface.bleAddress()`                                  |
| `meshtastic.interfaces.ble.interface`             | `BLEInterface.disconnect()`                                         | `BLEInterface.close()`                                       |
| `meshtastic.interfaces.ble.interface`             | `find_device()`                                                     | `findDevice()`                                               |
| `meshtastic.interfaces.ble.interface`             | `from_num_handler()`                                                | `BLENotificationDispatcher.from_num_handler()`               |
| `meshtastic.interfaces.ble.interface`             | `log_radio_handler()`                                               | `BLENotificationDispatcher.log_radio_handler()`              |
| `meshtastic.interfaces.ble.interface`             | `legacy_log_radio_handler()`                                        | `BLENotificationDispatcher.legacy_log_radio_handler()`       |
| `meshtastic.interfaces.ble.interface`             | `_from_num_handler()`                                               | `BLENotificationDispatcher.from_num_handler()`               |
| `meshtastic.interfaces.ble.interface`             | `_log_radio_handler()`                                              | `BLENotificationDispatcher.log_radio_handler()`              |
| `meshtastic.interfaces.ble.interface`             | `_legacy_log_radio_handler()`                                       | `BLENotificationDispatcher.legacy_log_radio_handler()`       |
| `meshtastic.interfaces.ble.interface`             | `_fromnum_notify_enabled`                                           | `BLENotificationDispatcher.fromnum_notify_enabled`           |
| `meshtastic.interfaces.ble.interface`             | `_malformed_notification_count`                                     | `BLENotificationDispatcher.malformed_notification_count`     |
| `meshtastic.interfaces.ble.interface`             | `_malformed_notification_lock`                                      | `BLENotificationDispatcher.malformed_notification_lock`      |
| `meshtastic.interfaces.ble.notifications`         | `BLENotificationDispatcher._log_radio_handler()`                    | `BLENotificationDispatcher.log_radio_handler()`              |
| `meshtastic.interfaces.ble.notifications`         | `BLENotificationDispatcher._legacy_log_radio_handler()`             | `BLENotificationDispatcher.legacy_log_radio_handler()`       |
| `meshtastic.interfaces.ble.management_runtime`    | `BLEManagementCommandHandler._start_management_phase()`             | `BLEManagementCommandHandler.start_management_phase()`       |
| `meshtastic.interfaces.ble.management_runtime`    | `BLEManagementCommandHandler._resolve_management_target()`          | `BLEManagementCommandHandler.resolve_management_target()`    |
| `meshtastic.interfaces.ble.management_runtime`    | `BLEManagementCommandHandler._acquire_client_for_target()`          | `BLEManagementCommandHandler.acquire_client_for_target()`    |
| `meshtastic.interfaces.ble.management_runtime`    | `BLEManagementCommandHandler._execute_with_client()`                | `BLEManagementCommandHandler.execute_with_client()`          |
| `meshtastic.interfaces.ble.compatibility_service` | `BLECompatibilityEventService.publish_connection_status_legacy()`   | `BLECompatibilityEventService.publish_connection_status()`   |
| `meshtastic.interfaces.ble.receive_service`       | `BLEReceiveRecoveryService`                                         | `BLEReceiveRecoveryController`                               |
| `meshtastic.interfaces.ble.state`                 | `current_state`                                                     | `_current_state`                                             |
| `meshtastic.interfaces.ble.state`                 | `is_connected`                                                      | `_is_connected`                                              |
| `meshtastic.interfaces.ble.state`                 | `is_closing`                                                        | `_is_closing`                                                |
| `meshtastic.interfaces.ble.state`                 | `can_connect`                                                       | `_can_connect`                                               |
| `meshtastic.interfaces.ble.state`                 | `is_connecting`                                                     | `_is_connecting`                                             |
| `meshtastic.interfaces.ble.state`                 | `is_active`                                                         | `_is_active`                                                 |
| `meshtastic.interfaces.ble.state`                 | `transition_to()`                                                   | `_transition_to()`                                           |
| `meshtastic.interfaces.ble.state`                 | `reset_to_disconnected()`                                           | `_reset_to_disconnected()`                                   |
| `meshtastic.interfaces.ble.state`                 | `_lock` property (internal compatibility alias)                     | `lock` property                                              |

### Powermon and Slog

| Module                                        | Compatibility symbol             | Canonical symbol                                                       |
| --------------------------------------------- | -------------------------------- | ---------------------------------------------------------------------- |
| `meshtastic.powermon.power_supply.PowerMeter` | `get_average_current_mA()`       | `getAverageCurrentMA()`                                                |
| `meshtastic.powermon.power_supply.PowerMeter` | `get_min_current_mA()`           | `getMinCurrentMA()`                                                    |
| `meshtastic.powermon.power_supply.PowerMeter` | `get_max_current_mA()`           | `getMaxCurrentMA()`                                                    |
| `meshtastic.powermon.power_supply.PowerMeter` | `reset_measurements()`           | `resetMeasurements()`                                                  |
| `meshtastic.powermon.ppk2.PPK2PowerSupply`    | `reset_measurements()`           | `resetMeasurements()`                                                  |
| `meshtastic.powermon.riden.RidenPowerSupply`  | `get_average_current_mA()`       | `getAverageCurrentMA()`                                                |
| `meshtastic.powermon.riden.RidenPowerSupply`  | `_getRawWattHour()`              | `_get_raw_watt_hour()`                                                 |
| `meshtastic.powermon.riden.RidenPowerSupply`  | `nowWattHour` attribute          | `now_watt_hour`-style internal value not introduced (legacy preserved) |
| `meshtastic.powermon.sim.SimPowerSupply`      | `get_average_current_mA()`       | `getAverageCurrentMA()`                                                |
| `meshtastic.powermon.stress`                  | `handle_power_stress_response()` | `handlePowerStressResponse()`                                          |
| `meshtastic.powermon.stress`                  | `onPowerStressResponse()`        | `handlePowerStressResponse()`                                          |
| `meshtastic.slog.arrow.ArrowWriter`           | `set_schema()`                   | `setSchema()`                                                          |
| `meshtastic.slog.arrow.ArrowWriter`           | `add_row()`                      | `addRow()`                                                             |
| `meshtastic.slog.slog`                        | `p_meter` property               | `pMeter` property                                                      |
| `meshtastic.slog.slog`                        | `_onLogMessage()`                | `_on_log_message()`                                                    |

Slog schema compatibility fields retained in `PowerLogger` rows and Arrow schema:

- `average_mW` (legacy alias field)
- `max_mW` (legacy alias field)
- `min_mW` (legacy alias field)

Preferred fields for current values are `average_mA`, `max_mA`, and `min_mA`.

### Other Modules

| Module                                        | Compatibility symbol | Canonical symbol  |
| --------------------------------------------- | -------------------- | ----------------- |
| `meshtastic.analysis.__main__`                | `to_pmon_names()`    | `toPmonNames()`   |
| `meshtastic.ota.ESP32WiFiOTA`                 | `hash_bytes()`       | `hashBytes()`     |
| `meshtastic.ota.ESP32WiFiOTA`                 | `hash_hex()`         | `hashHex()`       |
| `meshtastic.remote_hardware`                  | `onGpioReceive()`    | `onGPIOReceive()` |
| `meshtastic.remote_hardware`                  | `onGPIOreceive()`    | `onGPIOReceive()` |
| `meshtastic.supported_device.SupportedDevice` | `usb_ids` property   | `usbIds` property |

## Maintained Public Names (Non-Alias)

These are historical primary names, not aliases. They are maintained as-is:
none carries a compatibility marker and none is a rename target. New maintained
public names that are not aliases belong here.

### `meshtastic.util`

`quoteBooleans`, `genPSK256`, `fromPSK`, `fromStr`, `toStr`, `pskToString`,
`stripnl`, `fixme`, `FixmeError`, `ourExit`, `catchAndIgnore`, `findPorts`,
`DotDict`, `Timeout`, `Acknowledgment`, `DeferredExecution`,
`removeKeysFromDict`, `detectWindowsPort`, `messageToJson`, `toNodeNum`,
`flagsToList`, `flagsFromList`, `channel_hash`, `generate_channel_hash`, `hexstr`, `ipstr`,
`readnet_u16`, `convert_mac_addr`, `snake_to_camel`, `camel_to_snake`,
`detect_supported_devices`, `detect_windows_needs_driver`,
`eliminate_duplicate_port`, `is_windows11`, `get_unique_vendor_ids`,
`get_devices_with_vendor_id`, `active_ports_on_supported_devices`,
`check_if_newer_version`.

### BLE facade export lists

The BLE package and compatibility facade both list these names in `__all__`:

- classes: `BLEInterface`, `BLEClient`, `BLEConfig`;
- typed errors: `MeshtasticBLEError`, `BLEDiscoveryError`,
  `BLEDeviceNotFoundError`, `BLEConnectionSuppressedError`,
  `BLEConnectionTimeoutError`, `BLEAddressMismatchError`,
  `BLEDBusTransportError`;
- UUID constants: `SERVICE_UUID`, `TORADIO_UUID`, `FROMRADIO_UUID`,
  `FROMNUM_UUID`, `LEGACY_LOGRADIO_UUID`, `LOGRADIO_UUID`;
- error-message constants: `ERROR_TIMEOUT`, `ERROR_MULTIPLE_DEVICES`,
  `ERROR_READING_BLE`, `ERROR_NO_PERIPHERAL_FOUND`, `ERROR_WRITING_BLE`,
  `ERROR_CONNECTION_FAILED`, `ERROR_NO_PERIPHERALS_FOUND`,
  `BLECLIENT_ERROR_ASYNC_TIMEOUT`;
- `logger` (legacy export) and `sanitize_address`.

`meshtastic.ble_interface` additionally re-exports the legacy Bleak names listed
in the BLE tables above.

### Other public names

`meshtastic.admin_response.contract_for_admin_request`,
`meshtastic.region_presets.decode_region_preset_map`,
`meshtastic.__main__.main` and `meshtastic.__main__.common`, the
`meshtastic.analysis.__main__` helpers (`get_pmon_raises`, `get_board_info`,
`choose_power_column`, `create_argparser`, `create_dash`, `main`), the
`meshtastic.slog.slog` module attributes `log_defs` and `log_regex`.

The experimental interface proxy supports its CLI, not an import-level API.
Its implementation helpers live in `meshtastic.interface_proxy.server`
(`serve`, `bridge`, `run_tcp_proxy`, `run_single_endpoint`),
`meshtastic.interface_proxy.channels` (`connect_upstream`, `parse_tcp_endpoint`),
and `meshtastic.interface_proxy.wire` (`validate_payload`, `frame`). These
are internal functions, not package-root exports or stability commitments.

## Fresh configuration reads

Node.readConfig, Node.readModuleConfig, and Node.readPreference are public
synchronous reads. They return detached values, preserve caches, and use a
finite positive operation timeout. Historical requestConfig calls retain their cache-populating behavior. Existing
typed getters retain None on response timeout.

The public meshtastic.errors request exceptions derive from
MeshInterface.MeshInterfaceError. Rejections retain the routing reason;
timeouts are also TimeoutError instances. Request context is available as
nodeNum, requestId (None before a sent packet is available), and operation.
Response handler retirement is scoped to the failed or completed request.

## Embedded commands

meshtastic.commands exposes executeCommand, getCommandCapabilities,
CommandResult, and CommandCapabilities as public interfaces. API contract
version 1 maintains captured output, returned status and failures, bounded
managed waits, per-interface command serialization, and caller-owned transport
lifetime. Supported option spellings are discoverable and may expand additively.
The standalone CLI continues to support its transport-owning and long-running
flows. The meshtastic.cli package remains internal implementation machinery.

## Non-Public and Boundary Rules

- Symbols under `meshtastic/interfaces/ble/*` are internal by default unless
  explicitly exported via:
  - `meshtastic/ble_interface.py`, or
  - `meshtastic/interfaces/ble/__init__.py`.
- Do not add compatibility aliases for internal orchestration helpers
  (`runner`, `policies`, `coordination`, etc.) without explicit approval.
- `ReconnectPolicy` canonical names remain `next_attempt` and
  `get_attempt_count` (snake_case).
- `meshtastic.interfaces.ble.runner.get_zombie_runner_count()` remains
  internal snake_case-only.
- **Transitional:** some internal BLE collaborators accept both naming
  spellings for test doubles. Use one canonical name for new internal hooks.
- Existing `INTERNAL_COMPAT` entries are unchanged by that work and stay until
  their status is decided individually.

## Maintenance Checklist

When adding/changing compatibility behavior:

1. Update or add the code path with explicit `COMPAT_STABLE_SHIM` or
   `COMPAT_DEPRECATE` marker where appropriate.
2. Update this document in the same change.
3. Add/adjust tests for callability and warning behavior.
4. Run compatibility inventory grep and verify changes:
   - `rg -n "COMPAT_STABLE_SHIM|COMPAT_DEPRECATE" meshtastic`
5. Keep `.github/workflows/ci.yml` compatibility validation green:
   - inventory marker check (`rg -n "COMPAT_STABLE_SHIM|COMPAT_DEPRECATE" meshtastic`)
   - compatibility-focused pytest targets for alias callability and warning behavior
6. Run full project checks as documented in `docs/contributing.md`.
7. If a compatibility symbol is listed in both BLE status and module-mapping
   tables, update both entries in the same change to keep inventories aligned.
8. List maintained public primary names in _Maintained Public Names
   (Non-Alias)_. Use markers for maintained compatibility entrypoints,
   including the explicitly retained runtime-module export above.

## Structured node queries

`MeshInterface.queryNodes()` and `meshtastic.nodes.NodeQueryResult` are public
stable interfaces for detached cached observations. They perform no radio I/O.
`showNodes()` retains its text output and calling convention and shares the
snapshot, filtering, and sorting implementation with structured queries.

`NodeQueryResult.toDict()` and `--nodes --json` share JSON schema version 1.
Additive node fields may appear as firmware and cached observations evolve;
consumers should tolerate unknown fields and missing optional observations.
The schema envelope and byte encoding are maintained compatibility contracts.
The internal node database remains mutable for historical callers; a query
result does not expose shared mutable cache records.

## Opt-in constructor cancellation

The shared interfaces and SerialInterface, TCPInterface and BLEInterface accept
keyword-only cancelEvent=None. Existing positional parameters and default waits
remain callable. ConnectionCancelledError is available from meshtastic.cancellation
and extends MeshInterface.MeshInterfaceError. The signal applies only while the
constructor is running; it does not become a live-session cancellation policy.
See [connection cancellation](guides/connection-cancellation.md) for usage and
native-operation limits.
