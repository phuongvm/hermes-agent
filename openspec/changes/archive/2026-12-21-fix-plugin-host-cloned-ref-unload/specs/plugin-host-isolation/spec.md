# plugin-host-isolation Specification

## Purpose

Defines object reference lifetime isolation for hosted third-party plugins, targeted single-plugin live reload without disturbing untouched peers, and active-turn deferral for unattended gateway plugin auto-apply updates.

## ADDED Requirements

### Requirement: GC-Owned Cloned Provider Reference Survival Across Plugin Unload
When a hosted plugin method call returns a provider instance (such as a per-agent cloned context engine), the plugin host MUST treat that returned object reference as garbage-collection-owned so it survives plugin unload operations and is released only when its parent proxy is garbage-collected or the host process shuts down.

#### Scenario: Cloned context engine survives both unrelated and same-plugin host unload mid-turn
- **WHEN** an active agent clones a hosted context engine via `clone_for_agent()` and a plugin unload subsequently runs in the plugin host for either an unrelated plugin or the owning plugin itself
- **THEN** the cloned context engine reference SHALL remain valid in the plugin host with its plugin ownership attribution intact
- **AND** subsequent method invocations (such as `update_from_response`, `should_compress`, `compress`) and attribute reads (such as `context_length`) on the cloned proxy SHALL succeed without raising `LookupError`.

#### Scenario: Plugin-registered callbacks and shared provider registrations still evict on unload
- **WHEN** a hosted plugin unloads via the plugin host unload operation
- **THEN** plugin-registration-owned references (tool handlers, hook callbacks, and the shared plugin-registered provider singleton) SHALL still be removed from the host reference tables so unloaded registrations cannot be invoked.

#### Scenario: Cloned provider reference is reclaimed on proxy garbage collection and host shutdown
- **WHEN** the parent proxy for a GC-owned cloned provider is garbage-collected and the queued release message reaches the plugin host, or when the plugin host executes shutdown
- **THEN** the host SHALL remove the reference from its live reference, owner, and GC-owned tracking tables so per-turn clones do not leak memory across long-lived gateway runs.

### Requirement: Targeted Single-Plugin Reload During Live Activation
When live activation reloads a single named plugin after initial discovery has completed, the plugin manager MUST unload and re-evaluate only that target plugin without unloading or re-importing unrelated healthy plugins, unless another loaded plugin declares a dependency on the target.

#### Scenario: Updating or activating one plugin preserves untouched peer plugins and their host state
- **WHEN** live activation runs for a single plugin (such as an unattended auto-update of `other-plugin`) while an unrelated plugin (such as a hosted context engine plugin) is already loaded and healthy
- **THEN** the plugin manager SHALL unload and reload only the target plugin key(s) matching the requested name
- **AND** the untouched peer plugin SHALL NOT have its `on_unload` callbacks invoked, its host references evicted, or its module re-imported.

#### Scenario: Targeted reload cleans platform handler factories and event subscriptions without duplication
- **WHEN** live activation reloads an already-loaded plugin that registered platform handler factories or event-bus subscriptions
- **THEN** targeted unload SHALL remove the plugin's prior platform handler factories and event subscriptions before re-importing the plugin
- **AND** `on_plugins_reloaded` listeners SHALL fire for the reloaded plugin while `on_plugin_loaded` listeners remain strictly newcomer-only, producing zero duplicate adapter handlers.

#### Scenario: Targeted reload falls back to full discovery when uninitialized or depended upon
- **WHEN** targeted reload is requested before initial plugin discovery has completed, or when another currently loaded plugin declares `requires_plugins` referencing the target plugin
- **THEN** the plugin manager SHALL fall back to a full forced discovery sweep so dependency ordering and initial registry state remain consistent.

#### Scenario: Disabling or removing a plugin via live activation unloads only that plugin
- **WHEN** a plugin is disabled in configuration or removed from disk and live activation runs for that plugin name
- **THEN** targeted reload SHALL unload only that plugin (detaching its hooks, middleware, tools, context engine, platform handlers, event subscriptions, and `on_unload` callbacks) while leaving all other loaded plugins active.

### Requirement: Active-Turn Deferral for Unattended Gateway Plugin Auto-Apply
The gateway housekeeping plugin update check MUST defer execution while one or more agent turns are actively running in the gateway process, preserving the check's due status so it executes on the next idle housekeeping tick.

#### Scenario: Housekeeping plugin update check defers while agent or cron turns are active
- **WHEN** the gateway housekeeping tick invokes the periodic plugin update check while at least one live agent or cron turn is in flight
- **THEN** the housekeeping check SHALL return without running update checks or applying plugin updates
- **AND** the `last-run` cadence marker SHALL NOT be stamped so the check remains immediately due.

#### Scenario: Deferred plugin update check runs once all active turns finish
- **WHEN** all active turns complete and the live turn count returns to zero before a subsequent housekeeping tick
- **THEN** the next housekeeping tick SHALL execute the due plugin update check and auto-apply pipeline normally.

#### Scenario: Manual plugin updates remain immediate while protected during active turns
- **WHEN** an operator triggers a manual plugin update or activation outside the unattended gateway housekeeping tick while a turn is active
- **THEN** the update SHALL proceed immediately without waiting for active turns to finish
- **AND** in-flight turns SHALL remain protected from cloned-reference eviction by GC-owned host reference survival and targeted single-plugin reload.
