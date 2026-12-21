# Design: Fix Plugin Host Cloned-Ref Eviction on Unload & Blanket Auto-Update Reload

- **Change**: `fix-plugin-host-cloned-ref-unload`
- **Verified Live `oss/hermes-agent` HEAD**: `34783c07872`
- **Exploration Reference**: [explorations/2026-12-21-fix-plugin-host-cloned-ref-unload-exploration.md](explorations/2026-12-21-fix-plugin-host-cloned-ref-unload-exploration.md)

## Context

In `plugins.isolation: host` mode, third-party plugins execute in a per-profile subprocess (`hermes_cli/plugin_host_child.py`) bridged by `PluginHost` (`hermes_cli/plugin_host.py`). When an `AIAgent` initializes with a plugin-provided `ContextEngine` (`agent/agent_init.py:1722`), it calls `_candidate.clone_for_agent()` on the shared hosted singleton proxy. That call returns a fresh `ContextEngine` instance encoded by `HostRuntime._encode_result` (`plugin_host_child.py:341-347`) and wrapped on the parent side in an `_ObjectSlot(self, ref, reload=None)` (`plugin_host.py:869, 900-965`) with a GC finalizer `weakref.finalize(proxy, self._host._release, self.generation, self.ref)` (`L954`).

During unattended `plugins.auto_apply` on gateway housekeeping tick #1 (`gateway/run.py:4028-4035, 4199`), updating any unrelated plugin triggers `plugins_auto_update.apply_unattended` (`L115`) -> `plugins_activation.load_and_go_live(target.name)` (`L294`) -> `PluginManager.discover_and_load(force=True)` (`plugins.py:521-522`) -> blanket `self.unload()` (`plugins_ledger.py:287-305`) -> `HostRuntime.op_unload` (`plugin_host_child.py:664-667`). Three compounding defects caused five concurrent cron turns to crash mid-flight with `LookupError: plugin host object <N> was released`:

1. **Flat Ref Ownership in `HostRuntime`**: `op_unload` evicts every ref whose `owners[ref] == plugin_key`, including GC-owned per-agent cloned provider objects whose parent proxies cannot reload (`reload=None`, unchanged host generation).
2. **Blanket Reload in `_go_live(name)`**: `_go_live(name)` already receives the single changed plugin name, yet invokes `manager.discover_and_load(force=True)`, tearing down and re-importing every healthy plugin in the profile.
3. **Mid-Turn Unattended Auto-Apply**: `gateway/run.py::_housekeeping_plugin_update_check` checks `detect_code_skew()` but does not check whether live agent/cron turns are currently running (`ReviewIdleQueue._live_turns > 0`).

## Goals / Non-Goals

### Goals
- Guarantee cloned hosted provider objects (`_encode_result` -> `_provider_base(obj)`) survive `HostRuntime.op_unload` and are reclaimed cleanly via `op_release` (GC finalizer) or `op_shutdown`.
- Replace blanket `discover_and_load(force=True)` in `plugins_activation._go_live(name)` with a targeted `PluginManager.reload_plugin(name)` that leaves unrelated plugins untouched while preserving full ledger cleanup and listener semantics (`on_plugin_loaded`, `on_plugins_reloaded`).
- Defer unattended gateway housekeeping plugin update checks while any turn is active (`ReviewIdleQueue.has_active_turns()`), keeping `last-run` unstamped so the next idle tick runs immediately.
- Zero wire protocol changes (`PROTOCOL_VERSION`), zero new `config.yaml` keys, and zero scope drift.

### Non-Goals
- Re-cloning on `LookupError` inside `_ObjectSlot` (would silently discard per-turn token/compression state and leak error recovery across the wire boundary).
- Changing explicit full `reload-plugins` control-socket semantics (`gateway/run_plugin_rewire.py:154`), which remain protected from `LookupError` by Layer 1.
- Adding new background deferral threads, persistent retry queues, or changing `cron_quality_auditor.py`.

## Deep-Module Architecture

