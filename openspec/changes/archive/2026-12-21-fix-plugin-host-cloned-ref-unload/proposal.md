# Proposal: Fix Plugin Host Cloned-Ref Eviction on Unload & Blanket Auto-Update Reload

- **Change**: `fix-plugin-host-cloned-ref-unload`
- **Primary `OPENSPEC_ROOT`**: `O:/workspaces/oss/hermes-agent/openspec`
- **Exploration**: [explorations/2026-12-21-fix-plugin-host-cloned-ref-unload-exploration.md](explorations/2026-12-21-fix-plugin-host-cloned-ref-unload-exploration.md)
- **Original-Commander-Objective**: Eliminate mid-turn `LookupError: plugin host object <N> was released` crashes on concurrent agent/cron turns when `plugins.auto_apply` or live plugin activation updates unrelated plugins in `plugins.isolation: host` mode.
- **Approved-Scope-Tier**: `ARCHITECTURE_OPENSPEC_TRACK_A`

## Why

On `agent4070` (2026-12-20 ICT) and verified deterministically on live `oss/hermes-agent` `HEAD 34783c07872`, five concurrent catch-up cron turns cloned the hosted `ContextEngine` (`nerve`, `context.engine=jev`) into plugin-host object refs `99..103`. Seconds later, gateway housekeeping tick #1 ran `plugins.auto_apply` (`gateway/run.py:4028-4035, 4199`), updating two unrelated plugins (`hermes-mobile-app-connector` and `honcho`) while `nerve` remained pinned and untouched.

Each auto-update called `load_and_go_live(target.name)` (`hermes_cli/plugins_auto_update.py:114-115`), which executed a blanket `manager.discover_and_load(force=True)` (`hermes_cli/plugins_activation.py:294`) -> `self.unload()` (`hermes_cli/plugins.py:521-522`) -> `HostRuntime.op_unload` (`hermes_cli/plugin_host_child.py:664-667`). Because `HostRuntime` tracks per-agent cloned provider objects (returned by `_encode_result` for `ContextEngine.clone_for_agent()`, `agent/agent_init.py:1722`) in the same `self.refs`/`self.owners` table as plugin-registration-owned objects, `op_unload` popped all live cloned refs while parent proxies (`plugin_host.py:869, 900-965`) had `reload=None` and an unchanged host generation. Every active turn then crashed at `agent/turn_usage.py:205` and `agent/turn_api_error.py:131` with `LookupError: plugin host object <N> was released`.

## What Changes

1. **GC-Owned Cloned Ref Survival in `HostRuntime` (`hermes_cli/plugin_host_child.py`)**:
   - Distinguish GC-owned provider instances returned by hosted calls (`_encode_result` -> `_describe_object(..., gc_owned=True)`, such as `ContextEngine.clone_for_agent()`) from plugin-registration-scoped refs using an internal `_gc_owned_refs: set[int]`.
   - Preserve `_gc_owned_refs` (and their `owners` attribution) across `op_unload`; release them strictly when their parent proxy's `weakref.finalize` flushes `op_release` (or when `op_shutdown` tears down the host process).
2. **Targeted Single-Plugin Reload in `PluginManager` & `plugins_activation` (`hermes_cli/plugins.py`, `hermes_cli/plugins_ledger.py`, `hermes_cli/plugins_context.py`, `hermes_cli/plugins_activation.py`)**:
   - Add `PluginManager.reload_plugin(name: str)` to unload and re-gate/re-load only the named plugin when discovery has already run and no other loaded plugin declares `requires_plugins` on it (falling back cleanly to `discover_and_load(force=True)` otherwise).
   - Complete targeted-unload ledger symmetry by tracking `register_platform_handler` in the ownership ledger and cleaning `_subscriptions`, `_predeclared_modules`, and `_predeclared_tools` in `_unload_scoped(plugin)`.
   - Wire `plugins_activation._go_live(name)` to call `manager.reload_plugin(name)` instead of blanket `manager.discover_and_load(force=True)`.
3. **Active-Turn Deferral for Unattended Gateway Auto-Apply (`agent/review_idle_queue.py`, `gateway/run.py`)**:
   - Expose read-only `ReviewIdleQueue.has_active_turns() -> bool` backed by the existing `_live_turns` counter maintained in `agent/turn_facade.py:135, 283`.
   - Defer `gateway/run.py::_housekeeping_plugin_update_check` while `QUEUE.has_active_turns()` is True (leaving `last-run` unstamped so the check stays due for the next idle 60s housekeeping tick, matching `detect_code_skew()`).
4. **TDD Test Suite (`tests/hermes_cli/`, `tests/gateway/`)**:
   - Add automated tests proving cloned hosted `ContextEngine` survival across `op_unload` and `load_and_go_live("other-plugin")`, GC release cleanup via `op_release`, untouched peer preservation during targeted reload, and active-turn deferral of `_housekeeping_plugin_update_check`.

## Capabilities

### New Capabilities
- `plugin-host-isolation`: Governs isolated plugin-host object reference lifetimes (GC-owned cloned provider refs surviving `op_unload`), targeted single-plugin live reload without unloading unrelated plugins, and active-turn deferral for unattended gateway plugin auto-apply.

### Modified Capabilities
- None (no pre-existing canonical `plugin-host-isolation` spec exists under `O:/workspaces/oss/hermes-agent/openspec/specs/`).

## Impact

- **Modified Production Files** (Phase 2 in isolated worktree `O:/workspaces/.worktrees/wt-fix-plugin-host-cloned-ref-unload`):
  - `hermes_cli/plugin_host_child.py`
  - `hermes_cli/plugins.py`
  - `hermes_cli/plugins_ledger.py`
  - `hermes_cli/plugins_context.py`
  - `hermes_cli/plugins_activation.py`
  - `agent/review_idle_queue.py`
  - `gateway/run.py`
- **Modified / Added Test Files**:
  - `tests/hermes_cli/test_plugin_host_return_types.py` (or dedicated `tests/hermes_cli/test_plugin_host_cloned_ref_unload.py`)
  - `tests/hermes_cli/test_plugin_auto_update_safety.py`
- **Wire Protocol & Config Compatibility**: Zero changes to `PROTOCOL_VERSION`, zero new RPC verbs, zero new `config.yaml` keys, and zero behavioral changes to manual `hermes plugins update` or explicit `reload-plugins` control-socket commands.
- **Secondary Spec Cross-Check**: Consistent with `O:/workspaces/ai_agents/hermes-agent/openspec/specs/fleet-plugins-tools-mcp-rollout/spec.md` (`plugins.isolation: host` across non-Pi fleet nodes).

## Scope & Non-Goals

- **Non-Goals**:
  - Do NOT add auto-reclone fallback logic to `_ObjectSlot` (would silently discard accumulated per-turn token/compaction state).
  - Do NOT alter `gateway/run_plugin_rewire.py::reload_plugins_verb` explicit full `discover_plugins(force=True)` behavior (still protected from `LookupError` by Layer 1).
  - Do NOT modify `cron_quality_auditor.py` or cron fingerprinting (separate Track B task).
  - Do NOT introduce new background threads, timers, or persistent deferral marker files.
