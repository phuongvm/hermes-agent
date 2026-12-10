# Exploration: Fix Goal Loop Stagnation, Judge Feedback Blindness, Fallback Judging, and Bridge Wait-Barrier Wire Contract

- **Date**: 2026-12-10
- **Change Slug**: `fix-goal-loop-stagnation-and-wait-barrier`
- **Primary Project**: `hermes-agent` (`O:/workspaces/oss/hermes-agent`, `main` @ `c287b188ea99ef9c1e11d0cab567dfdab9f4e7f3`)
- **Primary `OPENSPEC_ROOT`**: `O:/workspaces/oss/hermes-agent/openspec`
- **Secondary Spec Roots (Read-Only Cross-Checked)**:
  - `O:/workspaces/oss/hermes-agent/openspec/specs/session-handoff/spec.md`
  - `O:/workspaces/oss/hermes-agent/openspec/specs/upstream-sync-preservation/spec.md`
  - `O:/workspaces/openspec/specs/`
  - `O:/workspaces/oss/crew/openspec/specs/`
- **KB & Honcho Context (Coordinator Pre-Fetched; Live Source Authoritative)**:
  - KB `workspaces-docs:hermes-antigravity-session-bridge` (`bridge_correlations.py`, `goals.py`, `run_goals.py`, `run_busy.py`, `session_automation.py`).
  - Honcho `workspace_chat`: standing-goal continuations and HTTP 202 bridge correlation behavior confirmed; live disk code and specs take precedence.
  - Graphify AST: `graphify-out/graph.json` matches HEAD `c287b188` (~505 MB, exceeds 50 MB local worker limit; HTTP MCP 404) -> all findings below verified via Tier 3 bounded `git grep` + `read_file` and live test probes.

---

## 1. Executive Summary & Root-Cause Evidence

Four tightly related production defects exist in Hermes Agent's standing-goal loop (`hermes_cli/goals.py`, `gateway/run_goals.py`, `tui_gateway/prompt_turn.py`, `hermes_cli/cli_loops_mixin.py`) and its live session-control wire contract (`tui_gateway/contracts/config_free_tier_control.py`, Desktop, TUI):

1. **Item 1 — Blind Continuation Prompts (Missing Judge Feedback)**:
   - `GoalManager.evaluate_after_turn()` (`hermes_cli/goals.py:1919-1976`) invokes `judge_goal()`, persists `state.last_reason = reason` (`L1924`), and then calls `self.next_continuation_prompt()` (`L1974`) without passing `reason`.
   - None of the three active standing-goal templates (`CONTINUATION_PROMPT_TEMPLATE` `L85-91`, `CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE` `L95-106`, `CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE` `L109-119`) surface the judge's reason. By contrast, `KANBAN_GOAL_CONTINUATION_TEMPLATE` (`L2017-2020`) already injects `Reason: {reason}`.
   - Consequently, when the judge declines `done` for a specific unmet requirement, the agent receives an identical generic re-poke and often repeats itself blindly.
2. **Item 2 — Missing Stagnation Circuit-Breaker (`N=3`)**:
   - `GoalManager.evaluate_after_turn()` enforces auto-pause circuit-breakers for consecutive judge parse failures (`DEFAULT_MAX_CONSECUTIVE_PARSE_FAILURES = 3`, `L61`, `L1961-1967`) and transport failures (`DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES = 5`, `L64`, `L1954-1960`), but has **zero** stagnation circuit-breaker for consecutive `continue` turns that make no observable progress.
   - None of the four `evaluate_after_turn()` call sites (`gateway/run_goals.py:373`, `tui_gateway/prompt_turn.py:410`, `hermes_cli/cli_loops_mixin.py:897`, `gateway/session_viewer_automation.py:100`) report per-turn tool activity, and `GoalState` (`L544-583`) tracks neither consecutive stagnant turns nor a normalized response digest.
   - When an agent spins in prose without calling tools or repeats identical text across unfinished turns, the loop burns the entire `max_turns` budget (default `20`).