```mermaid
flowchart TD
    HK["gateway/run.py::_housekeeping_plugin_update_check()"] -->|Layer 2B: guard| Q["agent/review_idle_queue.py::QUEUE.has_active_turns()"]
    HK -->|idle only| AU["hermes_cli/plugins_auto_update.py::apply_unattended(name)"]
    AU --> GL["hermes_cli/plugins_activation.py::_go_live(name)"]
    GL -->|Layer 2A: targeted| RP["hermes_cli/plugins.py::PluginManager.reload_plugin(name)"]
    RP -->|ledger cleanup + unload target only| UL["hermes_cli/plugins_ledger.py::_unload_scoped(key)"]
    UL -->|target plugin_key only| PH["hermes_cli/plugin_host.py::PluginHost._unload(plugin_key)"]
    PH -->|RPC unload| HC["hermes_cli/plugin_host_child.py::HostRuntime.op_unload()"]
    HC -->|Layer 1: skip _gc_owned_refs| REFS["HostRuntime.refs / owners / _gc_owned_refs"]
    PROXY["Parent _ObjectSlot weakref.finalize"] -->|GC RPC release| REL["HostRuntime.op_release()"]
    REL --> REFS
```

### Module 1: `HostRuntime` Reference Lifetime Seam (`hermes_cli/plugin_host_child.py`)
- **Seam & Interface**: Existing RPC surface (`unload`, `release`, `obj_invoke`, `obj_getattr`, `obj_setattr`, `shutdown`) — zero protocol or signature changes for callers.
- **Implementation**:
  - In `HostRuntime.__init__` (`L225-229`), add `self._gc_owned_refs: set[int] = set()`.
  - Extend private helpers `_remember(self, plugin_key: str, value: Any, *, gc_owned: bool = False) -> int` (`L243`) and `_describe_object(self, plugin_key: str, obj: Any, *, gc_owned: bool = False) -> dict` (`L262`): when `gc_owned=True`, record `self._gc_owned_refs.add(ref)` under `self._lock`.
  - In `_encode_result(self, plugin_key: str, value: Any)` (`L341-347`), call `self._describe_object(plugin_key, obj, gc_owned=True)` when `_provider_base(obj) is not None`.
  - Plugin registration calls (`_send_call` -> `ref_for(..., allow_objects=True)` at `L258-259`) continue passing `gc_owned=False` (default), so registered tools, hooks, and shared provider singletons still evict on `op_unload`.
  - In `op_unload(self, params)` (`L664-667`):
    ```python
    with self._lock:
        for ref in [r for r, owner in self.owners.items()
                    if owner == plugin_key and r not in self._gc_owned_refs]:
            self.refs.pop(ref, None)
            self.owners.pop(ref, None)
    ```
    Preserving `self.owners[ref]` for surviving GC-owned refs keeps `handle()` `_EXECUTING_PLUGIN` attribution (`L327`) and nested `_encode_result` calls (`L620, L629`) intact.
  - In `op_release(self, params)` (`L631-636`): pop `int(ref)` from `self.refs`, `self.owners`, and `self._gc_owned_refs.discard(int(ref))` under `self._lock`.
  - In `op_shutdown(self, _params)` (`L684-688`): after unloading callbacks and closing ASGI clients, clear `self.refs`, `self.owners`, and `self._gc_owned_refs` under `self._lock`.
- **Deletion Test**: Deleting `_gc_owned_refs` forces every caller of hosted providers to catch `LookupError` or re-clone mid-turn (corrupting compression state). Keeping lifetime isolation inside `HostRuntime` protects every reload path (`reload_plugin`, `discover_and_load(force=True)`, CLI/control-socket reloads, and reloading the context-engine plugin itself).

