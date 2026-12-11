# Audit remediation implementation plan (revised for the 2.8.x handoff)

> **For agentic workers:** REQUIRED SUB-SKILL: `superpowers:executing-plans`
> (single agent — the maintainer asked for no subagents, so there is no
> independent per-task review; each branch ends with a self-review pass).
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** make mtjk internally consistent with its own compatibility inventory
and policy documents, fix the concrete policy drift, and remove only internals
that survive a deep check — without touching any mtjk feature, public name,
documented alias, the 2.7.7 BLE contract, or test-pinned seams.

**Architecture:** seven branches off `develop`, each owning a disjoint file set.
The BLE collaborator collapse (option C) is a **separate** branch with its own
review, its own before/after test evidence, and a real-hardware BLE smoke gate
before it can enter the handoff.

**Tech Stack:** Python 3.11–3.15, uv, mypy 2.4.1 (`--strict`), pylint 4.2.0,
ruff 0.17.6, pytest 9.2.0, hypothesis.

**Spec:** `docs/specs/2026-12-10-audit-remediation-design.md`
(audit evidence and corrections: `docs/audits/2026-12-10-mtjk-audit.md`).

## Global Constraints

- Python floor 3.11; PEP 604 unions; NumPy-style docstrings; public `camelCase`,
  internal `_snake_case` (`AGENTS.md`).
- `docs/compatibility.md` is authoritative for the compatibility surface; the
  `COMPAT_*` markers are its grep-able implementation inventory. **No new
  compatibility aliases** without maintainer approval.
- Marker scope: a `COMPAT_*` marker may sit only on a maintained **public**
  compatibility name. Private re-exports, internal-module aliases and test
  helpers are covered by the non-public rules instead.
- **BLE preservation (2.7.7 contract).** Do not change: the historical BLE public
  API present on this checkout; both facade export lists
  (`meshtastic/ble_interface.__all__` and `meshtastic.interfaces.ble.__all__`);
  the legacy Bleak module-level imports; documented method signatures and
  warning behavior; the explicitly retained underscore entrypoints
  (`_async_await`, `_async_run`, `_from_num_handler`, `_log_radio_handler`,
  `_legacy_log_radio_handler`, `BLEClient._discover`, and the dispatcher
  `_log_radio_handler` / `_legacy_log_radio_handler` shims).
- **INTERNAL_COMPAT entries stay** (`BLEStateManager.current_state`,
  `is_connected`, `is_closing`, `can_connect`, `is_connecting`, `is_active`,
  `transition_to`, `reset_to_disconnected`, `_lock`;
  `BLEManagementCommandHandler._start_management_phase` and siblings;
  `BLEInterface._fromnum_notify_enabled`, `_malformed_notification_count`,
  `_malformed_notification_lock`) until their status is decided individually.
- The BLE collaborator dual-name layer is documented as **transitional**, not as
  a standing policy exemption.
- No behavior change outside the setURL diagnostics (Task 9).
- Gates must stay green on every branch:
  `mypy meshtastic/ examples/ tests/ --strict`, `pylint meshtastic examples/`,
  `ruff check meshtastic/tests tests`.
- Branches off `develop`; local only; no push; no PR.
- Targeted tests only — never the full suite.
- Commit only the files a task names (`git add <paths>`; never `-a`/`-A`).
- Tooling: use an environment synced with `uv sync --locked --all-extras --group
powermon`. The repo `.mypy_cache` can fabricate `import-not-found` errors
  after a dependency change — pass a fresh `--cache-dir` (audit §1).

Gate commands used by every task below (adapt `V` to the environment):

```bash
V=/tmp/mtjk-audit/venv/bin          # or: prefix each with `uv run --locked`
$V/mypy meshtastic/ examples/ tests/ --strict --cache-dir=/tmp/mtjk-audit/mypy-cache
$V/pylint meshtastic examples/
$V/ruff check meshtastic/tests tests
```

## Review Focus

1. A marker or inventory row that duplicates a symbol in two tables — the
   compatibility doc's checklist item 7 requires both entries to change
   together.
2. A deleted member that is still reached by a computed `getattr`, a structural
   `Protocol`, or an external consumer outside this repo — the deep check covers
   exports, protocols, string-literal dispatch and both stale branches, but not
   third-party code.
3. A setURL log line that adds a field carrying channel material (URL, PSK,
   admin session key) — the added fields must be kind, stage, counts and
   exception **type name** only.
4. A CI display-name change that a branch-protection required check still lists
   under the old name.
5. A policy sentence added to one document and contradicted by another
   (`AGENTS.md`, `docs/contributing.md`, `docs/compatibility.md`,
   `.github/copilot-instructions.md`).

## Execution order

Task 1 first (it commits the three docs and leaves the working tree clean).
Tasks 2–13 in any order. Tasks 14–17 (option C) are a separate effort: they
start only after the handoff branches are green, and they cannot enter the
handoff until the real BLE smoke gate (Task 17) has been run on hardware.

---

## Branch 1 — `docs/audit-2026-12-10`

### Task 1: commit the audit, design and plan

**Files:**

- Create: `docs/audits/2026-12-10-mtjk-audit.md` (written)
- Create: `docs/specs/2026-12-10-audit-remediation-design.md` (written)
- Create: `docs/plans/2026-12-10-audit-remediation.md` (this file)

**Interfaces:** none; later branches do not depend on this branch's content.

- [ ] **Step 1: confirm nothing else is in the tree**

```bash
git status --short
```

Expected: only the three `docs/…` files listed above (untracked).

- [ ] **Step 2: create the branch and commit**

```bash
git switch -c docs/audit-2026-12-10
git add docs/audits/2026-12-10-mtjk-audit.md docs/specs/2026-12-10-audit-remediation-design.md docs/plans/2026-12-10-audit-remediation.md
git commit -m "docs: add 2026-12-10 comprehensive audit, remediation design and plan"
```

- [ ] **Step 3: verify the commit holds only docs**

```bash
git show --stat --oneline HEAD
git status --short
```

Expected: three `docs/` files in the commit; empty status.

- [ ] **Step 4: return to a clean develop**

```bash
git switch develop
git status --short
```

Expected: empty status.

---

## Branch 2 — `fix/compat-inventory`

Owns `docs/compatibility.md`, `AGENTS.md`, `docs/contributing.md`,
`meshtastic/tunnel.py`, `meshtastic/node.py`, `meshtastic/__init__.py`,
`meshtastic/__main__.py`, `meshtastic/version.py`,
`meshtastic/cli/config_io.py`, `meshtastic/cli/configure_actions.py`,
`meshtastic/interfaces/ble/discovery.py`, `meshtastic/interfaces/ble/interface.py`,
`meshtastic/powermon/power_supply.py`, `meshtastic/tests/cli_test_utils.py`,
`meshtastic/tests/test_tunnel.py`.

### Task 2: complete the tunnel and `startOTA` markers (audit A1)

**Files:**

- Modify: `meshtastic/tunnel.py:205`, `:629` (comment text only)
- Modify: `meshtastic/node.py:1486` (marker above `def startOTA(`)
- Test: `meshtastic/tests/test_tunnel.py`

**Interfaces:**

- Produces: marker comments that name the symbols they cover and point at the
  `docs/compatibility.md` table. No signature, attribute or behavior change.

- [ ] **Step 1: write the characterization test for the five untested aliases**

Add to `meshtastic/tests/test_tunnel.py`, building the tunnel exactly the way
the neighbouring `test_should_filter_packet_*` tests do:

```python
@pytest.mark.unit
def test_documented_tunnel_compat_aliases() -> None:
    """Documented compatibility aliases stay callable and delegate."""
    # build `tun` like test_should_filter_packet_random
    assert tun.udpBlacklist is tun.UDP_BLACKLIST
    assert tun.tcpBlacklist is tun.TCP_BLACKLIST
    assert tun.protocolBlacklist is tun.PROTOCOL_BLACKLIST
    assert tun._ipToNodeId(ip_bytes) == tun._ip_to_node_id(ip_bytes)
    assert tun._nodeNumToIp(node_num) == tun._node_num_to_ip(node_num)
```

