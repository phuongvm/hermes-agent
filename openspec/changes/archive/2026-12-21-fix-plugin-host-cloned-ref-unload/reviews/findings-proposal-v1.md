Verdict: APPROVED

# Stage 1C Independent Proposal Review — `fix-plugin-host-cloned-ref-unload`

- **Change**: `fix-plugin-host-cloned-ref-unload`
- **Primary `OPENSPEC_ROOT`**: `O:/workspaces/oss/hermes-agent/openspec`
- **Inspected Repo `HEAD`**: `34783c078720da2b314ea40f7e454b606c8d3e4e` (clean except untracked `openspec/changes/fix-plugin-host-cloned-ref-unload/`)
- **Original-Commander-Objective**: Fix `LookupError: plugin host object <N> was released` crashing concurrent cron turns when `plugins.auto_apply` reloads an unrelated plugin mid-turn (Cluster 2 from Cron Audit 2026-12-21).
- **Approved-Scope-Tier**: `ARCHITECTURE_OPENSPEC_TRACK_A`
- **Review Scope**: Independent verification of `explorations/2026-12-21-fix-plugin-host-cloned-ref-unload-exploration.md`, `proposal.md`, `specs/plugin-host-isolation/spec.md`, `design.md`, `tasks.md`, and live `O:/workspaces/oss/hermes-agent` source code.

---

## Validation Proof (Re-Run Independently)

1. `C:\nvm4w\nodejs\openspec.cmd validate fix-plugin-host-cloned-ref-unload --strict --json` (in `O:/workspaces/oss/hermes-agent`) -> **EXIT 0**:
   - `id`: `fix-plugin-host-cloned-ref-unload`, `valid: true`, `issues: []`, `passed: 1`, `failed: 0`.
2. `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E O:/workspaces/.agents/plugins/hermes-governance/core/proof_validator.py --tasks O:/workspaces/oss/hermes-agent/openspec/changes/fix-plugin-host-cloned-ref-unload/tasks.md --mode enforce --json` -> **EXIT 0**:
   - `{"ok": true, "mode": "enforce", "tasks_checked": 7, "findings": []}`.

---

## Axis 0 — Objective & Simplicity (YAGNI Fit)

**PASS.** The 3-layer design is strictly proportional to the verified root cause (`Cluster 2`) with zero unrequested scope drift:

- **Layer 1 (`_gc_owned_refs` in `HostRuntime`)**: Directly resolves the lifetime ownership bug in `hermes_cli/plugin_host_child.py` where GC-owned per-agent cloned provider instances (`_encode_result` -> `_provider_base`) were evicted alongside plugin-registration refs during `op_unload`. Zero wire protocol changes (`PROTOCOL_VERSION` unchanged, no new RPC verbs).
- **Layer 2A (`PluginManager.reload_plugin(name)` + ledger symmetry + `_go_live(name)`)**: Directly eliminates the blanket `discover_and_load(force=True)` teardown in `hermes_cli/plugins_activation.py:294` when updating/activating a single named plugin, closing two real targeted-unload gaps (`register_platform_handler` and `_remove_plugin_subscriptions` / `_predeclared_*`) verified in live code.
- **Layer 2B (`ReviewIdleQueue.has_active_turns()` + `_housekeeping_plugin_update_check`)**: Reuses the existing `_live_turns` counter maintained by `agent/turn_facade.py:135, 283` with zero new locks, background threads, or `config.yaml` keys.
- **Non-Goals Respected**: Explicitly excludes `_ObjectSlot` auto-reclone (which would discard accumulated per-turn compression state), leaves `gateway/run_plugin_rewire.py::reload_plugins_verb` explicit full reload behavior intact, and leaves `cron_quality_auditor.py` to Track B.

---

## Axis 1 — Governance, Executability & Live Code Grounding

**PASS.** All file paths, line citations, symbols, and validator gates match live `O:/workspaces/oss/hermes-agent` (`HEAD 34783c07872`):

- **Line Citations Verified**:
  - `gateway/run.py:4028-4035` (`_housekeeping_plugin_update_check`) and `4199` (housekeeping chore registration).
  - `hermes_cli/plugins_auto_update.py:114-115` (`load_and_go_live(target.name)`).
  - `hermes_cli/plugins_activation.py:279-325` (`_go_live(name)`, blanket `discover_and_load(force=True)` at `L294`).
  - `hermes_cli/plugins.py:494-575` (`discover_and_load`, blanket `self.unload()` at `L522`), `686-748` (`_discover_and_load_inner`, `_gate_manifest`).
  - `hermes_cli/plugins_ledger.py:277-315` (`unload`, `_unload_scoped`, `_unload_target_keys`), `317-364` (`_reset_after_unload_all`).
  - `hermes_cli/plugins_context.py:776-783` (`register_platform_handler` currently lacks a ledger inverse).
  - `hermes_cli/plugins_dispatch.py:535-553` (`_remove_plugin_subscriptions` with explicit `TODO(#64229)` at `L539-541`).
  - `hermes_cli/plugin_host.py:491, 640-654, 862-878, 900-965` (`_resolve_result_ref`, `_object_proxy`, `_ObjectSlot` GC finalizer at `L954`).
  - `hermes_cli/plugin_host_child.py:243-282, 341-347, 608-636, 656-688` (`_remember`, `_describe_object`, `_encode_result`, `op_obj_invoke`, `op_obj_getattr`, `op_release`, `op_unload`, `op_shutdown`).
  - `agent/agent_init.py:1722` (`_candidate.clone_for_agent()`), `agent/turn_usage.py:205`, `agent/turn_api_error.py:131`.
  - `agent/turn_facade.py:135, 283` and `agent/review_idle_queue.py:74-141` (`_live_turns` under `self._lock`).
