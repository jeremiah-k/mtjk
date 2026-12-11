# mtjk comprehensive audit — 2026-12-10

Static-analysis-first audit of the whole tree at `develop` `c1dc9fdf`
(`2.7.11.post15`). No product code was changed. No test suite was run (per
instruction: static analysis for the audit, targeted tests after branches are
built).

**Rechecked 2026-12-10 against the same commit after maintainer corrections.**
Three findings were wrong and are corrected in place (§3.A1, §3.B1, §3.B2);
the corrections are listed in §0. A pinned, read-only upstream comparison was
added (§5).

Constraint honored throughout: **nothing mtjk-specific is proposed for removal**
without explicit approval. Dead/unreferenced members are reported, not deleted.

---

## 0. Corrections applied after recheck

| Original claim                                                                                | Verified reality on `c1dc9fdf`                                                                                                                                                                                                                                                                                                                                                                                              |
| --------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Six documented tunnel aliases carry no `COMPAT_*` marker                                      | **Wrong.** Two block markers cover all seven: `tunnel.py:205` (the three instance attributes) and `tunnel.py:629` (`_shouldFilterPacket`, `_ipToNodeId`, `_nodeNumToIp`, `sendPacket`). Their scope text is generic; five of the seven aliases have no test reference.                                                                                                                                                      |
| 49 `_dispatch_public_or_underscore` resolver sites across three modules                       | **Wrong.** `connection.py` defines the resolver once and calls it **11** times. `interface.py` uses two different helpers (`_compat_dispatch_callable`, `_compat_get_bool_member`, 10 public/legacy pairs) and `receive_service.py` a third (`_resolve_private_public_callable`, 7 sites) — 28 resolution sites in total, plus 7 dual-name alias methods in `connection.py` and 8 marked compat wrappers in `interface.py`. |
| `mark_ack_nak_handler` is the only writer of `_ack_nak_handlers`, so the dict is always empty | **Wrong.** `_register_response_handler` writes it (`request_wait.py:198,200`); readers at `:764,786`. `mark_ack_nak_handler` is a _second, unused_ writer — evaluate the wrapper, keep the state and its readers.                                                                                                                                                                                                           |

Method fix that produced the first correction: the first marker pass resolved
only the symbol immediately after a marker, so block markers and docstring
markers were missed. The inventory in §3.A now comes from a block-aware pass
over 139 production markers.

---

## 1. Method

| Step                     | Tool / command                                                                                                                                                                                                                   | Result                                           |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ |
| Type gate                | `mypy meshtastic/ examples/ tests/ --strict` (mypy 2.4.1, py3.14, `--all-extras --group powermon`)                                                                                                                               | **clean**, 486 files                             |
| Lint gate                | `pylint meshtastic examples/` (pylint 4.2.0)                                                                                                                                                                                     | **10.00/10**                                     |
| Test lint gate           | `ruff check meshtastic/tests tests` (ruff 0.17.6, trunk pin)                                                                                                                                                                     | **clean**                                        |
| Library lint (not in CI) | `ruff check meshtastic examples bin` (repo rule set `B,D3,D4,E,F`)                                                                                                                                                               | **clean**                                        |
| Extended lint            | ruff `--select B,BLE,S,TRY,EXE,DTZ,PIE,RSE,PLW,PLR,PLC,ASYNC,PERF,RUF,PGH,ERA,T20,A,C4,ISC,G,INP` + `--select UP,SIM,RET,EM,FBT,PT,TD,FIX`                                                                                       | candidate list, triaged below                    |
| Dead code                | `vulture meshtastic examples bin --min-confidence 60` + repo-wide identifier reference scan (code, tests, docs, bin, workflows)                                                                                                  | triaged below                                    |
| API surface              | `bin/extract_api_surface.py meshtastic` vs `meshtastic/tests/api_baselines/api_baseline.json`                                                                                                                                    | **identical** (`jq -S` diff empty, 10377 B both) |
| Compat inventory         | block-aware AST pass over 139 production `COMPAT_STABLE_SHIM` / `COMPAT_DEPRECATE` markers (plus 2 in the test tree) vs `docs/compatibility.md` tables                                                                           | drift both directions (§3.A)                     |
| Prune safety             | per candidate: references (code/tests/bin/docs/examples/workflows, excluding this audit and its plan), `__all__` membership, `Protocol`/`ABC` declarations, string-literal/dynamic mentions, stale-branch references             | all 14 clear (§3.B2)                             |
| Pinned upstream          | read-only shallow checkout of `meshtastic/python` `c02cc5523925a348e50e46151fb67511bd9be2a4` in `/tmp`; `bin/extract_api_surface.py` on both trees + `bin/compare_api_surfaces.py`; module/public-name/CLI-flag/constructor diff | §5                                               |
| Invariants               | custom AST checks: public/internal naming, lock nesting, module docstrings, `type: ignore` coding, `random.seed`, `sys.exit` in library, `connection.lost` publishers                                                            | §4                                               |
| Docs / CI                | doc link + backticked path/module/identifier/flag existence, workflow path + python-version scan, policy-doc cross-read, CI check-name consumer search                                                                           | §3.F                                             |

Environment notes (not repo defects):

- Analysis ran in an isolated venv (`UV_PROJECT_ENVIRONMENT=/tmp/mtjk-audit/venv`)
  so the developer's `.venv` was left untouched.
- The repo `.venv` is out of sync with `uv.lock` (pylint 4.1.5 vs 4.2.0; no
  `powermon`/`analysis` extras). A mypy run against it **falsely** reports
  `import-not-found` + `unused-ignore` for `ppk2_api` because `.mypy_cache/3.14`
  caches module resolution from that incomplete environment. Re-running with a
  fresh `--cache-dir` and full extras is clean. Anyone seeing those two errors
  should refresh the cache/env before "fixing" `meshtastic/powermon/ppk2.py:23`.

---

## 2. Verdict

All maintained gates are green and the documented invariants hold (§4). The
findings are **consistency, inventory, dead-code, suppression-hygiene and
documentation-drift** issues — the class of debt that is cheap to fix now and
expensive after an upstream drop-in. No confirmed runtime defect was found. The
closest things are a diagnostics gap that loses _context_ (not the exception,
which propagates and is logged with a traceback at the CLI boundary) and several
weak-test patterns.