(`_shouldFilterPacket` and `sendPacket` are already exercised by
`test_tunnel.py` and `test_tunnel_ownership.py`; do not duplicate them.)

- [ ] **Step 2: run it**

```bash
$V/python -m pytest meshtastic/tests/test_tunnel.py -q -k documented_tunnel_compat_aliases
```

Expected: PASS. This pins a documented surface that currently has no test; it
changes no behavior. **If it fails, a documented alias is broken: stop and
report it instead of continuing.**

- [ ] **Step 3: clarify the two block markers**

`tunnel.py:205` — name the three instance attributes and cite the doc table.
`tunnel.py:629` — name `_shouldFilterPacket`, `_ipToNodeId`, `_nodeNumToIp`,
`sendPacket` and cite the doc table.

- [ ] **Step 4: move the `startOTA` marker to the maintained entrypoint**

Above `def startOTA(` in `meshtastic/node.py`:

```python
# COMPAT_STABLE_SHIM: legacy keyword aliases (ota_mode, ota_hash, hash) are
# accepted silently; see docs/compatibility.md (Node and Tunnel).
```

Leave `admin.py:172` (`legacy_hash`) in place — it marks the implementation of
the documented legacy `hash=` alias.

- [ ] **Step 5: verify**

```bash
$V/python -m pytest meshtastic/tests/test_tunnel.py meshtastic/tests/test_tunnel_ownership.py \
  meshtastic/tests/test_node_behavioral_compat.py meshtastic/tests/test_ota.py -q
rg -n "COMPAT_STABLE_SHIM" meshtastic/tunnel.py meshtastic/node.py
$V/mypy meshtastic/ examples/ tests/ --strict --cache-dir=/tmp/mtjk-audit/mypy-cache
$V/pylint meshtastic examples/
$V/ruff check meshtastic/tests tests
```

Expected: tests pass; three marker lines in `tunnel.py` (2 clarified, unchanged
count) and one new marker above `Node.startOTA`; gates clean.

- [ ] **Step 6: commit**

```bash
git add meshtastic/tunnel.py meshtastic/node.py meshtastic/tests/test_tunnel.py
git commit -m "docs(compat): name the symbols each tunnel marker covers; mark startOTA aliases"
```

### Task 3: reconcile the 21 undocumented production markers (audit A2)

**Files:**

- Modify: `docs/compatibility.md`, `meshtastic/__init__.py:172,183`,
  `meshtastic/__main__.py:49,55,120,1069`, `meshtastic/version.py:11`,
  `meshtastic/node.py:140`, `meshtastic/node_runtime/settings_runtime/admin.py:172`
  (doc note only), `meshtastic/cli/config_io.py:573`,
  `meshtastic/cli/configure_actions.py:44`,
  `meshtastic/interfaces/ble/discovery.py:474`,
  `meshtastic/interfaces/ble/interface.py:1939,1974,2009,2054,2126,2169,2200,2233`,
  `meshtastic/powermon/power_supply.py:15`,
  `meshtastic/tests/cli_test_utils.py:143,149`

**Interfaces:**

- Consumes: the marker style from Task 2.
- Produces: inventory rows for the public groups; the dropped markers leave no
  trace except the transitional/internal sentences added in Task 5.

- [ ] **Step 1: document the public groups** — add rows (status
      `COMPAT_STABLE_SHIM`, silent) to the matching tables in
      `docs/compatibility.md`:

| Module                                           | Symbols                                                                                                                                                                                                                                                                                      |
| ------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `meshtastic.__init__`                            | `publishingThread`; `REDACTED_TEXT`, `REDACTED_BYTES`, `DECODE_ERROR_KEY`, `ResponseCallback`, `ResponseHandler`, `ProtobufFactory`, `OnReceive`, `KnownProtocol`, `protocols`                                                                                                               |
| `meshtastic.__main__`                            | `BROADCAST_ADDR`, `LOCAL_ADDR`; the nine legacy `cli.parser` imports (`addChannelConfigArgs`, `addConfigArgs`, `addConnectionArgs`, `addImportExportArgs`, `addLocalActionArgs`, `addPositionConfigArgs`, `addRemoteActionArgs`, `addRemoteAdminArgs`, `addSelectionArgs`, `parse_cli_args`) |
| `meshtastic.version`                             | `PACKAGE_NAME`, `PROJECT_DISPLAY_NAME`                                                                                                                                                                                                                                                       |
| `meshtastic.node`                                | the 13 constants at `node.py:140`                                                                                                                                                                                                                                                            |
| `meshtastic.node_runtime.settings_runtime.admin` | note on the existing `startOTA` row: `legacy_hash` implements the documented legacy `hash=` alias                                                                                                                                                                                            |

- [ ] **Step 2: split the `__init__.py:183` marker** — keep it over the public
      names; move the nine private assignments (`_packet_debug_summary`,
      `_sanitize_last_received`, the `_on_*_receive` handlers) under a plain comment
      with no `COMPAT_*` token.
- [ ] **Step 3: clarify the `__main__.py:49` scope** — the marker covers the two
      `_core_constants` re-exports; the adjacent `cli.context` import is not part of
      it (add a blank line or move the comment).
- [ ] **Step 4: drop the non-public markers** (keep the code):
      `meshtastic/__main__.py:120`, `meshtastic/__main__.py:1069`,
      `meshtastic/cli/config_io.py:573`, `meshtastic/cli/configure_actions.py:44`,
      `meshtastic/interfaces/ble/discovery.py:474`,
      `meshtastic/interfaces/ble/interface.py:1939,1974,2009,2054,2126,2169,2200,2233`,
      `meshtastic/powermon/power_supply.py:15`,
      `meshtastic/tests/cli_test_utils.py:143,149`.
- [ ] **Step 5: verify**

```bash
rg -n "COMPAT_STABLE_SHIM|COMPAT_DEPRECATE" meshtastic | wc -l
$V/python -m pytest meshtastic/tests/test_import_compatibility.py meshtastic/tests/test_mt_config.py \
  meshtastic/tests/test_powermon_power_supply.py meshtastic/tests/test_ble_naming_compatibility.py -q
$V/mypy meshtastic/ examples/ tests/ --strict --cache-dir=/tmp/mtjk-audit/mypy-cache
$V/pylint meshtastic examples/
$V/ruff check meshtastic/tests tests
```

Expected: 16 markers dropped; the `__init__.py:183` split repositions one marker
(net 0 added); the 7 public groups now have rows; tests and gates clean. Confirm
every dropped marker is gone and every documented symbol still has one.

- [ ] **Step 6: commit**

```bash
git add docs/compatibility.md meshtastic/__init__.py meshtastic/__main__.py \
  meshtastic/version.py meshtastic/node.py meshtastic/cli/config_io.py \
  meshtastic/cli/configure_actions.py meshtastic/interfaces/ble/discovery.py \
  meshtastic/interfaces/ble/interface.py meshtastic/powermon/power_supply.py \
  meshtastic/tests/cli_test_utils.py
git commit -m "docs(compat): align COMPAT markers with the compatibility inventory"
```

### Task 4: enumerate the maintained non-alias public surface (audit A3)

**Files:**

- Modify: `docs/compatibility.md`

**Interfaces:**

- Consumes: the row style from Task 3.
- Produces: a new `## Maintained Public Names (Non-Alias)` section.

- [ ] **Step 1: add the section** — three subsections, each stating these are
      historical primary names (status `PRIMARY`), not aliases, and unchanged:

