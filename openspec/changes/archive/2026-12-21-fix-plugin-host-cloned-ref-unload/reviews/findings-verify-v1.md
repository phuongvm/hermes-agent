Verdict: APPROVED

# Phase 3 Independent Verification — `fix-plugin-host-cloned-ref-unload`

- **Change**: `fix-plugin-host-cloned-ref-unload`
- **Primary `OPENSPEC_ROOT`**: `O:/workspaces/oss/hermes-agent/openspec`
- **Verified Worktree**: `O:/workspaces/.worktrees/wt-fix-plugin-host-cloned-ref-unload` (branch `fix/plugin-host-cloned-ref-unload` @ `66aa4825a804896317c24d3fe2de7670c8f39c68`)
- **Primary Checkout Integrity**: `git -C O:/workspaces/oss/hermes-agent status --short` shows ONLY untracked `?? openspec/changes/fix-plugin-host-cloned-ref-unload/` (0 source/config mutations on `HEAD 34783c07872`).
- **Original-Commander-Objective**: Eliminate mid-turn `LookupError: plugin host object <N> was released` crashes on concurrent agent/cron turns when `plugins.auto_apply` or live plugin activation updates unrelated plugins in `plugins.isolation: host` mode.
- **Approved-Scope-Tier**: `ARCHITECTURE_OPENSPEC_TRACK_A`

---

## Independent Verification Proofs (All Re-Run Directly)

1. **New TDD Suite (Verbose, Unskipped)**:
   - Command: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider tests/hermes_cli/test_plugin_host_cloned_ref_unload.py tests/hermes_cli/test_plugin_auto_update_safety.py -v` (with `HERMES_GOVERNANCE_AUDIT_DISABLE=1` in `wt-fix-plugin-host-cloned-ref-unload`)
   - Result: **EXIT 0 — `15 passed in 5.46s`** (`7/7` in `test_plugin_host_cloned_ref_unload.py`, `8/8` in `test_plugin_auto_update_safety.py`; 0 skipped).
2. **Task 5.1 Full Regression Suite**:
   - Command: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider tests/hermes_cli/test_plugin_host_cloned_ref_unload.py tests/hermes_cli/test_plugin_host_return_types.py tests/hermes_cli/test_plugin_host.py tests/hermes_cli/test_plugin_auto_update_safety.py tests/hermes_cli/test_plugin_ownership_ledger.py tests/gateway/test_late_plugin_rewire.py tests/tui_gateway/test_plugins_manage_late_activation.py -q`
   - Result: **EXIT 0 — `80 passed, 4 skipped, 1 warning in 30.03s`** (the 4 skipped tests are pre-existing platform skips in `test_plugin_host.py`).
3. **Code Health, Boundary Lint & Git Hygiene**:
   - `python -B -E -m scripts.code_health`: **EXIT 0 — `9 files vs 34783c078720: 0 blocking, 0 advisory (4.0s)`**.
   - `python -B -E scripts/boundary_lint.py`: **EXIT 0**.
   - `git -C O:/workspaces/.worktrees/wt-fix-plugin-host-cloned-ref-unload diff origin/main..HEAD --check`: **EXIT 0**.
4. **OpenSpec & Proof Validators**:
   - `C:\nvm4w\nodejs\openspec.cmd validate fix-plugin-host-cloned-ref-unload --strict --json`: **EXIT 0 — `valid: true, issues: [], passed: 1, failed: 0`**.
   - `proof_validator.py --tasks .../tasks.md --mode enforce --json`: **EXIT 0 — `ok: true, tasks_checked: 0` (`7/7` tasks marked `[x]` with concrete `Proof:` and `Evidence:`)**.

---

## Axis 0 — Objective & Simplicity (YAGNI Fit)

