# Audit remediation design — 2026-12-10 (revised)

**Spec status:** approved direction; revised after maintainer review.
**Plan:** `docs/plans/2026-12-10-audit-remediation.md`.
**Evidence:** `docs/audits/2026-12-10-mtjk-audit.md` (rechecked; corrections in §0,
pinned upstream comparison in §5).

## Intent and why

The audit found gaps between the compatibility inventory and its code markers,
unused internal helpers, overlapping BLE collaborator spellings, and stale
policy and CI labels.

## Goals

1. `docs/compatibility.md`, the `COMPAT_*` markers and the maintained public
   surface agree with each other and with the code.
2. The policy documents state one consistent rule set that matches the code, with
   `docs/compatibility.md` authoritative.
3. No member ships that has no caller, no export, no protocol, no dynamic
   dispatch and no documented contract.
4. setURL partial-failure logs say what failed (write or recovery), at which
   stage, after how many writes, and which exception type — without exposing
   channel keys or admin credentials.
5. Every change is verifiable by the repo's gates plus targeted tests; behavior
   claims that static checks cannot verify get a real-hardware gate.

## Non-goals

- Removing or renaming any mtjk feature, public name, documented alias, the
  2.7.7 BLE contract, either BLE facade export list, the legacy Bleak imports,
  the retained underscore entrypoints, or any `INTERNAL_COMPAT` entry.
- Changes to supported API and runtime behavior. The setURL diagnostics update
  operator-facing logs; the helper removals affect private internals.
- Blanket lint, typing and assertion sweeps (deferred).
- The 33 production blind-except sites (review queue; would collide with every
  branch).
- A compatibility-inventory drift checker (new CI interface — skipped for now).
- Stale-branch deletion (skipped for now).
- New product features, new CLI surface, new dependencies.

## Anti-goals

- A branch that cannot be reviewed on its own.
- A change whose only verification is "the gates still pass" when a targeted
  test could pin the behavior.
- Splitting one edit across multiple branches.
- Claiming BLE behavior is preserved on the strength of static checks alone.

## Constraints

- Python floor 3.11; PEP 604 unions; NumPy docstrings; public `camelCase`,
  internal `_snake_case` (`AGENTS.md`).
- `docs/compatibility.md` is the compatibility source of truth; markers are its
  grep-able implementation inventory; no new aliases without approval.
- Marker scope: mark maintained compatibility entrypoints, including runtime
  exports explicitly retained in the compatibility inventory.
- **BLE preservation:** the 2.7.7 compatibility contract, both facade export
  lists, legacy Bleak imports, documented method signatures and warning
  behavior, the explicitly retained underscore entrypoints, and every existing
  `INTERNAL_COMPAT` entry (until its status is decided individually).
- The BLE collaborator dual-name layer is **transitional** — documented as such,
  never as a standing policy exemption.
- Gates must stay green: `mypy meshtastic/ examples/ tests/ --strict`,
  `pylint meshtastic examples/`, `ruff check meshtastic/tests tests`.
- Branches off `develop`; local only; no push; no PR; single agent; targeted
  tests only; commit only the files a task names.

## Approaches considered

### Unreferenced, test-only and dual-name members

| Option                                                            | What it does                                                                                                                                                                                                                              | Trade-off                                                                                                                                                                         |
| ----------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **A. Document-only**                                              | Markers, inventory rows, policy text; keep every member.                                                                                                                                                                                  | Retains unused members.                                                                                                                                                           |
| **B. Document + prune deep-checked internals** (chosen, narrowed) | A, plus delete only members that clear a deep check: zero references, no `__all__` export, no `Protocol`/`ABC` declaration, no string-literal/dynamic dispatch, no documented contract, unreferenced on both stale branches — 14 members. | No feature, public name, documented alias or test-pinned seam disappears; each deletion has reference and contract checks; the dual-name layer stays, documented as transitional. |
| **C. Collapse the dual-name layer**                               | Resolve internal collaborator hooks by canonical name and migrate the affected test doubles.                                                                                                                                              | Cleanest design; largest diff; must preserve fallback and error behavior; **cannot be verified by static checks alone**.                                                          |