1. `meshtastic.util` historical snake_case API — `stripnl`, `channel_hash`,
   `generate_channel_hash`, `hexstr`, `ipstr`, `readnet_u16`,
   `convert_mac_addr`, `snake_to_camel`, `camel_to_snake`,
   `detect_supported_devices`, `detect_windows_needs_driver`,
   `eliminate_duplicate_port`, `is_windows11`, `get_unique_vendor_ids`,
   `get_devices_with_vendor_id`, `active_ports_on_supported_devices`,
   `check_if_newer_version`.
2. **Both BLE facade export lists** — `meshtastic.interfaces.ble.__all__` and the
   `meshtastic.ble_interface.__all__` that mirrors it: 3 classes, 7 typed
   errors, 6 UUID constants, 8 error-message constants, `logger` (legacy),
   `sanitize_address`. State that both lists are maintained and must stay in
   sync.
3. Other public names — `meshtastic.admin_response.contract_for_admin_request`,
   `meshtastic.region_presets.decode_region_preset_map`,
   `meshtastic.__main__.main` / `common`, the `meshtastic.analysis.__main__`
   helpers, `meshtastic.slog.slog` module attributes (`log_defs`, `log_regex`),
   the `meshtastic.interface_proxy` module functions.

- [ ] **Step 2: update the Maintenance Checklist** — "New maintained public
      names that are not aliases belong in _Maintained Public Names (Non-Alias)_."
- [ ] **Step 3: verify**

```bash
$V/python -m pytest meshtastic/tests/test_api_baseline_comparison.py -q
```

Expected: pass (the API baseline is untouched); every relative link in `docs/`
resolves.

- [ ] **Step 4: commit**

```bash
git add docs/compatibility.md
git commit -m "docs(compat): enumerate maintained non-alias public names and both BLE export lists"
```

### Task 5: align the policy documents (audit A4, B1, F4)

**Files:**

- Modify: `AGENTS.md`, `docs/contributing.md`, `docs/compatibility.md`
  (Non-Public and Boundary Rules)

**Interfaces:**

- Consumes: the marker set from Tasks 2–4.
- Produces: the marker-scope rule, the internal-naming wording, and the
  transitional description of the BLE collaborator layer that Task 6 mirrors in
  `.github/copilot-instructions.md`.

- [ ] **Step 1: marker scope** — `AGENTS.md` and `docs/contributing.md` both
      gain: "Apply `COMPAT_STABLE_SHIM` / `COMPAT_DEPRECATE` only to maintained
      **public** compatibility names. Private re-exports, aliases inside internal
      modules, and test helpers are covered by the non-public rules instead."
- [ ] **Step 2: internal-naming wording** — both documents: "Internal helpers are
      `_snake_case`. Module-level functions in internal packages
      (`meshtastic/cli/*`, `meshtastic/*_runtime/*`, `meshtastic/interfaces/ble/*`)
      may be non-underscore `snake_case`; the module boundary is the privacy
      boundary."
- [ ] **Step 3: transitional BLE layer** — `docs/compatibility.md` → _Non-Public
      and Boundary Rules_ gains one bullet:

  "**Transitional:** BLE collaborator methods currently resolve under both a
  public and an underscore-prefixed name so test doubles may implement either —
  `connection._dispatch_public_or_underscore` (11 call sites),
  `interface._compat_dispatch_callable` / `_compat_get_bool_member` (10 pairs,
  8 marked wrappers) and `receive_service._resolve_private_public_callable`
  (7 sites), plus 7 dual-name alias methods in `connection.py`. This layer is
  internal, is being collapsed to one canonical method per collaborator, and is
  **not** a standing exemption: no new dual names."

  Do not add an exemption to `AGENTS.md` or `docs/contributing.md`.

- [ ] **Step 4: INTERNAL_COMPAT note** — one line in the same section: the
      existing `INTERNAL_COMPAT` entries are unchanged by this work and stay until
      their status is decided individually.
- [ ] **Step 5: verify** — no code change; re-read the three documents against
      each other and against the marker set: no sentence may contradict another
      document or the code.
- [ ] **Step 6: commit**

```bash
git add AGENTS.md docs/contributing.md docs/compatibility.md
git commit -m "docs(policy): define marker scope and internal naming; mark the BLE dual-name layer transitional"
```

---

## Branch 3 — `docs/policy-and-ci-drift`

### Task 6: correct and shorten `.github/copilot-instructions.md` (audit F1)

**Files:**

- Modify: `.github/copilot-instructions.md`

**Interfaces:**

- Consumes: the policy wording from Task 5 (marker scope; transitional BLE
  layer). `docs/compatibility.md` stays authoritative.

- [ ] **Step 1: add a source-of-truth preamble** — canonical policy lives in
      `AGENTS.md`, `docs/contributing.md`, `docs/compatibility.md` and
      `docs/architecture.md`; this file is orientation only and must not restate
      policy.
- [ ] **Step 2: fix the contradictions**

| Current                                                         | Replacement                                                                                            |
| --------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| "Type Checking: mypy (working toward strict mode)"              | "mypy `--strict`, enforced in CI and `make ci`"                                                        |
| "Documentation: pdoc3"                                          | "pdoc 16 (`make docs`)"                                                                                |
| "`cli` extra: `segno`, `print-color`, `argcomplete`, `wcwidth`" | "`cli` extra is a historical no-op; those packages are core dependencies"                              |
| "The nodedb (`interface.nodes`) is read-only"                   | "the node database stays mutable for historical callers; `queryNodes()` returns detached observations" |
| "Tests are in `meshtastic/tests/`"                              | "tests live in `meshtastic/tests/` and `tests/`"                                                       |
| 13-module BLE tree                                              | pointer to `meshtastic/interfaces/ble/` (no hardcoded list)                                            |
| "uv sync --locked --all-extras"                                 | "uv sync --locked --all-extras --group powermon"                                                       |

- [ ] **Step 3: align the alias sentence** — replace "aliases are strictly for
      historically public APIs" with the marker-scope rule plus one line pointing at
      the transitional BLE layer in `docs/compatibility.md`.
- [ ] **Step 4: shorten** — _Naming Conventions_, _Testing → Test Organization /
      Running Tests_ and _Development Workflow_ become two-line pointers to the
      canonical documents; keep the sections that carry orientation value (Project
      Overview, Technology Stack, Project Structure, Type Annotations, Error
      Handling, Pub/Sub Events, Protocol Buffers, Common Patterns, CLI Development,
      Dependencies, Important Notes).
- [ ] **Step 5: verify** — no relative link breaks; re-read against `AGENTS.md`,
      `docs/contributing.md` and `docs/compatibility.md` for contradictions.
- [ ] **Step 6: commit**

```bash
git add .github/copilot-instructions.md
git commit -m "docs: correct copilot instructions and defer policy to canonical docs"
```

### Task 7: fix the `api-baseline.yml` labels (audit F2)

**Files:**

- Modify: `.github/workflows/api-baseline.yml`

**Interfaces:** none. Consumer check already done: nothing in the repo
references the display names; the only cross-reference is the job id
`needs: api-baseline-master`.

- [ ] **Step 1: edit** — job names "API Baseline vs Upstream Master (py3.14)" /
      "API Baseline vs Develop (py3.14)" → "(py3.15)"; step names "Install Python
      3.14" → "Install Python 3.15". `python-version: "3.15"` stays.
- [ ] **Step 2: verify**

```bash
rg -n "3\.14" .github/workflows/api-baseline.yml
$V/python -c "import yaml; yaml.safe_load(open('.github/workflows/api-baseline.yml')); print('yaml ok')"
```

Expected: no `3.14` matches; `yaml ok`.

- [ ] **Step 3: commit**

```bash
git add .github/workflows/api-baseline.yml
git commit -m "ci: align api-baseline job names with the Python version they run"
```

- [ ] **Step 4: report the caveat** — if GitHub branch protection lists the old
      display name as a required check, update it in the same change; that setting
      is not visible from the repo.

### Task 8: date the runtime-state audit record (audit F3)

**Files:**

- Modify: `docs/maintainers/runtime-state-ownership-audit.md`