**PASS.** Commit `66aa4825a804896317c24d3fe2de7670c8f39c68` touches strictly the 7 scoped production files (`agent/review_idle_queue.py`, `gateway/run.py`, `hermes_cli/plugin_host_child.py`, `hermes_cli/plugins.py`, `hermes_cli/plugins_activation.py`, `hermes_cli/plugins_context.py`, `hermes_cli/plugins_ledger.py`) and 2 test files (`tests/hermes_cli/test_plugin_auto_update_safety.py`, `tests/hermes_cli/test_plugin_host_cloned_ref_unload.py`). Zero `PROTOCOL_VERSION` bumps, zero new RPC verbs, zero new config keys, zero unrequested changes to `reload_plugins_verb` or `cron_quality_auditor.py`.

---

## Axis 1 — Standards & Code Quality

**PASS.**
- `scripts.code_health` reports `0 blocking, 0 advisory`; `gateway/run.py` has 0 net line growth (`4901` lines preserved).
- `PluginManager.reload_plugin` cleanly extracts `_matches_plugin_target`, `_resolve_reload_targets`, and `_reload_target_keys_scoped` with shallow nesting and explicit docstrings.
- All 3 non-blocking hardening notes from `reviews/findings-proposal-v1.md` were incorporated cleanly:
  1. `_resolve_reload_targets` extracts `dep.get("id")` from `dict` items in `requires_plugins` (with string fallback).
  2. `register_platform_handler` binds `factory_tuple` and `entry_tuple` locals and removes them by exact identity via `self._manager._remove_identity`, invoking `self._manager._publish_platform_factories()` when outside a sweep.
  3. `HERMES_SAFE_MODE` top-level guard runs inside `with self._discovery_lock` before checking `self._discovered`.
- Bonus clean hygiene: `_reset_after_unload_all` in `hermes_cli/plugins_ledger.py` clears `self._subscriptions` under `self._event_lock`.

---

## Axis 2 — Line-by-Line Spec & Design Fidelity

**PASS.** Every requirement and scenario in `specs/plugin-host-isolation/spec.md` and `design.md` is faithfully implemented and covered by executable tests:

1. **GC-Owned Cloned Provider Reference Survival (`hermes_cli/plugin_host_child.py`)**:
   - `_gc_owned_refs: set[int]` added on `HostRuntime`; `_remember` / `_describe_object` accept `gc_owned: bool = False`; `_encode_result` marks `_provider_base(obj)` returns with `gc_owned=True`.
   - `op_unload` preserves `_gc_owned_refs` and their `self.owners` entries while evicting non-GC-owned registration refs.
   - `op_release` pops `refs`/`owners` and discards from `_gc_owned_refs`; `op_shutdown` clears all three tables under `self._lock`.
   - Verified by both in-memory `HostRuntime` unit tests (`_EXECUTING_PLUGIN` attribution, `op_unload`, `op_release`, `op_shutdown`) and end-to-end subprocess host test (`load_and_go_live("other_plugin")`, explicit `discover_and_load(force=True)`, and proxy GC `weakref.finalize` -> `host._releases` flush).
2. **Targeted Single-Plugin Reload & Ledger Symmetry (`plugins.py`, `plugins_ledger.py`, `plugins_context.py`, `plugins_activation.py`)**:
   - `_go_live(name)` calls `manager.reload_plugin(name)`.
   - Untouched peer plugins retain module identity and do not trigger `on_unload`; `on_plugin_loaded` stays newcomer-only; `on_plugins_reloaded` fires for replaced/disabled/removed targets (including hosted plugins with `module=None`).
   - Platform handler factories and event-bus subscriptions are cleanly removed on targeted reload/disable without duplicates.
   - Uninitialized (`not self._discovered`) and reverse `requires_plugins` fallback delegate cleanly to `discover_and_load(force=...)`.
3. **Active-Turn Deferral (`agent/review_idle_queue.py`, `gateway/run.py`)**:
   - `ReviewIdleQueue.has_active_turns() -> bool` checks `self._live_turns > 0` under `self._lock`.
   - `_housekeeping_plugin_update_check()` skips `maybe_run_gateway_check` while `QUEUE.has_active_turns()` is `True`, keeping `last-run` unstamped so the next idle tick runs immediately.

---

## Findings

### BLOCKER
- None.

### NON-BLOCKING HARDENING
- None.