### Module 2: Targeted Single-Plugin Reload Seam (`hermes_cli/plugins.py`, `plugins_ledger.py`, `plugins_context.py`, `plugins_activation.py`)
- **Seam & Interface**: `PluginManager.reload_plugin(self, name: str) -> None` invoked by `plugins_activation._go_live(name)` (`L294`).
- **Targeted Unload Ledger Completeness**:
  1. `hermes_cli/plugins_context.py::register_platform_handler` (`L776-783`): track the appended `(factory, manifest.name)` and `(factory, manifest.name, owner_mod)` entries via `self._track("platform_handler", key, release)` where `release` removes the exact tuples by identity (`_remove_identity`), drops empty platform keys, and calls `self._publish_platform_factories()` when `not getattr(self, "_in_discovery_sweep", False)`. Return value of `register_platform_handler` remains `None`.
  2. `hermes_cli/plugins_ledger.py::_unload_scoped` (`L306-309`): on targeted unload (`not unload_all`), for each `key in target_keys`, in addition to `self._plugins.pop(key, None)`:
     - Call `self._remove_plugin_subscriptions(key)` (closes existing `TODO(#64229)` at `plugins_dispatch.py:539-541`).
     - Pop `key` from `self._predeclared_modules` and `self._predeclared_tools`.
     - Republish platform factories via `self._publish_platform_factories()` when `not getattr(self, "_in_discovery_sweep", False)`.
  3. `hermes_cli/plugins_ledger.py::_unload_target_keys` (`L311-315`): keep exact key / `manifest.name` matching and extend `reload_plugin` target matching to also match leaf key (`k.rsplit("/", 1)[-1] == name`) and installed directory basename (`Path(manifest.path).name == name`), matching `plugins_activation.find_activation` (`L124`).
- **`PluginManager.reload_plugin(name: str)` Algorithm**:
  1. Apply identical top-level guards as `discover_and_load`: if `safe_worker_enabled() or plugin_discovery_suppressed()`, return; if `HERMES_SAFE_MODE`, set `self._discovered = True` and return.
  2. Under `with self._discovery_lock, _plugin_home_scope(self.owner_home):`:
     - If `not self._discovered`: delegate to `self.discover_and_load(force=False)` and return (no loaded plugins to protect yet).
     - Snapshot `loaded_before = {k: p.module for k, p in self._plugins.items() if not p.error and not p.deferred}`.
     - Collect current `winners = resolve_manifest_winners(manifests)` (directory manifests + entry points, identical to `_discover_and_load_inner`), and read `disabled = _get_disabled_plugins()`, `enabled = _get_enabled_plugins()`.
     - Resolve `target_keys`: union of matching keys in `self._plugins` / `self._ownership_ledger` and matching keys in `winners` (matching canonical key, `key.rsplit("/", 1)[-1]`, `manifest.name`, or `Path(manifest.path).name`).
     - Check reverse dependencies: if any OTHER currently loaded plugin (`k not in target_keys`, `loaded.enabled and not loaded.error`) declares any name/key of `target_keys` in `loaded.manifest.requires_plugins`, delegate to `self.discover_and_load(force=True)` and return (preserving full topological reload; still `LookupError`-safe via Layer 1).
     - Record whether any target key held a `secret_source` registration (`had_secret_source`) or was `kind == "model-provider"` (`touched_provider`).
     - Update `self.tree_signature = plugin_tree_signature()`.
     - Set `prev_in_sweep = self._in_discovery_sweep; self._in_discovery_sweep = True` inside `try ... finally` (republishing `_publish_platform_factories()` on exit when `not prev_in_sweep`):
       - For each `key` in sorted `target_keys`: call `self._unload_scoped(key)`.
       - Re-gate each `key` in sorted `target_keys` present in `winners` via `self._gate_manifest(winners[key], disabled, enabled, frozenset(winners))`; for those returning `True`, load in `resolve_plugin_load_order` order via `_warn_python_dependencies`, `_validate_plugin_config_schema`, `_load_plugin`.
       - Check `has_secret_source` across `target_keys` post-load; if `had_secret_source or has_secret_source`, run `if self._refresh_secret_sources_after_discovery(): self._reconcile_dashboard_auth_after_secret_refresh()`.
       - If `touched_provider` or any reloaded target has `manifest.kind == "model-provider"` or `not target_keys`: if `(providers := sys.modules.get("providers")) is not None`, call `providers.refresh_bound_home()`.
     - Snapshot `loaded_after = {k: p.module for k, p in self._plugins.items() if not p.error and not p.deferred}`.
     - Compute `reloaded_keys = [k for k, old_mod in loaded_before.items() if k not in loaded_after or loaded_after[k] is not old_mod or k in target_keys]` (including hosted plugins whose `module` is `None` when explicitly targeted and reloaded).
     - Save `loaded_before_keys = frozenset(loaded_before)`.
  3. Outside `self._discovery_lock`:
     - Call `self._notify_plugin_loaded(loaded_before_keys)` (fires strictly for newcomers).
     - If `reloaded_keys`: call `self._notify_plugins_reloaded(reloaded_keys)` (triggers gateway adapter re-wiring per `#166360`).