**Interfaces:** none.

- [ ] **Step 1: edit** — one line under the status line: "Module paths below are
      as of 2026-11-06; several referenced modules have since been renamed or
      removed."
- [ ] **Step 2: verify** — no relative link breaks.
- [ ] **Step 3: commit**

```bash
git add docs/maintainers/runtime-state-ownership-audit.md
git commit -m "docs: note that the runtime-state audit records paths as of its date"
```

---

## Branch 4 — `fix/seturl-diagnostics`

### Task 9: give the setURL partial-failure logs context (audit D1)

**Files:**

- Modify: `meshtastic/node_runtime/seturl/coordinator.py` — the add-only
  `except Exception:` block (~`:496`), the replace-all per-attempt
  `logger.warning` (~`:577`), the reconnect-failure `logger.error` (~`:598`),
  the final-failure `logger.error` (~`:631`), the resume-exhausted
  `logger.error` (~`:456`)
- Test: `meshtastic/tests/test_node_seturl.py` (or `meshtastic/tests/seturl/test_coordinator.py`)

**Interfaces:**

- Produces: log records carrying failure kind, stage, counts and the exception
  **type name**. No `exc_info`, no `str(exc)`, no URL, no channel settings, no
  admin key. The original exception object and the existing re-raise
  (`coordinator.py:646-647`) are untouched.

- [ ] **Step 1: write the failing test**

Add a test that drives a failing write and a failing reconnect through the
coordinator and asserts, on the captured log records:

```python
def test_partial_failure_logs_carry_context_without_secrets(caplog) -> None:
    # arrange a write failure with a channel URL whose payload contains a PSK
    # act: run the add-only / replace-all path
    # assert: at least one record names the failure kind and the exception type
    # assert: no record contains the URL, the base64 payload, or the PSK bytes
```

- [ ] **Step 2: run it to verify it fails**

```bash
$V/python -m pytest meshtastic/tests/test_node_seturl.py meshtastic/tests/seturl -q -k partial_failure_logs
```