3. **Item 3 — Fallback Error / Interruption Copy Judged as Agent Work**:
   - `agent/turn_failure_copy.py:59-72` defines three Hermes-authored boundary notices:
     - `FAILED_TURN_NOTICE` (`"Your request was not processed. Send it again if you still want me to carry it out."`)
     - `PARTIAL_FAILED_TURN_NOTICE` (`"This turn did not complete. Some actions may already have run; verify their effects before resending."`)
     - `AUTOMATION_INTERRUPTED_NOTICE` (`"An automated delivery was interrupted and was not run again. Some actions may already have run; verify their effects."`)
   - On failed turns, `gateway/run_turn.py:249-253` appends `self._hmwa_failed_turn_notice(agent_result)` via `_hmwa_add_failed_turn_notice()` (`gateway/run_turn_persistence.py:330-333`), returning `notice` or `f"{response}\n\n{notice}"`.
   - `gateway/run_inbound.py:1467` passes that delivered string as `agent_result` to `_run_post_turn_hooks()` (`gateway/run_goals.py:413-450`).
   - `_turn_failed()` (`gateway/run_goals.py:462-468`) checks **only** `bool(result.get('failed'))` from `gateway.session_results.execution_result`:
     - It misses `result.get('interrupted')` (`gateway/session_results.py:68-74` sets `interrupted=True, completed=False` without setting `failed=True`).
     - It misses `result.get('completed') is False` (for non-max-iteration-handoff turns, unlike `tui_gateway/prompt_turn.py:73-86::_is_successful_goal_turn`).
     - Outside `session_ingress` owner capture (direct messaging adapters or early failure paths), `execution_result.get()` is `None`, so `_turn_failed()` returns `False`, `final_text` is `"Your request was not processed. Send it again if you still want me to carry it out."`, and `_post_turn_goal_continuation()` feeds that fallback copy straight into `judge_goal()`, burning a goal turn and enqueuing a synthetic continuation!
   - Neither `GoalManager.evaluate_after_turn()` nor `judge_goal()` guards against these canonical boundary notices.
4. **Item 4 — Wire-Contract Mismatch on `wait_barrier` `'bridge'` Variant**:
   - `tui_gateway/methods_session_control.py:86-103::_extract_wait_barrier()` emits `{"type": "bridge", "target": state.waiting_on_bridge_correlation, "until_at": state.waiting_until, "reason": reason}` whenever an outbound Antigravity bridge correlation (`waiting_on_bridge_correlation`) parks a goal (pinned by `tests/hermes_cli/test_goal_bridge_wait_barrier.py:98-105`).
   - However, `tui_gateway/contracts/config_free_tier_control.py:732-760` only defines `WaitBarrierUntil` (`type="until"`) and `WaitBarrierTarget` (`type="session" | "pid"`). Because `GoalSnapshot.wait_barrier` uses `Field(default=None, discriminator="type")` and `Result` sets `extra="forbid"`, both `SessionControlReadResult` (`L807`) and `SessionControlUpdatePayload` (`tui_gateway/contracts/events.py:626`) fail Pydantic validation (`union_tag_invalid` on `'bridge'`).
   - Generated contract files (`apps/shared/src/gateway-contract.generated.ts:1007-1033`, `apps/shared/src/gateway-contract.openrpc.json` around `GoalSnapshot`) omit `WaitBarrierBridge`.
   - Desktop's strict snapshot parser (`apps/desktop/src/store/session-control.ts:32-36, 229-271, 302-306`) returns `null` from `parseWaitBarrier()` for `'bridge'`, which causes `parseGoal()` (`L304`) to **drop the entire `GoalSnapshot`** from the Desktop UI.
   - Desktop's goal card renderer (`apps/desktop/src/app/chat/composer/status-stack/session-control-goal.tsx:578-593`) has no `'bridge'` branch and `apps/desktop/src/i18n/` lacks a `waitBridge` translation key across `types.ts`, `en.ts`, and bundled locale overlays (`catalog-completeness.test.ts` enforces strict key/arity parity across complete locales `fr`, `de`, `es` plus `en` and TS `Translations`).
   - Ink TUI (`ui-tui/src/app/goalStatus.ts:44-51`) already renders non-`'until'` barriers as `on ${barrier.type} ${barrier.target}`, so once `WaitBarrierBridge` is generated into `@hermes/shared`, `goalStatus.ts` compiles and renders `on bridge <corr_id>` natively.

