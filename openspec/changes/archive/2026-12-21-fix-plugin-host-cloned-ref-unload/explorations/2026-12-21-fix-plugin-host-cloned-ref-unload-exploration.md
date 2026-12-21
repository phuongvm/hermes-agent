# Exploration: Fix Plugin Host Cloned-Ref Eviction on Unload & Blanket Auto-Update Reload

- **Change Slug**: `fix-plugin-host-cloned-ref-unload`
- **Primary `OPENSPEC_ROOT`**: `O:/workspaces/oss/hermes-agent/openspec` (Single Target Invariant — zero cross-root mirrors)
- **Secondary Spec Roots Cross-Checked (Read-Only)**:
  - `O:/workspaces/ai_agents/hermes-agent/openspec/specs/fleet-plugins-tools-mcp-rollout/spec.md` (confirms `plugins.isolation: host` on fleet nodes excluding edge Pis and pins `nerve` alongside auto-updating catalog plugins like `hermes-mobile-app-connector` and `honcho`)
- **Verified Live `oss/hermes-agent` HEAD**: `34783c07872` (`chore(sync): seal upstream candidate for isolated 8-gate evaluation`, v1.0.7 + v1.0.8 upstream sync sealed; 0 commits behind `origin/main`)
- **Date**: 2026-12-21
- **Inputs**: Swarm Board #9 (`researcher-2` Cluster 2 RCA) + direct live source inspection & empirical reproduction on `34783c07872`

---

## 1. Incident Summary & HEAD `34783c07872` Line Verification

On 2026-12-20 ICT (`agent4070`), after gateway boot at 17:31:04, five concurrent catch-up cron turns cloned the hosted `context.engine=jev` (`nerve`) provider into plugin-host object refs `99..103`. At ~17:33:16–21, housekeeping tick #1 ran `plugins.auto_apply`, updating unrelated plugins (`hermes-mobile-app-connector`, `honcho`) while `nerve` remained untouched (`pinned`). Each update invoked `load_and_go_live(target.name)`, which ran a blanket `discover_and_load(force=True)` -> `self.unload()` -> `op_unload({"plugin_key": "nerve"})`, popping refs `99..103` mid-turn and crashing all five concurrent cron turns with `LookupError: plugin host object <N> was released`.

### Exact Line Verification Matrix on HEAD `34783c07872` (vs. Board #9 Pre-Sync Citations)

| File | Symbol / Role | Board #9 Citation | Verified on HEAD `34783c07872` | Drift from v1.0.7/v1.0.8 Sync? |
|---|---|---|---|---|
| `gateway/run.py` | `_housekeeping_plugin_update_check` & chore registration | `L4060, 4231` | `L4028-4035` (`_housekeeping_plugin_update_check`), `L4199` (chore registration in `_start_gateway_housekeeping`) | **Shifted** (-32 lines after upstream sync) |
| `hermes_cli/plugins_cadence.py` | `maybe_run_gateway_check` -> `run_scheduled_check` -> `_auto_apply` | (implicit) | `L172-255, L389-390, L406-455` | Confirmed live |
| `hermes_cli/plugins_auto_update.py` | `apply_unattended` calling `load_and_go_live(target.name)` | `L115` | `L114-115` (exact) | Unchanged |
| `hermes_cli/plugins_activation.py` | `_go_live(name)` calling `manager.discover_and_load(force=True)` | `L294` | `L279-325` (`L294` exact) | Unchanged |
| `hermes_cli/plugins.py` | `discover_and_load(force=True)` calling blanket `self.unload()` | `L521-522` | `L494-575` (`L521-522` exact) | Unchanged |
| `hermes_cli/plugins_ledger.py` | `unload()` / `_unload_scoped()` disposing all `_registration_order` | `L287-305` | `L277-309` (`L287-305` exact) | Unchanged |
| `hermes_cli/plugin_host.py` | `ctx.on_unload(partial(self._unload, plugin_key))`, `_unload`, `_resolve_ref`, `_object_proxy`, `_ObjectSlot` | `L491, 640-652, 869` | `L491`, `L640-654`, `L862-878` (`L869` exact), `L900-965` (`_ObjectSlot` GC finalizer at `L954`) | Unchanged |
| `hermes_cli/plugin_host_child.py` | `_encode_result` (`_provider_base`), `op_obj_invoke`, `op_obj_getattr`, `op_release`, `op_unload` | `L612, 626, 664-667` | `L243-282`, `L341-347`, `L608-636` (`L612, 626` exact), `L656-672` (`L664-667` exact) | Unchanged |
| `agent/agent_init.py` | `_select_context_engine` calling `_candidate.clone_for_agent()` | `L1722` | `L1710-1733` (`L1722` exact) | Unchanged |
| `agent/turn_usage.py` | `compressor.update_from_response(usage_dict)` | `L205` | `L205` (exact) | Unchanged |
| `agent/turn_api_error.py` | `getattr(_compressor, "context_length", 200000)` | `L131` | `L130-131` (exact) | Unchanged |
| `agent/turn_facade.py` | `_review_queue.note_turn_started()` / `note_turn_finished()` | (new seam) | `L135`, `L283` | Verified active-turn tracking seam |
| `agent/review_idle_queue.py` | `ReviewIdleQueue._live_turns` + `quiet_period()` | (new seam) | `L74-141` | Verified lock-guarded live-turn counter |