Expected: FAIL (today's records carry neither the kind nor the type).

- [ ] **Step 3: implement**

- add-only failure: add `failure_kind="write"`, the written-channel count
  (already present) and `type(exc).__name__`. Bind `as exc` if it is not bound.
- replace-all per-attempt warning: add the exception type name (`exc` is already
  bound and stored as `last_exception`).
- reconnect failure: make the record say the reconnect failed, distinct from a
  write failure.
- final failure: add `type(last_exception).__name__` when it is not `None`.
- resume-exhausted: kind only (no exception is available).

- [ ] **Step 4: verify**

```bash
$V/python -m pytest meshtastic/tests/test_node_seturl.py meshtastic/tests/seturl -q
$V/mypy meshtastic/ examples/ tests/ --strict --cache-dir=/tmp/mtjk-audit/mypy-cache
$V/pylint meshtastic examples/
rg -n "exc_info|str\(exc\)|%s\", exc" meshtastic/node_runtime/seturl/coordinator.py
```

Expected: all setURL tests pass; gates clean; the last command shows no added
`exc_info` or exception-text interpolation in the touched log calls.

- [ ] **Step 5: commit**

```bash
git add meshtastic/node_runtime/seturl/coordinator.py meshtastic/tests/test_node_seturl.py
git commit -m "fix(seturl): log failure kind, stage and exception type on partial failures"
```

---

## Branch 5 — `chore/dead-code-prune`

### Task 10: prune the 14 deep-checked members (audit B2)

**Review:** per-task — destructive operation

**Files:**

- Modify: `meshtastic/interfaces/ble/policies.py:214` (`_sleep_with_backoff`),
  `meshtastic/interfaces/ble/receive_service.py:206` (`_call_bool_hook`),
  `meshtastic/interfaces/ble/interface.py:1658` (`_begin_management_operation_locked`),
  `:1667` (`_validate_management_await_timeout`),
  `:1690` (`_validate_trust_timeout`),
  `meshtastic/node_runtime/shared.py:52` (`_ordered_admin_indexes`),
  `meshtastic/__main__.py:381` (`_report_pref_validation`), `:749`
  (`_DescriptorLike`), `:803` (`_reject_pref_value`), `:815`
  (`_assign_scalar_pref_value`), `:1226` (`_power_meter_requested`),
  `meshtastic/mesh_interface_runtime/queue_send.py:640` (`record_queue_status`),
  `:717` (`correlate_queue_status_reply`),
  `meshtastic/mesh_interface_runtime/request_wait.py:122`
  (`mark_ack_nak_handler`)

**Interfaces:**

- Produces: nothing. Every name has zero references in code, tests, `bin/`,
  `docs/`, `examples/` and workflows; is in no `__all__`; is declared in no
  `Protocol`/`ABC`; has no string-literal mention; and is unreferenced on both
  stale branches (audit §3.B2). `request_wait._ack_nak_handlers` and its readers
  (`:764,786`) stay — `_register_response_handler` (`:198,200`) is the live
  writer; only the unused wrapper goes.

- [ ] **Step 1: re-run the deep check before deleting**

```bash
for s in _sleep_with_backoff _call_bool_hook _begin_management_operation_locked \
  _validate_management_await_timeout _validate_trust_timeout _ordered_admin_indexes \
  _report_pref_validation _DescriptorLike _reject_pref_value _assign_scalar_pref_value \
  _power_meter_requested record_queue_status correlate_queue_status_reply \
  mark_ack_nak_handler; do
  printf '%s: ' "$s"
  rg -n -w "$s" meshtastic tests bin docs examples .github \
    | grep -vE "docs/(audits|plans|specs)/" | grep -vE "def $s|class $s" | head -3
  echo
done
```

Expected: no output for any name. If any name has a reference, stop and report
it instead of deleting.

- [ ] **Step 2: delete the members** — remove each definition and any import
      that becomes unused. Do not touch `ports.py`, `session_state.py`,
      `client.py`, `interface.py`'s compat wrappers, `serial_interface.py`, or any
      INTERNAL_COMPAT entry.
- [ ] **Step 3: verify**

```bash
$V/mypy meshtastic/ examples/ tests/ --strict --cache-dir=/tmp/mtjk-audit/mypy-cache
$V/pylint meshtastic examples/
$V/ruff check meshtastic/tests tests
$V/python -m pytest tests/test_ble_policies.py tests/test_ble_session_state.py \
  tests/test_ble_interface_coverage.py tests/test_ble_interface_receive_runtime.py \
  tests/test_ble_interface_management_core.py meshtastic/tests/test_ble_lifecycle.py \
  meshtastic/tests/test_ble_reconnection_coverage.py meshtastic/tests/test_main_commands.py \
  meshtastic/tests/test_mesh_interface_queue_send_runtime.py \
  meshtastic/tests/test_mesh_interface_wait_receive.py \
  meshtastic/tests/test_node_runtime_settings.py meshtastic/tests/test_node_channels.py \
  meshtastic/tests/test_api_baseline_comparison.py -q
```

Expected: gates clean (mypy would flag a `Protocol` whose implementation
disappeared); all listed tests pass; no test needed editing.

- [ ] **Step 4: commit**

```bash
git add meshtastic/interfaces/ble/policies.py meshtastic/interfaces/ble/receive_service.py \
  meshtastic/interfaces/ble/interface.py meshtastic/node_runtime/shared.py \
  meshtastic/__main__.py meshtastic/mesh_interface_runtime/queue_send.py \
  meshtastic/mesh_interface_runtime/request_wait.py
git commit -m "refactor: remove unreferenced internal helpers"
```

### Task 11: drop pylint codes from ruff `noqa` directives (audit C3)

**Files:**

- Modify: `meshtastic/__main__.py:68,86,88,91`,
  `meshtastic/cli/configure_actions.py:48`

**Interfaces:** none.

- [ ] **Step 1: edit** — remove `,W0611` from the four `# noqa: F401,W0611`
      comments (pylint's `unused-import` is already disabled by the `pylint:
disable` above them). Leave the `F401` suppressions in place: removing one
      can change black/isort agreement on the frozen compat re-exports (see the
      `isort: off` note above them). The redundant `# noqa: F401` in
      `cli/configure_actions.py` is **not** touched here — that file is also edited
      by `fix/compat-inventory`, and the branches must stay file-disjoint.
- [ ] **Step 2: verify**

```bash
$V/ruff check meshtastic examples bin
$V/ruff check meshtastic/__main__.py --select B,D3,D4,E,F,RUF100,RUF102 --ignore E501 --output-format concise
$V/python -m pytest meshtastic/tests/test_main_commands.py meshtastic/tests/test_cli_configure_edge_cases.py -q
```

Expected: repo-scope ruff clean; no `RUF102` (`W0611`) entries; tests pass.
`RUF100` may still report `SLF001` suppressions — those document other tools
and stay.

- [ ] **Step 3: commit** — Tasks 10 and 11 both edit `meshtastic/__main__.py`, so
      they land as two commits split by file: the deletions in Task 10 (all files but
      `__main__.py`), then `__main__.py` (its deletions plus this suppression
      cleanup) with a message naming both.

---

## Branch 6 — `fix/test-hygiene`

### Task 12: code the two bare `type: ignore` comments (audit C1)

**Files:**

- Modify: `meshtastic/tests/test_ble_lifecycle.py:2367,2378`

**Interfaces:** none.

- [ ] **Step 1: remove both bare ignores and capture the codes**

```bash
$V/mypy meshtastic/ examples/ tests/ --strict --cache-dir=/tmp/mtjk-audit/mypy-cache
```

Expected: exactly two errors, at `test_ble_lifecycle.py:2367` and `:2378`; note
each error code. (Run the full gate, not a single file — a scoped run resolves
imports differently.)

- [ ] **Step 2: re-add narrowly coded ignores** (`# type: ignore[<code>]`). If a
      line produces no error, leave the comment off.
- [ ] **Step 3: verify**

```bash
$V/mypy meshtastic/ examples/ tests/ --strict --cache-dir=/tmp/mtjk-audit/mypy-cache
$V/python -m pytest meshtastic/tests/test_ble_lifecycle.py -q
rg -n "# type: ignore$" meshtastic examples tests bin
```

Expected: mypy clean; tests pass; the last command prints nothing.

- [ ] **Step 4: commit**

```bash
git add meshtastic/tests/test_ble_lifecycle.py
git commit -m "test: narrow two bare type-ignore comments"
```

### Task 13: keep a reference to the created asyncio task (audit C4)

**Review:** per-task — concurrency

**Files:**

- Modify: `meshtastic/tests/test_ble_runner_coverage.py:419`

**Interfaces:** none.

- [ ] **Step 1: store the task** — assign the `loop.create_task(...)` result to a
      name that stays alive for the rest of the test, so the event loop cannot
      garbage-collect it mid-flight.
- [ ] **Step 2: verify**

```bash
$V/python -m pytest meshtastic/tests/test_ble_runner_coverage.py -q
$V/ruff check meshtastic/tests tests --select RUF006 --output-format concise
```

Expected: tests pass; RUF006 reports nothing.

- [ ] **Step 3: commit**

```bash
git add meshtastic/tests/test_ble_runner_coverage.py
git commit -m "test(ble): retain a reference to the created runner task"
```

---

## Branch 7 — `refactor/ble-canonical-collaborators` (option C, separate review)

Scope: the **collaborator dispatch layer only**. Out of scope: the 2.7.7
compatibility surface, both facade export lists, the legacy Bleak imports, the
retained underscore entrypoints, and every `INTERNAL_COMPAT` entry (they stay
until decided individually).

Canonical mapping — one method per collaborator, underscore names win:

| Collaborator                                               | Canonical                                                                                                                                                           | Names removed                                                  | Sites                                                                              |
| ---------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| `connection.validator`                                     | `_validate_connection_request`                                                                                                                                      | `validate_connection_request` alias                            | `connection.py:934`, alias at `:245`                                               |
| `connection.state_manager`                                 | `_current_state`, `_is_closing`, `_transition_to`, `_reset_to_disconnected`                                                                                         | none (INTERNAL_COMPAT aliases stay) — only the dispatch goes   | `:944,955,968,980`                                                                 |
| `connection.thread_coordinator`                            | `_set_event`                                                                                                                                                        | `set_event`                                                    | `:992`                                                                             |
| `connection.client_manager`                                | `_create_client`, `_connect_client`, `_safe_close_client`                                                                                                           | `create_client`, `connect_client`, `safe_close_client` aliases | `:1028,1054,1066,1084,1096`; aliases at `:493,569,733`                             |
| `connection` orchestrator                                  | `_establish_connection`                                                                                                                                             | `establish_connection` alias                                   | alias at `:2164`                                                                   |
| discovery manager                                          | `_discover_devices`                                                                                                                                                 | `discover_devices`                                             | `interface.py:1963`; wrapper `:1939`                                               |
| state manager (interface side)                             | `_is_connected`                                                                                                                                                     | none (INTERNAL_COMPAT) — dispatch only                         | `interface.py:1987`; wrapper `:1974`                                               |
| validator / orchestrator / client manager (interface side) | `_check_existing_client`, `_establish_connection`, `_safe_close_client`, `_update_client_reference`                                                                 | public names                                                   | `interface.py:2033,2093,2109,2145,2157,2189`; wrappers `:2009,2054,2126,2169,2200` |
| reconnect policy                                           | `_should_retry`, `_get_delay`                                                                                                                                       | `should_retry`, `get_delay`                                    | `interface.py:2221,2253`; wrapper `:2233`                                          |
| interface receive hooks                                    | `_has_ever_connected_session`, `_is_connection_closing`, `_should_run_receive_loop`, `_set_receive_wanted`, `_handle_disconnect`, `_start_receive_thread`, `_close` | public hook names                                              | `receive_service.py:166,261,356,384,418,450,474`                                   |

### C execution notes (recorded 2026-12-10, before implementation)

**Resolver semantics that the collapse must preserve** (`connection.py:828`
`_dispatch_public_or_underscore`):

- with `prefer_instance_type` set and the target an instance of that type, the
  **public** member is _required_: missing → `AttributeError("<Type> is missing
required member '<public>'")`; non-callable → `AttributeError("<Type>.<public>
is not callable")`;
- otherwise the public member wins when callable/typed, then the underscore
  member; when neither resolves and no default is given →
  `AttributeError("<Type> has neither '<public>' nor '<underscore>'")`;
- production collaborator classes define **both** names, and the public alias
  delegates to the underscore implementation, so calling the underscore member
  directly is behavior-identical for real collaborators.

**Canonical choice:** the underscore name (internal helpers are `_snake_case`
per `AGENTS.md`).

**Corrected site count (second pass).** The layer is package-wide: 53
resolution sites across nine modules remain after the receive-service unit,
and 64 existed before it. `receive_service.py` held 11 of them, not 7: seven
lifecycle hooks through `_resolve_private_public_callable`
(`:166,261,356,384,418,450,474`) plus four event hooks resolved directly
with `_resolve_declared_callable` (`wait_for_event`,
`check_and_clear_event`, `clear_events`, `clear_event` at
`:295,313,326,332`).

**Precedence and production spellings.** `_resolve_declared_callable(target,
*names)` returns the first explicitly declared callable in argument order, so
lifecycle sites resolve private-first and event sites public-first. Production
spellings: `BLELifecycleController` defines the underscore form of all seven
lifecycle hooks (including `_close`); `_wait_for_event`,
`_check_and_clear_event` and `_clear_event` exist only privately;
`clear_events` and `_clear_events` both exist. Canonical = underscore works for
every production collaborator.

**Public spellings are separate classes, not aliases.** `set_receive_wanted`,
`should_run_receive_loop`, `start_receive_thread` belong to
`BLEReceiveLifecycleCoordinator`; `handle_disconnect` to
`BLEDisconnectLifecycleCoordinator`; `is_connection_closing` to
`BLEShutdownLifecycleCoordinator`. The public fallback in the receive service is
load-bearing only for doubles that expose the public spelling — those are the
ones to migrate (`tests/test_ble_interface_coverage.py:1650 handle_disconnect`
is the known one; re-scan before editing). To keep error behavior, each collapsed site resolves the
canonical member through one small helper that raises the _historical_ message
when it is absent, instead of letting a bare `AttributeError: ... has no
attribute '_x'` escape.

**Keep, do not collapse:** the documented `INTERNAL_COMPAT` aliases on
`BLEStateManager` (`current_state`, `is_connected`, `is_closing`, `can_connect`,
`is_connecting`, `is_active`, `transition_to`, `reset_to_disconnected`, `_lock`)
and on `BLEManagementCommandHandler`. Only the _dispatch_ that reaches them
collapses; the aliases themselves stay.

**Doubles that implement a public name and must migrate** (counts from the
2026-12-10 pass, `def <public>(` in `meshtastic/tests` + `tests`):
`create_client` ×3, `get_delay` ×1, `set_event` ×2, `current_state` ×2,
`is_closing` ×4, `transition_to` ×1, `reset_to_disconnected` ×1,
`handle_disconnect` ×1. Production defines both names for every collaborator
method (`_establish_connection` and `_discover_devices` appear twice because the
interface-side wrapper and the collaborator both define them).

**Before-evidence captured on `develop` `c1dc9fdf`** (re-run to compare):

```bash
V=/tmp/mtjk-audit/venv/bin
$V/python bin/extract_api_surface.py meshtastic | jq -S . > /tmp/ble-api-before.json   # 10377 bytes
$V/python -m pytest tests/test_ble_naming_compatibility.py tests/test_ble_service_shims_retired.py \
  meshtastic/tests/test_import_compatibility.py -q                                    # 45 passed
$V/python -m pytest tests/test_ble_interface_discovery_compat.py \
  tests/test_ble_connection_discovery_client_targets.py tests/test_ble_interface_connect_lifecycle.py \
  tests/test_ble_interface_connect_concurrency.py tests/test_ble_connection_edge_cases.py \
  tests/test_ble_integration_scenarios.py meshtastic/tests/test_ble_reconnection_coverage.py \
  tests/test_ble_notifications.py tests/test_ble_interface_receive_runtime.py \
  tests/test_ble_interface_management_core.py tests/test_ble_interface_trust_management.py \
  tests/test_ble_interface_shutdown_notifications.py meshtastic/tests/test_ble_shutdown_runtime.py -q   # 458 passed
```

(`tests/test_ble_reconnection_coverage.py` does not exist; reconnection coverage
in the root tree lives in `tests/test_ble_connection_edge_cases.py` and
`tests/test_ble_integration_scenarios.py`, which are included above.)

### Per-site dual-name mapping (surveyed 2026-12-10)

51 resolution sites parsed across the BLE package; 40 are internal and collapsible, 11 touch documented compatibility surface and must stay.

| Module                            | Line | Names in resolution order                                                          | Production declares                                           | Collapsible                |
| --------------------------------- | ---- | ---------------------------------------------------------------------------------- | ------------------------------------------------------------- | -------------------------- |
| `connection.py`                   | 699  | `safe_cleanup` → `_safe_cleanup`                                                   | `safe_cleanup`, `_safe_cleanup`                               | no — compatibility surface |
| `connection.py`                   | 934  | `validate_connection_request` → `_validate_connection_request`                     | `validate_connection_request`, `_validate_connection_request` | yes                        |
| `connection.py`                   | 944  | `current_state` → `_current_state`                                                 | `current_state`, `_current_state`                             | no — compatibility surface |
| `connection.py`                   | 955  | `is_closing` → `_is_closing`                                                       | `is_closing`, `_is_closing`                                   | no — compatibility surface |
| `connection.py`                   | 968  | `transition_to` → `_transition_to`                                                 | `transition_to`, `_transition_to`                             | no — compatibility surface |
| `connection.py`                   | 980  | `reset_to_disconnected` → `_reset_to_disconnected`                                 | `reset_to_disconnected`, `_reset_to_disconnected`             | no — compatibility surface |
| `connection.py`                   | 992  | `set_event` → `_set_event`                                                         | `set_event`, `_set_event`                                     | yes                        |
| `connection.py`                   | 1028 | `create_client` → `_create_client`                                                 | `create_client`, `_create_client`                             | yes                        |
| `connection.py`                   | 1054 | `connect_client` → `_connect_client`                                               | `connect_client`, `_connect_client`                           | yes                        |
| `connection.py`                   | 1066 | `connect_client` → `_connect_client`                                               | `connect_client`, `_connect_client`                           | yes                        |
| `connection.py`                   | 1084 | `safe_close_client` → `_safe_close_client`                                         | `safe_close_client`, `_safe_close_client`                     | yes                        |
| `connection.py`                   | 1096 | `safe_close_client` → `_safe_close_client`                                         | `safe_close_client`, `_safe_close_client`                     | yes                        |
| `connection.py`                   | 1857 | `findDevice` → `find_device` → `_find_device`                                      | `findDevice`, `find_device`                                   | no — compatibility surface |
| `discovery.py`                    | 102  | `discover` → `_discover`                                                           | `discover`, `_discover`                                       | yes                        |
| `discovery.py`                    | 662  | `discover` → `_discover`                                                           | `discover`, `_discover`                                       | yes                        |
| `discovery.py`                    | 700  | `async_await` → `_async_await`                                                     | `async_await`, `_async_await`                                 | no — compatibility surface |
| `interface.py`                    | 530  | `_set_receive_wanted` → `set_receive_wanted`                                       | `_set_receive_wanted`, `set_receive_wanted`                   | yes                        |
| `interface.py`                    | 545  | `_should_run_receive_loop` → `should_run_receive_loop`                             | `_should_run_receive_loop`, `should_run_receive_loop`         | yes                        |
| `interface.py`                    | 568  | `_start_receive_thread` → `start_receive_thread`                                   | `_start_receive_thread`, `start_receive_thread`               | yes                        |
| `interface.py`                    | 805  | `_handle_disconnect` → `handle_disconnect`                                         | `_handle_disconnect`, `handle_disconnect`                     | yes                        |
| `interface.py`                    | 826  | `_on_ble_disconnect` → `on_ble_disconnect`                                         | `_on_ble_disconnect`, `on_ble_disconnect`                     | yes                        |
| `interface.py`                    | 838  | `_schedule_auto_reconnect` → `schedule_auto_reconnect`                             | `_schedule_auto_reconnect`, `schedule_auto_reconnect`         | yes                        |
| `interface.py`                    | 849  | `set_event` → `_set_event`                                                         | `set_event`, `_set_event`                                     | yes                        |
| `interface.py`                    | 1963 | `discover_devices` → `_discover_devices`                                           | `discover_devices`, `_discover_devices`                       | yes                        |
| `interface.py`                    | 1987 | `is_connected` → `_is_connected`                                                   | `is_connected`, `_is_connected`                               | no — compatibility surface |
| `interface.py`                    | 2033 | `check_existing_client` → `_check_existing_client`                                 | `check_existing_client`, `_check_existing_client`             | yes                        |
| `interface.py`                    | 2093 | `establish_connection` → `_establish_connection`                                   | `establish_connection`, `_establish_connection`               | yes                        |
| `interface.py`                    | 2109 | `establish_connection` → `_establish_connection`                                   | `establish_connection`, `_establish_connection`               | yes                        |
| `interface.py`                    | 2145 | `safe_close_client` → `_safe_close_client`                                         | `safe_close_client`, `_safe_close_client`                     | yes                        |
| `interface.py`                    | 2157 | `safe_close_client` → `_safe_close_client`                                         | `safe_close_client`, `_safe_close_client`                     | yes                        |
| `interface.py`                    | 2189 | `update_client_reference` → `_update_client_reference`                             | `update_client_reference`, `_update_client_reference`         | yes                        |
| `interface.py`                    | 2221 | `should_retry` → `_should_retry`                                                   | `should_retry`, `_should_retry`                               | yes                        |
| `interface.py`                    | 2253 | `get_delay` → `_get_delay`                                                         | `_get_delay`                                                  | yes                        |
| `interface.py`                    | 2881 | `_verify_and_publish_connected` → `verify_and_publish_connected`                   | `_verify_and_publish_connected`                               | yes                        |
| `interface.py`                    | 2900 | `_emit_verified_connection_side_effects` → `emit_verified_connection_side_effects` | `_emit_verified_connection_side_effects`                      | yes                        |
| `interface.py`                    | 2930 | `_discard_invalidated_connected_client` → `discard_invalidated_connected_client`   | `_discard_invalidated_connected_client`                       | yes                        |
| `interface.py`                    | 2965 | `_finalize_connection_gates` → `finalize_connection_gates`                         | `_finalize_connection_gates`                                  | yes                        |
| `interface.py`                    | 2992 | `_is_owned_connected_client` → `is_owned_connected_client`                         | `_is_owned_connected_client`                                  | yes                        |
| `interface.py`                    | 3584 | `_close` → `close`                                                                 | `_close`, `close`                                             | yes                        |
| `interface.py`                    | 3638 | `_disconnect_and_close_client` → `disconnect_and_close_client`                     | `_disconnect_and_close_client`, `disconnect_and_close_client` | yes                        |
| `lifecycle_disconnect_runtime.py` | 116  | `schedule_reconnect` → `_schedule_reconnect`                                       | `_schedule_reconnect`                                         | yes                        |
| `lifecycle_disconnect_runtime.py` | 138  | `_client_manager_safe_close_client`                                                | `_client_manager_safe_close_client`                           | yes                        |
| `lifecycle_primitives.py`         | 326  | `join`                                                                             | `join`                                                        | yes                        |
| `notifications.py`                | 553  | `safe_execute` → `_safe_execute`                                                   | `safe_execute`, `_safe_execute`                               | no — compatibility surface |
| `notifications.py`                | 576  | `handle_unhandled_exception` → `_handle_unhandled_exception`                       | none                                                          | yes                        |
| `notifications.py`                | 883  | `safe_execute` → `_safe_execute`                                                   | `safe_execute`, `_safe_execute`                               | no — compatibility surface |
| `receive_service.py`              | 295  | `wait_for_event` → `_wait_for_event`                                               | `_wait_for_event`                                             | yes                        |
| `receive_service.py`              | 313  | `check_and_clear_event` → `_check_and_clear_event`                                 | `_check_and_clear_event`                                      | yes                        |
| `receive_service.py`              | 326  | `clear_events` → `_clear_events`                                                   | `clear_events`, `_clear_events`                               | yes                        |
| `receive_service.py`              | 332  | `clear_event` → `_clear_event`                                                     | `_clear_event`                                                | yes                        |
| `utils.py`                        | 129  | `safe_execute` → `_safe_execute`                                                   | `safe_execute`, `_safe_execute`                               | no — compatibility surface |

**Do not collapse.** `find_device` / `findDevice`, `async_await` / `_async_await`, `safe_execute` / `_safe_execute` and `safe_cleanup` / `_safe_cleanup` are the 2.7.7 compatibility contract, and the `BLEStateManager` spellings (`current_state`, `is_closing`, `transition_to`, `reset_to_disconnected`, `is_connected`, `can_connect`, `is_connecting`, `is_active`) are `INTERNAL_COMPAT` entries whose status is decided individually. A collapse that treats the whole layer as internal would break the 2.7.7 contract.

**Sites whose public spelling is absent in production** — the resolution exists only for doubles, so the canonical name is the declared one and the double must migrate: `interface.py:2253` (`get_delay`), `interface.py:2881,2900,2930,2965,2992` (connection-verification hooks), `lifecycle_disconnect_runtime.py:116` (`schedule_reconnect`), `notifications.py:576` (neither spelling is declared in production).

**Not parsed by this survey** (different call shapes, same layer): `client.py:411` passes name variables, `lifecycle_primitives.py` resolves through `_best_effort_call`, and `reconnection.py` resolves through its own helper.

### Progress (2026-12-10)

Unit 1 of the collapse landed on `refactor/ble-canonical-collaborators`: the
receive service resolves lifecycle and coordinator hooks by canonical name, the
`_resolve_private_public_callable` helper and the
`_resolve_declared_callable` import are gone, and the receive-target and
empty-queue doubles declare canonical spellings. Parity held against the
before-evidence (compatibility 45 passed, lifecycle 458 passed, API surface
unchanged) and across both BLE suites (root 1042 passed, library 844 passed).
Units 2 and 3 (interface-side dispatch, connection-side dispatch and aliases)
remain, and the hardware smoke gate is still open.

### Unit 2 and unit 3 requirements (surveyed 2026-12-10)

**Unit 2 — interface-side dispatch.** `BLEInterface._compat_dispatch_callable`
takes `public_name`, `legacy_name`, `fallback_attr_name`, `error_message`, `args`
and `kwargs`, resolves the first declared callable in that order, and raises
`AttributeError(error_message)` when none resolves; `_compat_get_bool_member`
probes each name in order, logs and continues on a raising callable, and raises
the same error when no bool resolves. Collapsing them means a single canonical
name plus the unchanged `error_message` and probe-logging behavior. Two
wrappers carry signature fallbacks that must survive: `_establish_connection`
retries without `emit_connected_side_effects`, and
`_client_manager_safe_close_client` retries without `disconnect_timeout`, both
on an unexpected-keyword `TypeError`.

Ten call sites resolve a collaborator member: `discover_devices`,
`is_connected`, `check_existing_client`, `establish_connection` (twice),
`safe_close_client` (twice), `update_client_reference`, `should_retry` and
`get_delay`. Production declares the underscore spelling for each; the
`BLEStateManager` public aliases stay as documented `INTERNAL_COMPAT` entries
while the resolution targets the underscore member.

About ten tests in `tests/test_ble_interface_coverage.py` (roughly lines
1603–1760) assert the public-over-legacy preference, the legacy fallback, the
fallback attribute and the not-found error; they pin the removed contract and
must be deleted or rewritten to the canonical one. Doubles that would need
migration: the retry-policy `get_delay` in
`tests/test_ble_interface_receive_runtime.py:107` and any state-manager double
reached through `_state_manager_is_connected` that declares only `is_connected`.

**Package-wide scope.** Beyond the units above, direct
`_resolve_declared_callable` sites resolve dual names in `discovery.py` (3),
`lifecycle_primitives.py` (3), `notifications.py` (3),
`lifecycle_disconnect_runtime.py` (2), `reconnection.py` (2), `client.py` (1)
and `utils.py` (1), and `interface.py` resolves 15 more directly. A complete
collapse is a package-scale refactor, so the unit list is a starting partition
rather than the whole surface.

**Unit 3 — connection-side dispatch.** `_dispatch_public_or_underscore` adds
`prefer_instance_type` (which _requires_ the public member on real collaborator
types), `call_member`, `underscore_attr_type` and `default_if_missing`; its
eleven call sites cover the validator, state manager, thread coordinator and
client manager. Collapsing it means one canonical name per collaborator,
deleting the seven alias methods
(`validate_connection_request`, `check_existing_client`, `create_client`,
`connect_client`, `update_client_reference`, `safe_close_client`,
`establish_connection`) and migrating the doubles that declare only the public
spelling (`create_client` ×3, `get_delay` ×1, `set_event` ×2 and the
state-manager spellings).

### Task 14: collapse the dispatch layer in production code

**Review:** per-task — concurrency

**Files:**

- Modify: `meshtastic/interfaces/ble/connection.py` (resolver at `:828`,
  11 call sites, 7 alias methods), `meshtastic/interfaces/ble/interface.py`
  (`_compat_dispatch_callable`, `_compat_get_bool_member`, 10 call sites,
  8 wrappers), `meshtastic/interfaces/ble/receive_service.py`
  (`_resolve_private_public_callable`, 7 call sites)

**Interfaces:**

- Consumes: the mapping table above.
- Produces: direct calls to the canonical collaborator method; the
  missing-collaborator error messages and their fallback behavior are preserved
  (e.g. `ERROR_DISCOVERY_MANAGER_MISSING_DISCOVER_DEVICES`, "Connection
  validator is missing check_existing_client/_check_existing_client" — keep the
  message text or update it and its tests together).

- [ ] **Step 1: capture the "before" evidence on `develop`**

```bash
$V/python -m pytest tests/ -q -k "ble" --timeout=300 > /tmp/ble-before.txt 2>&1; tail -3 /tmp/ble-before.txt
$V/python -m pytest meshtastic/tests -q -k "ble" --timeout=300 > /tmp/ble-before-mtjk.txt 2>&1; tail -3 /tmp/ble-before-mtjk.txt
$V/python bin/extract_api_surface.py meshtastic | jq -S . > /tmp/api-before.json
```

- [ ] **Step 2: replace each resolver call with a direct canonical call**, keeping
      the missing-collaborator error behavior (raise the same error type/message when
      the collaborator lacks the canonical method).
- [ ] **Step 3: delete the 7 alias methods and the 8 interface wrappers**; keep
      every INTERNAL_COMPAT alias on `BLEStateManager` and
      `BLEManagementCommandHandler`.
- [ ] **Step 4: verify**

```bash
$V/mypy meshtastic/ examples/ tests/ --strict --cache-dir=/tmp/mtjk-audit/mypy-cache
$V/pylint meshtastic examples/
$V/ruff check meshtastic/tests tests
$V/python bin/extract_api_surface.py meshtastic | jq -S . > /tmp/api-after.json
diff /tmp/api-before.json /tmp/api-after.json
```

Expected: gates clean; **the API surface is byte-identical** (the collapse is
internal).

- [ ] **Step 5: commit**

```bash
git add meshtastic/interfaces/ble/connection.py meshtastic/interfaces/ble/interface.py \
  meshtastic/interfaces/ble/receive_service.py
git commit -m "refactor(ble): call canonical collaborator methods directly"
```

### Task 15: migrate the test doubles

**Files:**

- Modify: the BLE test modules whose doubles implement the removed public names
  (discover with `rg -l "validate_connection_request|check_existing_client|create_client|connect_client|update_client_reference|safe_close_client|establish_connection|discover_devices|should_retry|get_delay|has_ever_connected_session|is_connection_closing|should_run_receive_loop|set_receive_wanted|handle_disconnect|start_receive_thread" tests meshtastic/tests`)

**Interfaces:**

- Consumes: the canonical names from Task 14.

- [ ] **Step 1: list the doubles**

```bash
rg -ln "validate_connection_request|check_existing_client|create_client|connect_client|update_client_reference|safe_close_client|establish_connection|discover_devices|should_retry|get_delay|has_ever_connected_session|is_connection_closing|should_run_receive_loop|set_receive_wanted|handle_disconnect|start_receive_thread" tests meshtastic/tests
```

- [ ] **Step 2: rename each double's method to the canonical name** — same
      behavior, no new assertions.
- [ ] **Step 3: verify**

```bash
$V/python -m pytest tests/ -q -k "ble" --timeout=300 | tail -3
$V/python -m pytest meshtastic/tests -q -k "ble" --timeout=300 | tail -3
```

Expected: the same pass/fail set as `/tmp/ble-before.txt` and
`/tmp/ble-before-mtjk.txt`, minus tests that only asserted the removed alias
names (delete those, do not rewrite them into new behavior).

- [ ] **Step 4: commit**

```bash
git add tests meshtastic/tests
git commit -m "test(ble): migrate doubles to canonical collaborator method names"
```

### Task 16: before/after compatibility and lifecycle evidence

**Files:**

- Test: `tests/test_ble_naming_compatibility.py` (existing), plus one new
  lifecycle evidence module if the existing suites do not already cover a row
  below.

**Interfaces:** none.

- [ ] **Step 1: run and record the compatibility suite before and after**

```bash
$V/python -m pytest tests/test_ble_naming_compatibility.py tests/test_ble_service_shims_retired.py \
  meshtastic/tests/test_import_compatibility.py -q
```

Expected: identical results before and after Task 14/15 — the 2.7.7 surface,
both facade export lists, the legacy Bleak imports, the retained underscore
entrypoints and the warning behavior are unchanged.

- [ ] **Step 2: run and record the lifecycle suites** covering discovery,
      connect and reconnect, notifications, management operations and shutdown, and
      compare against the "before" captures from Task 14 Step 1. Required modules
      (extend if a row is uncovered):
      `tests/test_ble_interface_discovery_compat.py`,
      `tests/test_ble_connection_discovery_client_targets.py`,
      `tests/test_ble_interface_connect_lifecycle.py`,
      `tests/test_ble_interface_connect_concurrency.py`,
      `tests/test_ble_reconnection_coverage.py`,
      `meshtastic/tests/test_ble_reconnection_coverage.py`,
      `tests/test_ble_notifications.py`,
      `tests/test_ble_interface_receive_runtime.py`,
      `tests/test_ble_interface_management_core.py`,
      `tests/test_ble_interface_trust_management.py`,
      `tests/test_ble_interface_shutdown_notifications.py`,
      `meshtastic/tests/test_ble_shutdown_runtime.py`.
- [ ] **Step 3: record the comparison** in the branch summary: per suite, the
      before/after counts and any test whose meaning changed.
- [ ] **Step 4: commit** any test additions with the branch.

### Task 17: real BLE smoke gate (hardware required)

**Files:** none in the repo; evidence is a run log.

- [ ] **Step 1: run the hardware BLE smoke lane** against a real device:

```bash
make smoke1                      # or the BLE-specific smoke target the maintainer prefers
```

- [ ] **Step 2: exercise, at minimum:** discovery of a real peripheral, connect,
      a forced reconnect, notification delivery, a management operation (pair/trust),
      and a clean shutdown.
- [ ] **Step 3: gate** — option C does **not** enter the 2.8.x handoff until this
      run is green. Static checks and the API baseline cannot verify these
      behaviors.

> This step cannot be executed by the agent (no BLE hardware). The branch can be
> prepared and all software gates run; the smoke gate stays open until the
> maintainer runs it.

---

## Deferred, skipped and open

**Deferred** (maintainer direction): blanket lint sweep (audit C2), assertion
sweeps (C5, C6), mechanical consistency sweeps (D2, D4, E1–E6), unused `slow`
marker (F5), architecture path prefix (F6), the 33 blind-except review queue
(D3). E1/D2/D4 also touch BLE files Task 14 will edit.

**Skipped**: the compatibility-inventory drift checker (new CI interface) and
the stale-branch deletion (audit G1).

**Open maintainer decisions** (no code change planned):

- the nine upstream-only public names in audit §5 (`util.support_info`,
  `supported_device.pico2`, `mesh_interface.WANT_CONFIG_RETRY_SECS`,
  `tcp_interface.GRACEFUL_CLOSE_TIMEOUT`, `test.testsRunning`,
  `slog.arrow.chunk_size`, `__main__.export_profile`,
  `__main__.set_missing_flags_false`, CLI flag `--import-config`) — adopt,
  alias, or leave absent;
- documenting that `Node.setFixedPosition` accepts `None` for all three
  arguments (an undocumented difference from pinned upstream);
- the individual status of each `INTERNAL_COMPAT` entry.