---

## 2. Failure & Target Data-Flow Architecture

```mermaid
flowchart TD
    subgraph TurnEnd["Post-Turn Surfaces (4 Callers)"]
        GW["gateway/run_goals.py\n_run_post_turn_hooks + _turn_failed"]
        TUI["tui_gateway/prompt_turn.py\n_handle_goal_after_turn + _is_successful_goal_turn"]
        CLI["hermes_cli/cli_loops_mixin.py\n_maybe_continue_goal_after_turn"]
        RPC["gateway/session_viewer_automation.py\nvia hermes_cli/gateway_automation.py"]
    end

    COPY["agent/turn_failure_copy.py\nis_failed_turn_fallback_text()"]
    GM["hermes_cli/goals.py\nGoalManager.evaluate_after_turn()\n+ turn_messages_have_tool_activity()"]
    JUDGE["judge_goal()\nauxiliary LLM"]
    PROMPT["next_continuation_prompt(judge_feedback=...)\nPreserves '[Continuing toward your standing goal]\\nGoal:'"]
    BREAKER["Stagnation Circuit-Breaker (N=3)\nconsecutive_stagnant_turns + last_response_hash"]

    GW -->|"failed/interrupted/fallback skip"| COPY
    TUI -->|"fallback skip"| COPY
    CLI -->|"fallback skip"| COPY
    GW & TUI & CLI & RPC -->|"last_response + turn_had_tool_calls"| GM
    GM -->|"1. Choke-point fallback skip (0 turns, 0 LLM)"| COPY
    GM -->|"2. Gates -> Bridge Wait -> Judge"| JUDGE
    JUDGE -->|"verdict == continue"| BREAKER
    BREAKER -->|"count >= 3 -> auto-pause"| PAUSE["GoalState.status = paused"]
    BREAKER -->|"count < 3 -> continue"| PROMPT
```

```mermaid
flowchart LR
    MSC["tui_gateway/methods_session_control.py\n_extract_wait_barrier() -> type:'bridge'"]
    PYC["tui_gateway/contracts/config_free_tier_control.py\nWaitBarrierBridge + GoalSnapshot.wait_barrier"]
    GEN["scripts/gen_gateway_contracts.py"]
    TSGEN["apps/shared/src/gateway-contract.generated.ts\n+ gateway-contract.openrpc.json"]
    DESK["apps/desktop/src/store/session-control.ts\n+ session-control-goal.tsx + i18n/*"]
    INK["ui-tui/src/app/goalStatus.ts\n'on bridge <target>'"]

    MSC --> PYC --> GEN --> TSGEN --> DESK
    TSGEN --> INK
```

---

## 3. Deep-Module & Seam Analysis (`codebase-design`)