---

## 2. Empirical Root-Cause Reproduction on HEAD `34783c07872`

### Baseline Hosted ContextEngine Test
Command:
```powershell
O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider O:/workspaces/oss/hermes-agent/tests/hermes_cli/test_plugin_host_return_types.py -q
```
Output: `3 passed in 3.41s`.

### Deterministic Failure Probe (`< 2s`, Read-Only Temporary Home)
Executed an inline probe loading two hosted plugins (`nerve_ce` registering a `ContextEngine` and `other_plugin`), cloning `mgr._context_engine.clone_for_agent()`, calling `load_and_go_live("other_plugin")`, and invoking both `clone.update_from_response(...)` (`turn_usage.py:205`) and `getattr(clone, "context_length")` (`turn_api_error.py:131`):

```text
BEFORE_RELOAD_OK: 111 context_length: 200000
AFTER_RELOAD_ERROR: LookupError plugin host object 2 was released
GETATTR_ERROR: LookupError plugin host object 2 was released
```

**Proven Mechanism**:
1. `HostRuntime._encode_result` (`plugin_host_child.py:341-347`) registers returned provider objects (such as `ContextEngine.clone_for_agent()`) into the same `self.refs` / `self.owners` table (`_remember`, `L243-248`) as plugin-registration-scoped objects.
2. Parent-side proxies returned by `_resolve_result_ref` -> `_resolve_ref` (`plugin_host.py:869, 900-955`) carry `reload=None` and a GC finalizer `weakref.finalize(proxy, self._host._release, self.generation, self.ref)` (`L954`).
3. `plugins_activation._go_live(name)` (`L294`) calls blanket `manager.discover_and_load(force=True)`, which calls `self.unload()` (`plugins.py:522`), unloading EVERY plugin in the profile — including untouched `nerve`.
4. `HostRuntime.op_unload` (`plugin_host_child.py:664-667`) deletes every ref matching `owner == plugin_key`, destroying live per-agent cloned objects whose host generation did not change and whose proxies cannot reload.
5. Simultaneously, `gateway/run.py::_housekeeping_plugin_update_check` (`L4028-4035`) runs unattended `plugins.auto_apply` even while cron/chat turns are actively in flight (`ReviewIdleQueue._live_turns > 0`).

---

## 3. End-to-End Failure Architecture & Remediation Flow

```mermaid
sequenceDiagram
    participant Cron as "Concurrent Agent Turn (turn_facade.py)"
    participant HK as "Gateway Housekeeping (gateway/run.py)"
    participant Act as "plugins_activation._go_live"
    participant Mgr as "PluginManager (plugins.py)"
    participant Child as "HostRuntime (plugin_host_child.py)"

    Cron->>Child: clone_for_agent() via op_obj_invoke
    Child-->>Cron: ref #99 (BEFORE: plugin-owned / AFTER: gc_owned)

    Note over HK: BEFORE (Broken)
    HK->>Act: auto_apply("honcho") mid-turn
    Act->>Mgr: discover_and_load(force=True)
    Mgr->>Child: op_unload("nerve") + op_unload("honcho")
    Child--xCron: pops ref #99 -> LookupError: object 99 was released

    Note over HK: AFTER (3-Layer Defense-in-Depth)
    HK->>HK: Layer 2B: QUEUE.has_active_turns() -> defer tick (stays due)
    Act->>Mgr: Layer 2A: reload_plugin("honcho") (nerve untouched)
    Mgr->>Child: op_unload("honcho") only
    Child->>Child: Layer 1: op_unload skips _gc_owned_refs; GC op_release frees ref #99
```

---

## 4. Deep-Module & Seam Evaluation (`codebase-design`)

### Seam 1: `HostRuntime` Reference Ownership (`hermes_cli/plugin_host_child.py`)
- **Module**: `HostRuntime` in `hermes_cli/plugin_host_child.py`.
- **Interface**: Unchanged wire protocol (`unload`, `release`, `obj_invoke`, `obj_getattr`, `obj_setattr`, `shutdown`). Callers across the pipe see stronger lifetime semantics with zero new RPC methods.
- **Implementation Depth**: Track `self._gc_owned_refs: set[int]`. Mark refs created inside `_encode_result` for `_provider_base(obj)` (`_describe_object(..., gc_owned=True)`) as GC-owned. `op_unload` evicts only `owner == plugin_key and ref not in self._gc_owned_refs` (preserving `self.owners[ref]` so `_EXECUTING_PLUGIN` attribution and nested `_encode_result` calls keep working). `op_release` pops from `self.refs`, `self.owners`, and `self._gc_owned_refs`. `op_shutdown` clears all three tables.
- **Deletion Test**: Removing `_gc_owned_refs` forces every caller of `ContextEngine` / hosted providers (and every reload path) to defensively catch `LookupError` or re-clone mid-turn (losing per-turn compression budget state). Keeping it inside `HostRuntime` fixes the lifetime invariant in one place for every reload caller (including manual `discover_and_load(force=True)` and reloading the context-engine plugin itself).
- **Rejected Alternative**: Making `_ObjectSlot` re-clone on `LookupError`. Rejected because a fresh `clone_for_agent()` loses accumulated per-turn `last_prompt_tokens` / compression budget state, fails if the plugin is disabled mid-turn, and leaks `LookupError` recovery across the proxy wire layer.