| Severity | Count | Themes                                                                                                                                              |
| -------- | ----- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| High     | 5     | compat inventory ↔ code drift (A1–A4), BLE dual-name layer (B1)                                                                                     |
| Medium   | 11    | unreferenced/test-only members (B2–B4), suppression + assertion hygiene (C1–C6), setURL diagnostics (D1), stale policy doc (F1), CI name drift (F2) |
| Low      | 16    | mechanical consistency (E1–E6), doc/config nits (F3–F6), repo hygiene (G1–G6)                                                                       |
| Info     | 1     | pinned upstream comparison: no breaking gaps, 9 upstream public names mtjk lacks (§5)                                                               |

---

## 3. Findings

### A. Compatibility inventory ↔ implementation (high)

`AGENTS.md` and `docs/contributing.md` make `docs/compatibility.md` the source of
truth and the `COMPAT_*` markers its grep-able implementation inventory. The two
disagree in both directions, and a third policy document
(`.github/copilot-instructions.md`) states a stricter rule than either.

**A1 — Documented aliases whose marker or coverage is incomplete (corrected).**

- **Tunnel: markers exist, scope is generic.** `meshtastic/tunnel.py:205`
  ("legacy instance attribute aliases") covers `udpBlacklist`, `tcpBlacklist`,
  `protocolBlacklist`; `meshtastic/tunnel.py:629` ("backward-compatible aliases
  for existing callers/tests") covers `_shouldFilterPacket`, `_ipToNodeId`,
  `_nodeNumToIp`, `sendPacket`. Neither names the symbols it covers or points at
  the `docs/compatibility.md` table. **Five of the seven aliases have no test
  reference anywhere** (`udpBlacklist`, `tcpBlacklist`, `protocolBlacklist`,
  `_ipToNodeId`, `_nodeNumToIp`); `_shouldFilterPacket` is exercised by
  `meshtastic/tests/test_tunnel.py` and `sendPacket` by
  `meshtastic/tests/test_tunnel_ownership.py`.
- **`startOTA`: the marker sits at the implementation, not the maintained
  entrypoint.** `meshtastic/node_runtime/settings_runtime/admin.py:172` marks
  `legacy_hash = extra_kwargs.pop("hash", None)`, while the public entrypoint
  that accepts the legacy keywords — `Node.startOTA`
  (`meshtastic/node.py:1486`, parameters `ota_mode`, `ota_hash`, `**kwargs`) —
  carries no marker. `docs/compatibility.md` and `AGENTS.md` both document the
  aliases on `startOTA`.

**A2 — Markers in code that the inventory never mentions** (21 production
markers at 14 locations, plus 2 in the test tree). None of the names below
appears in `docs/compatibility.md`:

| Marker                                                                           | Covers                                                                                                                                                                                                                                                                                                                          |
| -------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `meshtastic/__init__.py:172`                                                     | `publishingThread`                                                                                                                                                                                                                                                                                                              |
| `meshtastic/__init__.py:183`                                                     | `REDACTED_TEXT`, `REDACTED_BYTES`, `DECODE_ERROR_KEY`, `ResponseCallback`, `ResponseHandler`, `ProtobufFactory`, `OnReceive`, `KnownProtocol`, `protocols`, plus 9 private receive handlers                                                                                                                                     |
| `meshtastic/__main__.py:49`                                                      | `BROADCAST_ADDR`, `LOCAL_ADDR` re-exports (scope ambiguous: the adjacent `cli.context` import sits in the same block)                                                                                                                                                                                                           |
| `meshtastic/__main__.py:55`                                                      | 9 legacy `cli.parser` imports (`addChannelConfigArgs`, `addConfigArgs`, `addConnectionArgs`, `addImportExportArgs`, `addLocalActionArgs`, `addPositionConfigArgs`, `addRemoteActionArgs`, `addRemoteAdminArgs`, `addSelectionArgs`, `parse_cli_args`) and 2 private helpers                                                     |
| `meshtastic/__main__.py:120`                                                     | `MAIN_LOOP_IDLE_SLEEP_SECONDS`, `SERIAL_RECONNECT_RETRY_SECONDS`, `SERIAL_LISTEN_CONNECTED_SLEEP_SECONDS`, `SERIAL_RX_THREAD_JOIN_TIMEOUT_SECONDS`, 5 private serial helpers                                                                                                                                                    |
| `meshtastic/__main__.py:1069`                                                    | `_is_repeated_field`, `_set_missing_flags_false`, `_prefix_base64_bytes_fields`, `_prefix_base64_key`, `CONFIG_TRUE_DEFAULTS`, `MODULE_TRUE_DEFAULTS`                                                                                                                                                                           |
| `meshtastic/cli/config_io.py:573`                                                | `prefix_base64_key` (implementation of `__main__._prefix_base64_key`)                                                                                                                                                                                                                                                           |
| `meshtastic/cli/configure_actions.py:44`                                         | `ConfigureReconnectResult`, 10 private verify helpers, timing constants (test-patch seam block)                                                                                                                                                                                                                                 |
| `meshtastic/interfaces/ble/discovery.py:474`                                     | `_discover_devices` (internal alias)                                                                                                                                                                                                                                                                                            |
| `meshtastic/interfaces/ble/interface.py:1939,1974,2009,2054,2126,2169,2200,2233` | 8 "compatibility wrapper for collaborator API migration" wrappers, e.g. `_discover_devices`, `_state_manager_is_connected`, `_establish_connection`                                                                                                                                                                             |
| `meshtastic/node.py:140`                                                         | 13 constants (`EMPTY_LONG_NAME_MSG`, `EMPTY_SHORT_NAME_MSG`, `MAX_CANNED_MESSAGE_LENGTH`, `FACTORY_RESET_REQUEST_VALUE`, `MAX_CHANNELS`, `MAX_DELETE_FILE_PATH_BYTES`, `MAX_LONG_NAME_LEN`, `MAX_RINGTONE_LENGTH`, `MAX_SHORT_NAME_LEN`, `MAX_INPUT_EVENT_CODE`, `MAX_INPUT_KB_CHAR`, `MAX_INPUT_TOUCH_X`, `MAX_INPUT_TOUCH_Y`) |
| `meshtastic/node_runtime/settings_runtime/admin.py:172`                          | `legacy_hash` (implements the documented `startOTA(hash=…)` alias)                                                                                                                                                                                                                                                              |
| `meshtastic/powermon/power_supply.py:15`                                         | `_warned_deprecations`, `_warned_deprecations_lock` (test-inspection aliases)                                                                                                                                                                                                                                                   |
| `meshtastic/version.py:11`                                                       | `PACKAGE_NAME`, `PROJECT_DISPLAY_NAME`                                                                                                                                                                                                                                                                                          |
| `meshtastic/tests/cli_test_utils.py:143,149`                                     | `run_cli_with_timeout`, `run_cli_argv_with_timeout` (test tree)                                                                                                                                                                                                                                                                 |

Markers that _are_ documented and were mis-flagged by the first pass (no
action): `meshtastic/__init__.py:138` (`serial_module` → documented
`meshtastic.serial`), `meshtastic/ble_interface.py:12` (legacy Bleak imports),
`meshtastic/__main__.py:72` (lockdown seams), `meshtastic/util.py:60`
(`blacklistVids`/`whitelistVids`), `meshtastic/interfaces/ble/interface.py:933,960`
(`_log_radio_handler`, `_legacy_log_radio_handler`),
`meshtastic/interfaces/ble/receive_service.py:43` (`BLEReceiveRecoveryService`),
`meshtastic/interfaces/ble/runner.py:502` (timeout alias),
`meshtastic/mesh_interface.py:1193` (`_sendPacket`),
`meshtastic/mt_config.py:128` (`tunnelInstance`),
`meshtastic/node_runtime/settings_runtime/__init__.py:18` (`toNodeNum`),
`meshtastic/node_runtime/seturl_runtime.py:1` (historical module path),
`meshtastic/powermon/riden.py:76` (`nowWattHour`),
`meshtastic/slog/slog.py:423` (`store_current_reading`).

**A3 — Maintained public surface that the inventory does not enumerate.**

- `meshtastic.util` historical public snake_case API (17 names): `stripnl`,
  `channel_hash`, `generate_channel_hash`, `hexstr`, `ipstr`, `readnet_u16`,
  `convert_mac_addr`, `snake_to_camel`, `camel_to_snake`,
  `detect_supported_devices`, `detect_windows_needs_driver`,
  `eliminate_duplicate_port`, `is_windows11`, `get_unique_vendor_ids`,
  `get_devices_with_vendor_id`, `active_ports_on_supported_devices`,
  `check_if_newer_version`.
- The whole BLE facade export list (`meshtastic/interfaces/ble/__init__.py`
  `__all__`, mirrored by `meshtastic/ble_interface.__all__`): 3 classes,
  7 typed errors, 6 UUID constants, 8 error-message constants, plus
  `logger` ("legacy export retained for compatibility") and `sanitize_address`
  ("intended for stable BLE consumers"). The inventory lists method aliases and
  the Bleak module-level imports, never these.
- `meshtastic.admin_response.contract_for_admin_request`,
  `meshtastic.region_presets.decode_region_preset_map`,
  `meshtastic.__main__.main` / `common`,
  `meshtastic.analysis.__main__` (`get_pmon_raises`, `get_board_info`,
  `choose_power_column`, `create_argparser`, `create_dash`, `main`),
  `meshtastic.slog.slog` module attributes (`log_defs`, `log_regex`),
  `meshtastic.interface_proxy` module functions (`serve`, `bridge`,
  `run_tcp_proxy`, `run_single_endpoint`, `connect_upstream`,
  `parse_tcp_endpoint`, `validate_payload`, `frame`).

**A4 — Marker policy vs practice.** `AGENTS.md`: markers apply to
"compatibility methods that are intentionally part of the maintained public
surface"; `.github/copilot-instructions.md`: "aliases are strictly for
historically public APIs". Code marks private re-exports (A2), test helpers, and
internal warn-once state. Either the policy text or the markers must move.

### B. BLE internal dual-name layer and unreferenced members (high / medium)

**B1 — Undocumented dual-name collaborator layer (inventory corrected).** The
layer exists so test doubles may implement either a public or an
underscore-prefixed collaborator method. Its real size:

| Module                                           | Resolution sites | How                                                                                                        |
| ------------------------------------------------ | ---------------- | ---------------------------------------------------------------------------------------------------------- |
| `interfaces/ble/interface.py`                    | 25               | `_compat_dispatch_callable` / `_compat_get_bool_member` (10) plus direct `_resolve_declared_callable` (15) |
| `interfaces/ble/connection.py`                   | 13               | `_dispatch_public_or_underscore` (11) plus direct `_resolve_declared_callable` (2)                         |
| `interfaces/ble/discovery.py`                    | 3                | direct                                                                                                     |
| `interfaces/ble/lifecycle_primitives.py`         | 3                | direct                                                                                                     |
| `interfaces/ble/notifications.py`                | 3                | direct                                                                                                     |
| `interfaces/ble/lifecycle_disconnect_runtime.py` | 2                | direct                                                                                                     |
| `interfaces/ble/reconnection.py`                 | 2                | direct                                                                                                     |
| `interfaces/ble/client.py`                       | 1                | direct                                                                                                     |
| `interfaces/ble/utils.py`                        | 1                | direct                                                                                                     |

53 resolution sites across nine modules, plus 7 dual-name alias methods in
`connection.py` and 8 marked wrappers in `interface.py` — none of it in
`docs/compatibility.md`. The layer is package-wide, not confined to three
modules: `interface.py` alone resolves collaborator and lifecycle hooks at 25
places (`set_receive_wanted`, `should_run_receive_loop`, `start_receive_thread`,
`_handle_disconnect`, `_on_ble_disconnect`, `_schedule_auto_reconnect`,
`set_event`, `close`, and the connection-verification hooks at
`:2881,2900,2930,2965,2992`). `receive_service.py` added 11 more before its
collapse landed on `refactor/ble-canonical-collaborators` (64 in total).

It is in tension with:

- `AGENTS.md`: "Any BLE methods introduced only in the refactored
  `meshtastic/interfaces/ble/*` package are not historical compatibility surface
  by default and should not get 'backwards compatibility' wrappers across files
  unless explicitly approved."
- `docs/compatibility.md` Non-Public rules: "Do not add compatibility aliases
  for internal orchestration helpers (`runner`, `policies`, `coordination`, …)
  without explicit approval."
- `.github/copilot-instructions.md`: "Avoid mass-generating aliases for internal
  orchestration methods."

`docs/architecture.md` only gestures at it ("monkeypatch seams where existing
users/tests rely on them"). Maintainer direction: treat it as **transitional**,
document it as such, and collapse it in a separate behavior-preserving refactor
with its own review (not a standing policy exemption).

Two properties make the collapse larger than the inventory suggests:

- **Precedence is argument order.** `compat_adapter._resolve_declared_callable`
  returns the first _explicitly declared_ callable in the order given, so the
  lifecycle-hook sites resolve private-first while the event-hook sites pass
  public-first. Production defines the private spelling for every lifecycle hook
  (`BLELifecycleController`) and for three of the four event hooks; `clear_events`
  exists under both spellings in production.
- **The public spellings are not aliases of the same object.** `set_receive_wanted`,
  `should_run_receive_loop` and `start_receive_thread` live on
  `BLEReceiveLifecycleCoordinator`, `handle_disconnect` on
  `BLEDisconnectLifecycleCoordinator`, `is_connection_closing` on
  `BLEShutdownLifecycleCoordinator`, while the lifecycle controller the receive
  service resolves exposes the underscore spellings. The public fallback is
  therefore load-bearing for doubles, not for production.

**B2 — Members with zero references anywhere** (code, tests, docs, bin,
workflows). Not removal proposals — evidence for the decision in B1.

| Member                                          | Location                                                |
| ----------------------------------------------- | ------------------------------------------------------- |
| `_sleep_with_backoff`                           | `meshtastic/interfaces/ble/policies.py:214`             |
| `_call_bool_hook`                               | `meshtastic/interfaces/ble/receive_service.py:206`      |
| `_begin_management_operation_locked`            | `meshtastic/interfaces/ble/interface.py:1658`           |
| `_validate_management_await_timeout`            | `meshtastic/interfaces/ble/interface.py:1667`           |
| `_validate_trust_timeout`                       | `meshtastic/interfaces/ble/interface.py:1690`           |
| `_ordered_admin_indexes`                        | `meshtastic/node_runtime/shared.py:52`                  |
| `_report_pref_validation`                       | `meshtastic/__main__.py:381`                            |
| `_DescriptorLike`                               | `meshtastic/__main__.py:749`                            |
| `_reject_pref_value`                            | `meshtastic/__main__.py:803`                            |
| `_assign_scalar_pref_value`                     | `meshtastic/__main__.py:815`                            |
| `_power_meter_requested`                        | `meshtastic/__main__.py:1226`                           |
| `record_queue_status` (public wrapper)          | `meshtastic/mesh_interface_runtime/queue_send.py:640`   |
| `correlate_queue_status_reply` (public wrapper) | `meshtastic/mesh_interface_runtime/queue_send.py:717`   |
| `mark_ack_nak_handler`                          | `meshtastic/mesh_interface_runtime/request_wait.py:122` |

**Deep check (a zero-reference grep is only the starting point).** For all 14:
zero references in code, tests, `bin/`, `docs/`, `examples/` and workflows
(excluding this audit and its plan); not a member of any `__all__`; not declared
in any `Protocol`/`ABC`; no string-literal mention anywhere (so no
`getattr`/`patch.object`/callback-map dispatch by name); not referenced on the
two stale local branches. `request_wait.mark_ack_nak_handler` is a _second_
writer of `_ack_nak_handlers` — `_register_response_handler`
(`request_wait.py:198,200`) is the live writer and readers sit at `:764,786`,
so the state stays; only the unused wrapper is a prune candidate.

**B3 — Members referenced only by tests** (production-dead, test-pinned):

| Member                                                                                                                                                                                                                                                                                                           | Location                                                  | Only reference                         |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------- | -------------------------------------- |
| `_reset_receive_retry_state`, `_reset_recovery_state` (3 defs each: protocol, state, adapter)                                                                                                                                                                                                                    | `ports.py:82,85`, `session_state.py:73,80,499,506`        | `tests/test_ble_session_state.py`      |
| `_with_timeout` (two copies wrapping `utils.with_timeout`)                                                                                                                                                                                                                                                       | `client.py:215`, `interface.py:984`                       | 3 BLE test modules                     |
| `_connection_state` (property)                                                                                                                                                                                                                                                                                   | `interface.py:2278`                                       | `tests/test_ble_interface_coverage.py` |
| `_set_hupcl_with_termios` — **explicit no-op** "retained for test compatibility"                                                                                                                                                                                                                                 | `serial_interface.py:469`                                 | 4 test modules (19 refs)               |
| `_get_management_client_if_available`, `_get_management_client_for_target`, `_get_current_implicit_management_address_locked`, `_execute_management_command`, `_finish_management_operation`, `_run_bluetoothctl_trust_command`, `_sanitize_address`, `_handle_malformed_fromnum`, `_invoke_safe_execute_compat` | `interface.py:877,887,1288,1302,1336,1633,1663,1789,1868` | BLE test modules                       |

**B4 — `SerialInterface._set_hupcl_with_termios`** is a documented no-op kept
alive only so tests that patch/call it keep passing (real HUPCL handling moved to
`_clear_hupcl_on_fd`, `serial_interface.py:147,160`). It carries no `COMPAT_*`
marker and is absent from the inventory — a test-compat shim in production code.

### C. Suppression and test-assertion hygiene (medium)

**C1 — Bare `# type: ignore` (policy violation).** `AGENTS.md`: ignores must be
narrowly coded. `meshtastic/tests/test_ble_lifecycle.py:2367` and `:2378` are the
only two bare ignores in the repo (both in mypy's scope).

**C2 — Blanket `# noqa` (13).** `meshtastic/tests/test_ble_lifecycle.py:2732`;
`meshtastic/tests/test_powermon_ppk2_coverage.py:95,113,131,150,167,227,243,263,282,303,321,781`.

**C3 — Pylint codes inside ruff `# noqa` directives (4).**
`meshtastic/__main__.py:68,86,88,91` use `# noqa: F401,W0611`; `W0611` is a
pylint code, invalid for ruff (RUF102 when enabled) and already covered by the
`pylint: disable=unused-import` above. Dead text today, misleading tomorrow.
(`__main__.py:86` and `cli/configure_actions.py:48` also carry a redundant
`F401` suppression — the names are used.)

**C4 — Dangling asyncio task in a test.** `tests/test_ble_runner_coverage.py:419`
calls `loop.create_task(...)` without keeping a reference (RUF006); the task can
be garbage-collected mid-flight, which is a flake source.

**C5 — Loose `pytest.raises(match=…)` patterns (16).** Unescaped regex
metacharacters make assertions match text the author did not intend, e.g.
`match="1..32"` (`meshtastic/tests/test_lockdown.py:110,112`) and
`match="power.ls_secs"`
(`meshtastic/tests/test_cli_connected_review_regressions.py:529`). Others:
`test_inject_nanopb_options.py:521`, `test_main_coverage.py:148,169`,
`test_main_preferences_export.py:618`,
`test_mesh_interface_queue_send_runtime.py:448,503,606`,
`test_node_runtime_settings.py:1547`, `test_payload_limits.py:444,484`,
`test_serial_bootstrap_recovery.py:195`, `test_simradio_harness.py:240`,
`test_websocket_interface.py:256`. Some are intentional alternations; each needs
a look, not a blanket `re.escape`.

**C6 — Broad exception/warning assertions (28).** `PT011` (15) and `PT030` (13):
`pytest.raises(Exception)` / `pytest.warns(Warning)`-style assertions that pass
for the wrong reason.

Context: 618 `type: ignore` in `meshtastic/tests`, 228 in `tests/`, 40 in
library, 3 in `bin/` — all coded, and mypy `--strict` (which includes
`--warn-unused-ignores`) reports none unused.

### D. Error handling and observability (medium / low)

**D1 — setURL partial-failure logs lose context, not the exception
(reframed).** The original exception is preserved and re-raised: the add-only
path re-raises inside its `except`, and replace-all re-raises `last_exception`
(`coordinator.py:646-647`). The CLI boundary then logs it with a traceback
(`meshtastic/__main__.py:998-999`). What the coordinator's own logs lack is
_context_ — and they cannot tell a failed write from a failed reconnect:

| Site                                                                    | What happened                                   | Missing                                                  |
| ----------------------------------------------------------------------- | ----------------------------------------------- | -------------------------------------------------------- |
| `coordinator.py:~496` (`except Exception:` in `_apply_add_only_locked`) | channel write failed after N writes             | failure kind, exception type                             |
| `coordinator.py:~577` (`except Exception as exc`, per attempt)          | replace-all write failed at a known stage       | exception type (`exc` is bound and stored, never logged) |
| `coordinator.py:~598`                                                   | reconnect returned `None` after a write failure | failure kind (reconnect, not write)                      |
| `coordinator.py:~631` (after the loop)                                  | final failure; `last_exception` in scope        | exception type                                           |
| `coordinator.py:~456`                                                   | resume sub-attempts exhausted                   | no exception available — kind only                       |

Secret constraint: these paths handle channel URLs that carry PSKs and admin
session keys. `cli/configure_actions._apply_configure_channel_url` deliberately
prints `Setting channel url to <redacted>`, and no reachable error message
interpolates the URL or the payload (parser errors interpolate only
`binascii`/`protobuf` error text). Added logs must therefore carry stage,
counts, failure kind and the **exception type name** — not `exc_info`, not
`str(exc)`.

**D2 — `logger.error(..., exc_info=True)` instead of `logger.exception` (1).**
`meshtastic/interfaces/ble/runner.py:397`.

**D3 — Production blind excepts worth a review pass (33 sites, most already
annotated with a rationale).** Non-test, non-example:
`__main__.py:667,714`; `cli/set_actions.py:707`; `commands.py:375,381`;
`configure_verify.py:384`; `interface_proxy/channels.py:333,447`;
`interface_proxy/endpoints.py:379`; `interface_proxy/server.py:334`;
`interfaces/ble/compatibility_service.py:483`; `interfaces/ble/interface.py:1073`;
`interfaces/ble/lifecycle_primitives.py:153`;
`interfaces/ble/management_runtime.py:762`;
`interfaces/ble/receive_service.py:239`;
`interfaces/ble/reconnection.py:600,644,654`; `interfaces/ble/runner.py:606`;
`node_runtime/seturl/coordinator.py:202,226,570`;
`node_runtime/transport_runtime/channel.py:94`; `stream_interface.py:205,264`;
`util.py:760`; `websocket_interface.py:153,322`.
The repo deliberately disables pylint `broad-except`; this list is the review
queue, not a defect list.

**D4 — Redundant parenthesized except.** `interfaces/ble/runner.py:396`:
`except (Exception) as e:`.

### E. Mechanical consistency, zero behavior change (low)

- **E1 `asyncio.TimeoutError` vs `TimeoutError`** (identical on the 3.11+ floor;
  `docs/compatibility.md` already promises "timeouts are also `TimeoutError`
  instances"): `interfaces/ble/discovery.py:169`, `interfaces/ble/runner.py:450`
  (`except (asyncio.TimeoutError, TimeoutError)` — redundant tuple),
  `interfaces/ble/utils.py:316` (+ its docstring), and
  `meshtastic/tests/test_interface_proxy.py:750,1373,2696`,
  `meshtastic/tests/test_tcp_interface_coverage.py:162`.
- **E2 `datetime.timezone.utc` vs `datetime.UTC`**:
  `mesh_interface_runtime/node_presentation.py:105,127` (3 uses),
  `examples/waypoint.py:70`.
- **E3 Timezone-awareness is mixed.** Naive `datetime.now()` in
  `slog/slog.py:361,847,960` (row timestamps, log-directory stamps),
  `powermon/riden.py:72` (device RTC), `examples/meshtastic_serial_message_reader.py:37`,
  versus UTC-aware rendering in `node_presentation.py`. The slog values are a
  persisted data format — **document the choice, do not silently change it**.
- **E4 Legacy typing style** (normalize only in areas being edited, per
  `docs/contributing.md`): 26 `typing` legacy imports (UP035), 46 quoted
  annotations (UP037), 2 `Optional[X]` (UP045), 2 `bytes()` → `b""`
  (`util.py:159,215`, UP018).
- **E5 Shebang without exec bit (2)**: `bin/generate_field_reference.py:1`,
  `examples/meshtastic_serial_message_reader.py:1`.
- **E6 Benign style**: loop-variable rebinding
  (`_port_discovery.py:78`, `util.py:1492`, `bin/inject_nanopb_options.py` ×5);
  `subprocess.getstatusoutput` shell invocations with fixed commands
  (`_port_discovery.py:145,158`); `PLR0402`/`PLC0414` re-export aliases (22,
  required by mypy `--no-implicit-reexport`).

### F. Documentation and configuration drift (medium / low)

**F1 — `.github/copilot-instructions.md` is a stale third policy source** and
contradicts the code and the other two policy docs:

| Claim                                                           | Reality                                                                                                    |
| --------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| "Type Checking: mypy (working toward strict mode)"              | strict is enforced in CI and `make ci`                                                                     |
| "Documentation: pdoc3"                                          | `pdoc` 16.0.0 (`Makefile:docs`)                                                                            |
| "`cli` extra: `segno`, `print-color`, `argcomplete`, `wcwidth`" | `pyproject.toml`: "CLI niceties are core dependencies; retain the historical no-op cli extra" (`cli = []`) |
| "The nodedb (`interface.nodes`) is read-only"                   | `docs/compatibility.md`: "The internal node database remains mutable for historical callers"               |
| "Tests are in `meshtastic/tests/`"                              | root `tests/` holds 43 test modules (1.2 MiB), mostly BLE                                                  |
| BLE module tree lists 13 modules                                | `meshtastic/interfaces/ble/` has 35 modules                                                                |
| "Install dependencies: `uv sync --locked --all-extras`"         | CI parity needs `--all-extras --group powermon`                                                            |
| "aliases are strictly for historically public APIs"             | contradicted by B1                                                                                         |

("Default timeout is 300 seconds" checks out: `node.py:202`,
`mesh_interface.py:326,855`, `interfaces/ble/interface.py:285`.)

**F2 — `.github/workflows/api-baseline.yml` names say py3.14, jobs run 3.15.**
Job names "API Baseline vs Upstream Master (py3.14)" / "… vs Develop (py3.14)" and
step names "Install Python 3.14" sit above `python-version: "3.15"`.
Consumer check: nothing in the repo references those display names (the only
cross-reference is the job **id** `needs: api-baseline-master`), and no other
workflow, doc or script mentions "API Baseline". GitHub branch-protection
required checks are not visible from the repo — if one lists the old display
name, the rename must be made in branch protection in the same change.

**F3 — `docs/maintainers/runtime-state-ownership-audit.md`** (dated 2026-11-06)
references modules that no longer exist (`interfaces/ble/management_compat_service.py`,
`management_service.py`) and uses bare filenames (`cache.py`, `connection.py`,
`policies.py`, …) that only resolve under `meshtastic/interfaces/ble/`. It is a
historical record, so a "paths as of 2026-11-06" note or path fixes are enough.

**F4 — Policy text vs practice on internal naming.** `AGENTS.md`: "All internal
methods and helpers should be prefixed with an underscore and use `snake_case`".
Internal packages (`meshtastic/cli/*`, `meshtastic/*_runtime/*`,
`meshtastic/interfaces/ble/*`) expose non-underscore module-level functions
(`normalize_pref_name`, `filter_nodes`, `with_timeout`, `sanitize_address`, …)
whose privacy comes from the module boundary, which `docs/compatibility.md`
already grants. Zero internal camelCase helpers exist (verified), so the
`_snake_case` half holds; the "underscore-prefixed" half needs a wording fix
rather than ~100 renames.

**F5 — Dead pytest marker.** `pytest.ini` declares `slow` (excluded by
`addopts`); no test uses it (`unitslow` is the used variant).

**F6 — `docs/architecture.md`** refers to `interfaces/ble/interface.py` without
the `meshtastic/` prefix.

### G. Repository hygiene and environment (low / info)

- **G1 — Two stale local branches whose remotes are gone.**
  `feat/packet-send-outcomes` (3 commits) and `feat/websocket-phone-api`
  (2 commits) are not merged into `develop` (`git cherry` shows all 5 as `+`),
  but their features are present in `develop` in rewritten form
  (`meshtastic/delivery.py`, `meshtastic/tests/test_delivery_outcome.py`,
  `meshtastic/websocket_interface.py`, `docs/guides/send-outcomes.md`,
  `docs/guides/transport-selection.md`). Merge base for both is `d542dd327`.
  Confirm intent before deleting; do not delete silently. Maintainer direction:
  **skip for now** — neither branch is touched by this work.
- **G2 — No `upstream` remote** in this clone, so `make api-baseline-master`
  cannot run locally (CI's nightly workflow covers it).
- **G3 — Non-test scripts inside `tests/`**: `close-bug.py`, `hello_world.py`,
  `tcp-test.py`, `tuntest.py` (3 TODOs citing upstream issues #9001–#9003).
  Not collected by pytest, but linted by the CI ruff job.
- **G4 — Very large test modules**: `tests/test_ble_lifecycle_receive_targets.py`
  (114 KiB), `meshtastic/tests/test_ble_lifecycle.py` (107 KiB),
  `meshtastic/tests/test_interface_proxy.py` (102 KiB),
  `tests/test_ble_interface_coverage.py` (85 KiB).
- **G5 — Local env drift** (see §1): `.venv` behind `uv.lock`; stale
  `.mypy_cache` can fabricate `import-not-found`/`unused-ignore`.
- **G6 — `meshtastic/tests/api_baselines/api_baseline_master.json`** is mode
  `600` in this working tree (git tracks only the exec bit, so not a repo
  issue).

---

## 4. Verified clean (evidence)

- **Gates**: mypy `--strict` clean (486 files, fresh cache, full extras); pylint
  10.00/10; ruff clean on `meshtastic/tests tests` and on `meshtastic examples bin`.
- **Bugbear**: 0 `B` findings repo-wide — no mutable default arguments, no
  function calls in defaults, no loop-variable binding in closures, no
  `raise` without `from` inside `except`.
- **API baseline** byte-identical to the current extracted surface.
- **`AGENTS.md` invariants**:
  - no `random.seed()` anywhere in library code;
  - library code does not call `sys.exit`/`our_exit` (only
    `meshtastic/analysis/__main__.py:40` CLI entry and the documented
    `meshtastic/test.py:575-576` harness);
  - `meshtastic.connection.lost` is published from exactly one site
    (`mesh_interface.py:1964`), guarded by `was_connected`;
  - no nested `MeshInterface` lock acquisition — AST scan of
    `mesh_interface.py` + `mesh_interface_runtime/*` found only sequential
    acquisitions (`sendDataWithOutcome` heartbeat→node-db,
    `_request_display_snapshot` node-db→display-capture);
  - BLE export boundary holds: `interfaces/ble/__init__.py` exports no
    `runner`/`policies`/`coordination` internals;
    `get_zombie_runner_count()` stays snake_case-only;
    `ReconnectPolicy.next_attempt` / `get_attempt_count` are the canonical names;
  - `mt_config.tunnelInstance` warns once on read, write and delete; `reset()`
    has no non-test callers, so "warn-once per process" holds in practice;
  - deprecation markers present for `util.dotdict`, `slog.root_dir`,
    `PowerLogger.store_current_reading`, the three `PowerMeter.get*CurrentmA`
    spellings, and the BLE runner `timeout=` alias;
  - analysis app binds `127.0.0.1` by default (`analysis/__main__.py:408-411`).
- **Naming**: 0 internal camelCase helpers; every module has a module docstring.
- **Concurrency**: all module-level mutable state reached through `global`
  (`ble/runner.py:680`, `ble/client.py:88`, `tunnel.py:212,559`,
  `stream_interface.py:173`) is lock-guarded.
- **Docs/CI**: no broken relative markdown links; every backticked identifier
  and CLI flag in `docs/` resolves; every workflow-referenced local path exists;
  release workflows run 3.15 and `pypi-publish.yml` validates the tag against
  `pyproject.toml`.

### Checked and dismissed (do not re-raise)

- `interfaces/ble/session_state.py:386,411` mutable class attributes
  (`_FIELD_MAP`, `_FIELD_DEFAULTS`) — read-only lookup tables (`.get`/`.items`/
  `.values`/`in` only). Optional hardening via `ClassVar[Mapping[…]]`, not a bug.
- `commands.py:151 _print_message`, `websocket_interface.py:114` and
  `interface_proxy/ws_input.py:79 process_redirect` — argparse / `websockets`
  hook overrides that library code calls internally (vulture cannot see them).
- `cli/bootstrap.py:657` and `slog/slog.py:723` "open without context manager" —
  owned by a session context manager / the instance, both carry an explicit
  pylint suppression.
- `node.py:542`, `mesh_interface.py:284,541-549` `print` — deliberate legacy
  stdout fallbacks (redirected-stdout parsing, no visible INFO handler).
- `util.py:741` `try/except: pass` — annotated stderr-reporting guard.
- `powermon` `getattr(self, "_closed", False)` — intentional tolerance for
  compatibility subclasses that skip `super().__init__()`.
- `interface_proxy/endpoints.py:329 wait_for_central()` — unbounded poll, but
  cancellable by `serve()`'s task cancellation and scoped to an experimental
  peripheral; design note, not a defect.
- `INP001` on `examples/*` (scripts), `E501` (my own CLI `--select` artifact),
  `RUF100` for non-enabled codes (`N802`, `SLF001`, `TRY003`, `BLE001`,
  `RUF022` — documentation for other tools), `PLC0414` re-export aliases,
  vulture "unused attribute" noise from generated protobuf modules.

---

## 5. Pinned upstream comparison (read-only)

Pinned `meshtastic/python` master `c02cc5523925a348e50e46151fb67511bd9be2a4`,
fetched into `/tmp/mtjk-upstream` — no remote, ref or config change in this repo.

**API surface** (`bin/extract_api_surface.py` on both trees, then
`bin/compare_api_surfaces.py`): **no breaking changes.** mtjk adds 26 `Node`
methods, 11 `MeshInterface` methods, 9 top-level exports (`DECODE_ERROR_KEY`,
`OnReceive`, `ProtobufFactory`, `REDACTED_BYTES`, `REDACTED_TEXT`,
`ResponseCallback`, `host_port`, `mesh_interface_runtime`, `node_runtime`) and
one legacy import path (`meshtastic.node_runtime.settings_runtime`). The only
"removed" entries are incidental module imports upstream's `__init__` leaves
reachable (`base64`, `datetime`, `google`, `os`, `platform`, `random`, `socket`,
`stat`, `sys`, `tabulate`, `threading`, `time`, `traceback`, `*`), which
`docs/compatibility.md` explicitly excludes from the compatibility surface.

**Signature deltas that are not annotation-only**

- `Node.ensureSessionKey(adminIndex=None)`, `Node.requestConfig(configType, adminIndex=None)` — documented in `docs/compatibility.md`.
- `Node.setFixedPosition(lat, lon, alt)` now accepts `None` for all three — **not documented**; record it as a release-relevant behavior difference.
- Constructor positional order is preserved for `SerialInterface`, `TCPInterface`, `StreamInterface`, `MeshInterface`, `Node` and `BLEInterface` (mtjk's real signature is `meshtastic/interfaces/ble/interface.py:279`). mtjk adds keyword-only `cancelEvent` (documented), TCP `connectTimeout`/`networkInterface`, BLE `auto_reconnect`/`pair_on_connect`/`bleAdapter`, and widens `timeout: int` → `float`.

**Committed snapshot.** `meshtastic/tests/api_baselines/api_baseline_master.json`
matches the pinned upstream surface; only its `provenance.sha`
(`f25e254ec11e6469fb8bef7e99368b5c4a7448fb`) differs from current upstream HEAD.

**Public names upstream has that mtjk lacks** (each verified absent in this tree):

| Upstream name                                      | mtjk nearest                                           |
| -------------------------------------------------- | ------------------------------------------------------ |
| `meshtastic.util.support_info`                     | `meshtastic.__main__.support_info()` / `supportInfo()` |
| `meshtastic.supported_device.pico2`                | absent (device entry)                                  |
| `meshtastic.mesh_interface.WANT_CONFIG_RETRY_SECS` | absent                                                 |
| `meshtastic.tcp_interface.GRACEFUL_CLOSE_TIMEOUT`  | absent                                                 |
| `meshtastic.test.testsRunning`                     | absent                                                 |
| `meshtastic.slog.arrow.chunk_size`                 | absent                                                 |
| `meshtastic.__main__.export_profile`               | `cli/config_io._export_profile` (private)              |
| `meshtastic.__main__.set_missing_flags_false`      | `_set_missing_flags_false` (private alias)             |
| CLI flag `--import-config`                         | absent                                                 |

**False gaps** (runtime-present, not statically visible): the nine
`meshtastic.__main__` `add*Args` re-exports; the BLE facade names (`BLEClient`,
UUID constants, `logger`) that `meshtastic/ble_interface.py` mirrors from
`meshtastic.interfaces.ble.__all__`; `mt_config.tunnelInstance` (module
`__getattr__`/`__setattr__`).

**Module inventory.** No upstream-only module is missing from mtjk. mtjk-only
modules are the fork's own (`cli/`, `*_runtime/`, `interfaces/ble/`,
`interface_proxy/`, `powermon/`, `slog/`, `analysis/`, `commands`, `delivery`,
`display`, `errors`, `host_port`, `cancellation`, …).

---

## 6. Reproduction

```bash
# isolated env with CI's dependency selection
UV_PROJECT_ENVIRONMENT=/tmp/mtjk-audit/venv uv sync --locked --all-extras --group powermon
uv pip install --python /tmp/mtjk-audit/venv/bin/python ruff==0.17.6 vulture
V=/tmp/mtjk-audit/venv/bin
$V/mypy meshtastic/ examples/ tests/ --strict --cache-dir=/tmp/mtjk-audit/mypy-cache
$V/pylint meshtastic examples/
$V/ruff check meshtastic/tests tests
$V/ruff check meshtastic examples bin
$V/ruff check meshtastic examples bin --select B,BLE,S,TRY,EXE,DTZ,PIE,RSE,PLW,PLR,PLC,ASYNC,PERF,RUF,PGH,ERA,T20,A,C4,ISC,G,INP \
  --ignore PLR2004,PLR0911,PLR0912,PLR0913,PLR0915,PLR0904,PLC0415,G004,S101,ISC002,ISC003
$V/ruff check meshtastic examples bin --select UP,SIM,RET,EM,FBT,PT,TD,FIX
$V/vulture meshtastic examples bin --min-confidence 60 --sort-by-size
$V/python bin/extract_api_surface.py meshtastic | jq -S . > /tmp/api_current.json
jq -S . meshtastic/tests/api_baselines/api_baseline.json | diff - /tmp/api_current.json

# pinned upstream, read-only
mkdir -p /tmp/mtjk-upstream && cd /tmp/mtjk-upstream && git init -q . \
  && git fetch -q --depth 1 https://github.com/meshtastic/python.git c02cc5523925a348e50e46151fb67511bd9be2a4 \
  && git checkout -q FETCH_HEAD && cd -
$V/python bin/extract_api_surface.py /tmp/mtjk-upstream/meshtastic > /tmp/upstream_surface.json
$V/python bin/compare_api_surfaces.py /tmp/upstream_surface.json /tmp/api_current.json \
  --base-label "upstream/c02cc552" --warning-only
```

---

## 7. Disposition summary

Handoff scope is the compatibility inventory, the concrete policy drift, the CI
labels, the setURL diagnostics and the deep-checked prune. Blanket lint, typing
and assertion sweeps are deferred; the inventory checker and the stale-branch
deletion are skipped.

| ID                    | Severity | Action                                                                                                                                                                                  | Approval needed         | Size |
| --------------------- | -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------- | ---- |
| A1                    | high     | clarify the two tunnel block markers' scope; add behavior tests for the 5 untested aliases; move the `startOTA` marker to `Node.startOTA`                                               | no                      | S    |
| A2                    | high     | 21 production markers at 14 locations: document the 7 public groups in `docs/compatibility.md`, drop the 16 markers on private/internal/test-inspection names                           | no                      | M    |
| A3                    | high     | enumerate the maintained non-alias public surface (util snake_case API, BLE facade `__all__`, misc public names)                                                                        | no                      | M    |
| A4                    | high     | align `AGENTS.md`, `docs/contributing.md` and `docs/compatibility.md` on marker scope and internal naming; describe the BLE dual-name layer as **transitional** (no standing exemption) | no                      | S    |
| B1                    | high     | document as transitional; collapse it in a separate behavior-preserving refactor with its own review and a real BLE smoke gate                                                          | **yes** (separate work) | L    |
| B2                    | medium   | prune the 14 deep-checked members; `mark_ack_nak_handler` evaluated on its own; keep `_ack_nak_handlers` and its readers                                                                | **yes**                 | M    |
| B3/B4                 | medium   | keep test-only seams until their tests can exercise the same behavior through a real collaborator; no marker for `_set_hupcl_with_termios`                                              | no (for now)            | —    |
| C1                    | medium   | add specific codes to the 2 bare `type: ignore`                                                                                                                                         | no                      | S    |
| C3                    | low      | drop `W0611` from 4 `# noqa` directives and one redundant `F401`                                                                                                                        | no                      | S    |
| C4                    | medium   | keep a reference to the created asyncio task                                                                                                                                            | no                      | S    |
| C2, C5, C6            | —        | **deferred** (blanket lint and assertion sweeps)                                                                                                                                        | —                       | —    |
| D1                    | medium   | setURL logs gain failure kind, stage, counts and exception **type**; no `exc_info`, no `str(exc)`; keep the original exception and the re-raise                                         | no                      | S    |
| D2, D4, E1–E6, F5, F6 | —        | **deferred** (mechanical sweeps; E1/D2/D4 touch BLE files the C refactor will touch)                                                                                                    | —                       | —    |
| D3                    | —        | out of scope (33 blind-except review queue)                                                                                                                                             | —                       | —    |
| F1                    | medium   | correct `.github/copilot-instructions.md` and shorten it where it duplicates canonical guidance                                                                                         | no                      | M    |
| F2                    | medium   | rename the two `api-baseline.yml` jobs/steps to py3.15 (no in-repo consumer; branch protection must move in the same change if it lists the old name)                                   | no                      | S    |
| F3                    | low      | dated-audit note in `docs/maintainers/runtime-state-ownership-audit.md`                                                                                                                 | no                      | S    |
| G1                    | —        | **skipped** (stale branches untouched)                                                                                                                                                  | —                       | —    |
| §5                    | info     | record the 9 upstream-only public names and the `setFixedPosition` delta as handoff decisions                                                                                           | no (decisions)          | S    |