- **Worktree & Test Executability**: `tasks.md` isolates all Phase 2 edits and test runs inside `O:/workspaces/.worktrees/wt-fix-plugin-host-cloned-ref-unload` (§9 `AGENTS.md`), with 7 executable `Proof:` commands using `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider`.
- **Spec Schema Compliance**: `specs/plugin-host-isolation/spec.md` includes `## Purpose` (>50 chars), `## ADDED Requirements`, 3 `### Requirement:` headings with uppercase `MUST`/`SHALL`, and 10 `#### Scenario:` blocks using `- **WHEN**` / `- **THEN**`.

---

## Axis 2 — Spec Fidelity & Semantic Security/Ordering Checklist

**PASS.** Verified across all 3 requirements / 10 scenarios and the 4-item semantic checklist:

1. **GC-Owned vs. Plugin-Registration Reference Boundary**:
   - `_encode_result` (`plugin_host_child.py:341-347`) marks `_provider_base(obj)` returns with `gc_owned=True`, while `ref_for(..., allow_objects=True)` (`L258-259`) and `op_load_instance` (`L471`) keep `gc_owned=False` so tool/hook callbacks and shared provider singletons still evict on `op_unload`.
   - `op_unload` preserves `self.owners[ref]` for surviving `_gc_owned_refs` so `handle()` `_EXECUTING_PLUGIN` attribution (`L327`) and nested `_encode_result` calls (`L620, L629`) remain accurate.
   - Parent-side `_resolve_result_ref` (`plugin_host.py:875-877`) already queues `_release` when `base is None`, and `_ObjectSlot` (`L954`) queues `_release` on proxy GC, ensuring `op_release` and `op_shutdown` clean up `refs`, `owners`, and `_gc_owned_refs` without leaks.
2. **Targeted Reload Ordering & Dependency Fallback**:
   - `PluginManager.reload_plugin(name)` executes under `with self._discovery_lock, _plugin_home_scope(self.owner_home):`, delegates cleanly to `discover_and_load(force=False)` when `not self._discovered`, and delegates to `discover_and_load(force=True)` when any other loaded plugin declares `requires_plugins` referencing any matched target.
   - Notification semantics preserve `on_plugin_loaded` (newcomers only) and `on_plugins_reloaded` (including hosted plugins whose `module` is `None` when `k in target_keys`, plus disabled/removed targets), firing outside `self._discovery_lock`.
   - `providers.refresh_bound_home()`, `_refresh_secret_sources_after_discovery()`, and `_reconcile_dashboard_auth_after_secret_refresh()` remain scoped to targets touching `model-provider` or `secret_source`.
3. **Targeted Unload Ledger & Dispatch Symmetry**:
   - `register_platform_handler` ledger inverse + `_unload_scoped` cleanup (`_remove_plugin_subscriptions`, `_predeclared_modules`, `_predeclared_tools`, `_publish_platform_factories`) closes duplicate-adapter and stale-subscription risks when `_go_live` switches from `discover_and_load(force=True)` to `reload_plugin(name)`.
   - Also aligns cleanly with `tests/gateway/test_late_plugin_rewire.py:457-497` (`test_load_and_go_live_rewires_live_adapter_without_new_plugins`).
4. **Active-Turn Deferral & Manual Bypass Safety**:
   - `QUEUE.has_active_turns()` reads `_live_turns > 0` under `self._lock`, and `gateway/run.py::_housekeeping_plugin_update_check` leaves `last-run` unstamped when deferring, mirroring `detect_code_skew()` (`test_a_gateway_whose_checkout_moved_waits_for_its_restart`).
   - Manual `hermes plugins update`, Desktop/dashboard updates, and `reload-plugins` bypass `_housekeeping_plugin_update_check` and remain immediate while protected by Layers 1 and 2A.

---

## Findings

### BLOCKER
- None.

### NON-BLOCKING HARDENING (Implementation Notes for Phase 2 `@coder`)
1. **`requires_plugins` dict shape (`hermes_cli/plugins_manifest.py:255, 401`)**: `loaded.manifest.requires_plugins` stores `list[dict[str, Any]]` (`{"id": ..., "version_range": ...}`), not bare strings. In `PluginManager.reload_plugin`, extract `dep.get("id")` when checking reverse dependencies (mirroring `resolve_plugin_load_order`).
2. **`register_platform_handler` identity capture (`hermes_cli/plugins_context.py:776-783`, `plugins_ledger.py:174-180`)**: `_remove_identity` removes by object identity (`is`). Bind the exact `(factory, self.manifest.name)` and `(factory, self.manifest.name, owner_mod)` tuple instances in local variables before appending and capturing them in the `release` closure, and read `self._manager._in_discovery_sweep` / call `self._manager._publish_platform_factories()` inside `PluginContext`.
3. **`HERMES_SAFE_MODE` top-level guard (`hermes_cli/plugins.py:523-526`)**: In `reload_plugin`, apply the `HERMES_SAFE_MODE` guard before performing any targeted unload/reload so safe-mode processes never load plugins even if `_discovered` is already `True`.