### Seam 2: `PluginManager.reload_plugin(name)` (`hermes_cli/plugins.py`, `plugins_ledger.py`, `plugins_context.py`, `plugins_activation.py`)
- **Module**: `PluginManager.reload_plugin(name: str) -> None` consumed by `plugins_activation._go_live(name)`.
- **Targeted Unload Gaps Discovered on HEAD `34783c07872`**:
  1. `PluginContext.register_platform_handler` (`plugins_context.py:776-783`) appended to `_platform_handler_factories` and `_platform_handler_factory_entries` without registering a ledger inverse — meaning targeted `_unload_scoped(key)` would leave duplicate handlers on `load_and_go_live` (violating `tests/gateway/test_late_plugin_rewire.py:457`). Fix: track a ledger inverse in `register_platform_handler` removing the exact registered tuple and republishing `_publish_platform_factories()`.
  2. `PluginLedgerMixin._unload_scoped(plugin)` (`plugins_ledger.py:306-309`) did not call `self._remove_plugin_subscriptions(key)` (`plugins_dispatch.py:535` explicit `TODO(#64229)`) or clear `_predeclared_modules`/`_predeclared_tools` for `key`. Fix: perform both during targeted unload.
- **Fallback Safety**: `reload_plugin(name)` falls back cleanly to `discover_and_load(force=True)` ONLY when `not self._discovered` or when another currently loaded plugin declares `requires_plugins` referencing any matched target key/name. Otherwise it unloads and re-gates/re-loads ONLY the matched target key(s), updates `self.tree_signature`, refreshes `secret_sources` / `dashboard_auth` / `providers` when applicable, and fires `on_plugin_loaded` (newcomers) and `on_plugins_reloaded` (replaced/removed targets) outside `_discovery_lock`.
- **Leverage & Locality**: Eliminates unnecessary teardown/re-import of all unrelated plugins across auto-apply, CLI install/enable/disable, and Desktop/dashboard plugin activation, while preserving `test_load_and_go_live_rewires_live_adapter_without_new_plugins`, `test_plugins_manage_late_activation`, and `test_nerve_plugin_unload`.

### Seam 3: Active-Turn Deferral Gate (`agent/review_idle_queue.py`, `gateway/run.py`)
- **Module**: `ReviewIdleQueue.has_active_turns() -> bool` consumed by `gateway/run.py::_housekeeping_plugin_update_check`.
- **Why Here (and Not New Scheduler State)**: `turn_facade.py:135, 283` already wraps every agent turn (chat, cron, subagent) with `note_turn_started()` / `note_turn_finished()` inside `try`/`finally`. `gateway/run.py:4028-4035` already skips `maybe_run_gateway_check` (leaving `last-run` unstamped so the check remains due for the next 60s housekeeping tick) when `detect_code_skew() is not None`. Adding `or QUEUE.has_active_turns()` reuses the exact same due-retention invariant with zero new locks, threads, or config keys.
- **Manual Updates Unaffected**: Manual `hermes plugins update`, Desktop update actions, and control-socket reloads do not pass through `_housekeeping_plugin_update_check`, so operator-initiated actions remain immediate while protected by Layers 1 & 2A.

---

## 5. Scope & YAGNI Boundary

- **In Scope**:
  1. `hermes_cli/plugin_host_child.py`: GC-owned ref survival across `op_unload`, release in `op_release`, cleanup in `op_shutdown`.
  2. `hermes_cli/plugins.py`, `hermes_cli/plugins_ledger.py`, `hermes_cli/plugins_context.py`, `hermes_cli/plugins_activation.py`: `PluginManager.reload_plugin(name)` + targeted-unload ledger completeness + `_go_live(name)` wiring.
  3. `agent/review_idle_queue.py`, `gateway/run.py`: `has_active_turns()` + active-turn deferral in `_housekeeping_plugin_update_check`.
  4. Unit & integration tests (TDD) covering all three layers.
- **Explicitly Out of Scope (No Scope Drift)**:
  - No wire protocol version bumps (`PROTOCOL_VERSION`) or new RPC verbs.
  - No changes to `cron_quality_auditor.py` (tracked separately in Track B).
  - No changes to `gateway/run_plugin_rewire.py::reload_plugins_verb` explicit full `reload-plugins` semantics (protected by Layer 1).
  - No new `config.yaml` keys or background daemon threads.