- **Caller Wire-Up**: In `hermes_cli/plugins_activation.py::_go_live` (`L294`), replace `manager.discover_and_load(force=True)` with `manager.reload_plugin(name)`.

### Module 3: Active-Turn Deferral Seam (`agent/review_idle_queue.py`, `gateway/run.py`)
- **Seam & Interface**:
  - `ReviewIdleQueue.has_active_turns(self) -> bool` in `agent/review_idle_queue.py` (`with self._lock: return self._live_turns > 0`).
  - `gateway/run.py::_housekeeping_plugin_update_check()` (`L4028-4035`):
    ```python
    from agent.review_idle_queue import QUEUE
    from gateway.code_skew import detect_code_skew
    from hermes_cli.plugins_cadence import maybe_run_gateway_check
    if detect_code_skew() is None and not QUEUE.has_active_turns():
        maybe_run_gateway_check(log=logger)
    ```
- **Why Clean**: `agent/turn_facade.py:135, 283` already guarantees balanced `note_turn_started()` / `note_turn_finished()` across every chat, cron, and subagent turn inside `try ... finally`. Leaving `last-run` unstamped when skipped means the very next 60s housekeeping tick after turns finish runs the check immediately — identical to the existing `detect_code_skew()` contract tested by `test_a_gateway_whose_checkout_moved_waits_for_its_restart`.

## Decisions

| Decision | Choice | Rejected Alternative & Why |
|---|---|---|
| Cloned ref lifetime ownership | Track `_gc_owned_refs` inside `HostRuntime`, skip on `op_unload`, release in `op_release` / `op_shutdown` | Auto-reclone on `LookupError` in `_ObjectSlot` — loses accumulated per-turn token/compression budget state and breaks when plugin is disabled mid-turn |
| Live activation reload scope | Targeted `PluginManager.reload_plugin(name)` with fallback to `discover_and_load(force=True)` on `not _discovered` or reverse `requires_plugins` | Keeping blanket `discover_and_load(force=True)` — tears down unrelated plugins' hooks, modules, and host refs on every single-plugin update |
| Active-turn check seam | `ReviewIdleQueue.has_active_turns()` in `gateway/run.py::_housekeeping_plugin_update_check` | Adding a second turn counter or deferral queue in `plugins_cadence.py` — duplicates `turn_facade.py`'s existing lock-guarded `_live_turns` counter |

## Architecture Updates

- **Target-Project Architecture Docs**: `O:/workspaces/oss/hermes-agent` has no standalone `docs/architecture.md` or `docs/REQUIREMENTS.md` file to update at archive time.
- **Canonical Spec & Invariant Documentation**: Upon Phase 4 archive, `openspec/specs/plugin-host-isolation/spec.md` becomes the authoritative specification for:
  1. `HostRuntime` ref-ownership separation (`_gc_owned_refs` vs. plugin-registration refs) in `hermes_cli/plugin_host_child.py`.
  2. `PluginManager.reload_plugin(name)` targeted reload contract and ledger symmetry (`register_platform_handler`, `_subscriptions`) in `hermes_cli/plugins.py`, `plugins_ledger.py`, `plugins_context.py`, and `plugins_activation.py`.
  3. Active-turn deferral invariant for `_housekeeping_plugin_update_check` in `gateway/run.py` via `agent/review_idle_queue.py::QUEUE.has_active_turns()`.