**Maintainer direction:** narrowed B for the cleanup; C as a **separate,
behavior-preserving refactor with its own review**, gated on before/after
compatibility and BLE lifecycle tests (discovery, connect and reconnect,
notifications, management operations, shutdown) **and a real BLE smoke run**
before merge.

### Branch decomposition

One branch per concern:

| Branch                                 | Owns                                                                                                                                                                                                                                                                                                                                                         |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `docs/audit-2026-12-10`                | `docs/audits/…`, `docs/specs/…`, `docs/plans/…`                                                                                                                                                                                                                                                                                                              |
| `fix/compat-inventory`                 | `docs/compatibility.md`, `AGENTS.md`, `docs/contributing.md`, marker lines across `__init__.py`, `__main__.py`, `version.py`, `node.py`, `cli/config_io.py`, `cli/configure_actions.py`, `interfaces/ble/{discovery,interface}.py`, `powermon/power_supply.py`, `tests/cli_test_utils.py`, plus `meshtastic/tunnel.py` and `meshtastic/tests/test_tunnel.py` |
| `docs/policy-and-ci-drift`             | `.github/copilot-instructions.md`, `.github/workflows/api-baseline.yml`, `docs/maintainers/runtime-state-ownership-audit.md`                                                                                                                                                                                                                                 |
| `fix/seturl-diagnostics`               | `meshtastic/node_runtime/seturl/coordinator.py` + its tests                                                                                                                                                                                                                                                                                                  |
| `chore/dead-code-prune`                | the 14 members' files, `meshtastic/__main__.py` (helpers and lint directives)                                                                                                                                                                                                                                                                                |
| `fix/test-hygiene`                     | `meshtastic/tests/test_ble_lifecycle.py`, `meshtastic/tests/test_ble_runner_coverage.py`                                                                                                                                                                                                                                                                     |
| `refactor/ble-canonical-collaborators` | `meshtastic/interfaces/ble/{connection,interface,receive_service}.py` + BLE test doubles                                                                                                                                                                                                                                                                     |

`fix/compat-inventory` and `chore/dead-code-prune` edit separate portions of `meshtastic/__main__.py` and BLE `interface.py`.
The prune and BLE refactor also edit separate portions of `receive_service.py`.
The branches merged cleanly in the combined review checkout.

### Verification strategy

- **Gates on every branch**: `mypy --strict`, `pylint meshtastic examples/`,
  `ruff check meshtastic/tests tests` — with a mypy cache dir that matches the
  environment (the repo cache can fabricate `import-not-found`).
- **Targeted tests** named per task; never the full suite.
- **Doc branches**: relative-link check plus the marker inventory grep.
- **Self-review per branch**: re-read the diff against the audit finding it
  claims to close; confirm no file outside the ownership table changed.
- **Option C additionally**: before/after API-surface equality, before/after BLE
  compatibility and lifecycle suite results, and a real-hardware BLE smoke run
  that the agent cannot perform.

## Decisions (maintainer-directed)

1. Narrowed **B** for the cleanup; **C** separate, behavior-preserving, own
   review, hardware-gated.
2. Marker scope as stated above; applied to the 21 undocumented production
   markers at 14 locations (7 public groups documented, 16 private/internal/test
   markers dropped).
3. The BLE dual-name layer is documented as transitional; **no standing policy
   exemption**.
4. Test-only seams and the `_set_hupcl_with_termios` no-op stay until their tests
   can exercise the same behavior through a real collaborator.
5. `.github/copilot-instructions.md` is corrected and shortened where it
   duplicates canonical guidance; `docs/compatibility.md` stays authoritative.
6. CI labels are fixed after the consumer check (no in-repo consumer; branch
   protection must move in the same change if it lists the old display name).
7. setURL diagnostics: failure kind, stage, counts and exception **type name**
   only — no `exc_info`, no `str(exc)`, no URL/PSK/admin key; the original
   exception and the existing re-raise are preserved.
8. Blanket lint, typing and assertion sweeps are deferred; the inventory checker
   and stale-branch deletion are skipped.
9. The comparison at `c02cc552` records missing names, a CLI flag and the
   `setFixedPosition` difference for separate compatibility decisions.

## What's left to the builder

Exact per-site actions, verification commands and commit boundaries are in the
plan. Open choices that do not change what ships: fixture details in new tests,
the wording of inventory rows, and the order of tasks inside a branch.