| Module | Interface & Seam | Depth, Leverage & Locality Justification |
| :--- | :--- | :--- |
| **`agent/turn_failure_copy.py`** | `is_failed_turn_fallback_text(text: Any) -> bool` | Single authority for Hermes-authored failure/interruption boundary notices (`FAILED_TURN_NOTICE`, `PARTIAL_FAILED_TURN_NOTICE`, `AUTOMATION_INTERRUPTED_NOTICE`). Matches exact stripped notice OR trailing `"\n\n" + notice` (the exact shape `_hmwa_add_failed_turn_notice` produces at `gateway/run_turn_persistence.py:333`) so prose merely quoting a notice inline is never falsely rejected. Reused across Gateway, TUI Gateway, Classic CLI, and `GoalManager` (4 real adapters -> real seam). |
| **`hermes_cli/goals.py`** | `turn_messages_have_tool_activity(messages: Any, history_offset: int = 0) -> Optional[bool]` | Single compression-safe helper (mirroring `gateway/media_repair.py::_current_turn_messages`) shared by Gateway, TUI Gateway, and Classic CLI. Eliminates duplicated message-tail scanning across 3 surfaces (passes the Deletion Test). |
| **`hermes_cli/goals.py` (`GoalManager`)** | `evaluate_after_turn(..., turn_had_tool_calls: Optional[bool] = None)` + `next_continuation_prompt(*, judge_feedback: Optional[str] = None)` | Deep choke point owning: (1) fallback-notice skip BEFORE `turns_used += 1`, (2) stagnation counter + 16-char SHA-256 `last_response_hash` + `N=3` circuit-breaker, and (3) bounded judge-feedback injection preserving lines 1–2 (`[Continuing toward your standing goal]\nGoal: {goal}`) and existing template placeholders (`CONTINUATION_PROMPT_*_TEMPLATE`). |
| **`tui_gateway/contracts/config_free_tier_control.py`** | `WaitBarrierBridge(type="bridge", target: str, until_at: float, reason: str = "")` on `GoalSnapshot.wait_barrier` | Single Pydantic wire source of truth; automatically flows to `SessionControlReadResult`, `SessionControlUpdatePayload`, generated TypeScript (`gateway-contract.generated.ts`), and OpenRPC (`gateway-contract.openrpc.json`) via `scripts/gen_gateway_contracts.py`. |

---

## 4. Negative Impact Analysis & Compatibility Invariants

1. **Direct Template `.format(goal=...)` Callers (`tests/gateway/test_goal_status_notice.py:37`)**:
   - `tests/gateway/test_goal_status_notice.py:37` calls `CONTINUATION_PROMPT_TEMPLATE.format(goal=goal)` directly!
   - **Invariant**: Do **NOT** add a required `{feedback_block}` placeholder to `CONTINUATION_PROMPT_TEMPLATE`, `CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE`, or `CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE`. Instead, `next_continuation_prompt()` inserts the rendered feedback block right after the `f"[Continuing toward your standing goal]\nGoal: {s.goal}\n\n"` header (leaving template constants 100% backward-compatible).
2. **Continuation Prefix Matchers**:
   - `gateway/run_busy.py:322::_is_goal_continuation_event()` requires `str(text).startswith("[Continuing toward your standing goal]\nGoal:")`.
   - `evals/postmortem/forensics/goal_loop.py:34` requires `c.startswith("[Continuing toward your standing goal]")`.
   - **Invariant**: Lines 1–2 of every active continuation prompt (`PLAIN`, `WITH_CONTRACT`, `WITH_SUBGOALS`) MUST remain verbatim `"[Continuing toward your standing goal]\nGoal: {goal}"`, with judge feedback placed immediately after the blank line on line 3+.
3. **Zero-Arg Callers & Stale Feedback Suppression**:
   - `goal_command.py:53` (`/goal resume`), `run_goals.py:736` (bridge timeout wake), `cli_loops_mixin.py:735` (barrier lifted), `tui_gateway/prompt_turn.py:125` (compression recovery), and `tests/hermes_cli/test_goals.py:137` call `next_continuation_prompt()` with zero args.
   - **Invariant**: `judge_feedback: Optional[str] = None` defaults to `None` (producing byte-identical output to today). `evaluate_after_turn()` passes `judge_feedback=reason` **only** on valid `continue` verdicts (`not parse_failed and not transport_failed`), preventing internal transport/parse errors from polluting agent prompts.