- **Secondary Spec Alignment**: Verified compatible with `O:/workspaces/ai_agents/hermes-agent/openspec/specs/fleet-plugins-tools-mcp-rollout/spec.md` (no changes needed to fleet rollout specs).

## Risks / Trade-offs

- **Risk 1: Evicted `sys.modules` on Same-Plugin Reload**: If the context-engine plugin ITSELF is unloaded and reloaded mid-turn, `op_unload` evicts its module tree from `sys.modules` while the surviving cloned instance keeps its class and method `__globals__` alive. Any pure-state method (`update_from_response`, `should_compress`, `compress`) continues working; a method doing a lazy `import` inside the plugin package could re-import the new module version. Mitigation: Layer 2A prevents unrelated updates from ever unloading the context-engine plugin, and Layer 2B prevents unattended `auto_apply` from updating any plugin while turns are active.
- **Risk 2: Missed Registration Surface in Targeted Unload**: If a plugin registers a non-ledger surface not cleaned by `_unload_scoped(key)`, targeted reload could duplicate entries. Mitigation: Audited all containers in `_reset_after_unload_all` (`plugins_ledger.py:345-364`); fixed the two gaps (`register_platform_handler` and `_subscriptions`/`_predeclared_*`) and validated against existing `test_late_plugin_rewire.py`, `test_plugins_manage_late_activation.py`, and `test_plugin_ownership_ledger.py`.
- **Risk 3: Continuously Busy Gateway Starving `auto_apply`**: If a gateway always has `>= 1` active turn at every 60s housekeeping tick, `auto_apply` waits until an idle tick. Acceptable trade-off: `auto_apply` is a 24-hour background maintenance cadence and manual `hermes plugins update` remains immediate.

## Testing & Verification Strategy

- **Worktree Isolation (§9 `AGENTS.md`)**: All Phase 2 implementation and pytest runs execute strictly inside an isolated worktree `O:/workspaces/.worktrees/wt-fix-plugin-host-cloned-ref-unload` branched from `origin/main` (`34783c07872`), using `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider`.
- **New TDD Tests (`tests/hermes_cli/test_plugin_host_cloned_ref_unload.py`)**:
  1. Cloned hosted `ContextEngine` survives `load_and_go_live("other_plugin")` AND survives explicit `manager.discover_and_load(force=True)` (same-plugin `op_unload`); both `update_from_response` and `getattr(clone, "context_length")` succeed.
  2. Non-GC-owned plugin registrations (tools, hooks, shared provider ref) still evict on `op_unload`, and GC of the cloned proxy flushes `op_release` and frees the ref from `HostRuntime.refs`, `owners`, and `_gc_owned_refs` (verified via direct `HostRuntime` unit test + subprocess test).
  3. Targeted `load_and_go_live("other_plugin")` does NOT fire `on_unload` or re-import an untouched peer plugin; disabling `other_plugin` unloads only `other_plugin`; reverse `requires_plugins` dependency triggers full fallback cleanly.
- **New TDD Tests (`tests/hermes_cli/test_plugin_auto_update_safety.py`)**:
  4. `_housekeeping_plugin_update_check()` skips and leaves `last-run` unstamped while `QUEUE.note_turn_started()` is active, then runs once `QUEUE.note_turn_finished()` brings `_live_turns` back to `0`.
- **Regression Suite**:
  - `tests/hermes_cli/test_plugin_host_return_types.py`
  - `tests/hermes_cli/test_plugin_host.py`
  - `tests/hermes_cli/test_plugin_auto_update_safety.py`
  - `tests/hermes_cli/test_plugin_ownership_ledger.py`
  - `tests/gateway/test_late_plugin_rewire.py`
  - `tests/tui_gateway/test_plugins_manage_late_activation.py`