4. **Legacy `state_meta` Deserialization & Existing `evaluate_after_turn()` Tests**:
   - Legacy `GoalState` JSON rows omit `consecutive_stagnant_turns` and `last_response_hash`; `GoalState.from_json()` (`L589-620`) MUST default them to `0` and `None`.
   - Existing unit tests (`tests/hermes_cli/test_goals.py:192-200`, `tests/hermes_cli/test_goal_gates.py:190-192`) call `mgr.evaluate_after_turn("step 1")`, `"step 2"`, `"step 3"` without `turn_had_tool_calls`. Because `turn_had_tool_calls` defaults to `None` and those responses differ, Rule B does not increment stagnation and existing parse/transport/gate/budget tests remain 100% green.
   - Monkeypatched `GoalManager.evaluate_after_turn` in `tests/tui_gateway/test_goal_command.py:324,365` and `tests/tui_gateway/test_session_control.py:520` all accept `**kwargs`, so passing `turn_had_tool_calls=...` is safe.
5. **Gateway `/loop` Tick Release on Failed Turns**:
   - `gateway/run_goals.py:430-447` MUST still invoke `_post_turn_loop_completion` with `final_response=""` when a turn is failed/interrupted/fallback-notice so in-flight `/loop` ticks release cleanly without deadlocking.
6. **Max-Iteration Handoffs Remain Valid Goal Turns**:
   - Per `tui_gateway/prompt_turn.py:76-86` (`#102213`), a non-failed, non-interrupted `max_iterations_reached` handoff (`is_max_iteration_handoff(result) == True`) MUST NOT be classified as failed in `gateway/run_goals.py::_turn_failed()`.
7. **Desktop i18n Completeness & No User Content in INFO+ Logs**:
   - `apps/desktop/src/i18n/catalog-completeness.test.ts` enforces exact key & function-arity parity across `en`, `fr`, `de`, `es` (and `apps/desktop/AGENTS.md` requires updating all bundled locales). Adding `waitBridge: (target: string) => string` to `types.ts`, `en.ts`, `ar_chat.ts`, `de.ts`, `es.ts`, `fr.ts`, `ja.ts`, `ru.ts`, `zh.ts`, and `zh-hant_chat.ts` satisfies all checks.
   - `last_response_hash` stores a 16-hex SHA-256 digest only — never raw response text — preserving `gateway/AGENTS.md` § No user content in INFO+ logs.

---

## 5. Verified Baseline Toolchain & Test Results

Executed read-only on `O:/workspaces/oss/hermes-agent` @ `c287b188`:

| Suite | Command | Result |
| :--- | :--- | :--- |
| **Python Targeted Baseline (7 files)** | `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider -o cache_dir=NUL tests/hermes_cli/test_goals.py tests/hermes_cli/test_goal_bridge_wait_barrier.py tests/gateway/test_goal_continuation_drain.py tests/gateway/test_goal_verdict_send.py tests/gateway/test_goal_resume_restart.py tests/tui_gateway/contracts/test_generated.py tests/gateway/test_canonical_wire_contract.py` (isolated `HERMES_HOME`/`TEMP`, `HERMES_GOVERNANCE_AUDIT_DISABLE=1`) | **58 passed**, exit `0` |
| **Desktop Vitest Baseline (3 files)** | `Set-Location apps/desktop; pnpm exec vitest run src/store/session-control.test.ts src/app/chat/composer/status-stack/session-control.test.tsx src/i18n/catalog-completeness.test.ts` | **63 passed** (29 + 25 + 9), exit `0` |
| **Ink TUI Vitest Caveat** | `ui-tui/src/__tests__/goalBar.test.tsx` imports `@hermes/ink` (`packages/hermes-ink/dist/entry-exports.js`), which requires `pnpm run build:ink` before `pnpm exec vitest run src/__tests__/goalBar.test.tsx` (as wired in `ui-tui/package.json` `"check"`). | Verified prerequisite (`pnpm run build:ink` first) |
| **Worktree `node_modules` Caveat** | Git worktrees under `O:/workspaces/.worktrees/wt-fix-goal-loop-stagnation-and-wait-barrier` do not carry untracked `node_modules`; Phase 2 worktree setup must ensure JS dependencies are linked/installed (`pnpm install --frozen-lockfile --offline`) before running Desktop/TUI Vitest and `typecheck`. | Documented in `tasks.md` Task 1.1 |
