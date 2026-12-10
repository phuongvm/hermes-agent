# Proposal: Fix Goal Loop Stagnation, Judge Feedback Blindness, Fallback Judging, and Bridge Wait-Barrier Wire Contract (`fix-goal-loop-stagnation-and-wait-barrier`)

## Why

Production operation of Hermes Agent's standing-goal loop (`/goal`) and Antigravity bridge wait barriers exposes four compounding resilience and contract failures:

1. **Blind Continuation Prompts**: `GoalManager.evaluate_after_turn()` (`hermes_cli/goals.py:1919-1976`) receives a structured `reason` from `judge_goal()` explaining why the goal is not yet complete and stores it on `state.last_reason`, yet calls `self.next_continuation_prompt()` without passing that feedback. The agent receives the same generic prompt on every turn and cannot see what the judge found missing (unlike `KANBAN_GOAL_CONTINUATION_TEMPLATE` at `L2017-2020`, which already surfaces `Reason: {reason}`).
2. **Unbounded Stagnation Loops**: `GoalManager.evaluate_after_turn()` auto-pauses on consecutive judge parse failures (`DEFAULT_MAX_CONSECUTIVE_PARSE_FAILURES = 3`) and transport failures (`DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES = 5`), but has no circuit-breaker for consecutive `continue` turns that make no observable progress (zero tool calls or identical repeated output). Stalled goals burn the entire `max_turns` budget (default `20`).
3. **Judging Hermes-Authored Failure / Interruption Copy**: When a gateway turn fails outside `session_ingress` owner capture or ends interrupted/incomplete, `gateway/run_goals.py::_turn_failed()` (`L462-468`) misses `result.get("interrupted")`, non-handoff `completed is False`, and fallback notices (`FAILED_TURN_NOTICE` `"Your request was not processed. Send it again if you still want me to carry it out."`, `PARTIAL_FAILED_TURN_NOTICE`, `AUTOMATION_INTERRUPTED_NOTICE` from `agent/turn_failure_copy.py:59-72`). That Hermes-authored notice is fed to `judge_goal()`, burning a goal turn and enqueuing a bogus continuation loop.
4. **Wire-Contract Violation for `'bridge'` Wait Barriers**: `tui_gateway/methods_session_control.py:86-103::_extract_wait_barrier()` emits `{"type": "bridge", "target": ..., "until_at": ..., "reason": ...}` when a goal is parked on an outbound bridge correlation, but `tui_gateway/contracts/config_free_tier_control.py:732-760` (`GoalSnapshot.wait_barrier`) only permits `until | session | pid`. Under Pydantic `extra="forbid"` + discriminator `"type"`, `SessionControlReadResult` and `SessionControlUpdatePayload` raise `ValidationError` (`union_tag_invalid`), generated TypeScript/OpenRPC contracts omit `'bridge'`, and Desktop's strict parser (`apps/desktop/src/store/session-control.ts:229-306`) rejects `'bridge'` and drops the entire `GoalSnapshot` from the UI.

## What Changes

1. **Inject Bounded Judge Feedback into Standing-Goal Continuation Prompts (`goal-loop-resilience`)**:
   - Extend `GoalManager.next_continuation_prompt(*, judge_feedback: Optional[str] = None)` in `hermes_cli/goals.py` to inject a normalized, length-bounded (`_JUDGE_FEEDBACK_MAX_CHARS = 500`) feedback block immediately after lines 1–2 (`[Continuing toward your standing goal]\nGoal: {goal}\n\n`) across plain, contract, and subgoal prompts.
   - Keep `CONTINUATION_PROMPT_TEMPLATE`, `CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE`, and `CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE` placeholders unchanged (preserving direct `.format(goal=...)` callers such as `tests/gateway/test_goal_status_notice.py:37`) and keep lines 1–2 verbatim so `gateway/run_busy.py:322::_is_goal_continuation_event()` and `evals/postmortem/forensics/goal_loop.py:34` keep matching.
   - Pass `judge_feedback=reason` from `evaluate_after_turn()` only on valid `continue` verdicts (`not parse_failed and not transport_failed`).
2. **Add N=3 Stagnation Circuit-Breaker (`goal-loop-resilience`)**:
   - Add `DEFAULT_MAX_CONSECUTIVE_STAGNANT_TURNS = 3`, backward-compatible `GoalState` fields (`consecutive_stagnant_turns: int = 0`, `last_response_hash: Optional[str] = None`, `last_response_fingerprint: list[str]`, `last_reason_hash: Optional[str] = None` — strictly non-reversible digests, zero raw user text persisted), and shared helper `turn_messages_have_tool_activity(messages, history_offset=0) -> Optional[bool]` in `hermes_cli/goals.py`.
   - Extend `GoalManager.evaluate_after_turn(..., turn_had_tool_calls: Optional[bool] = None)` to increment `consecutive_stagnant_turns` on valid `continue` verdicts when any of three stagnation signals fires: (a) `turn_had_tool_calls is False`, (b) exact or near-duplicate assistant reply (hashed token-shingle Jaccard similarity `>= 0.80`), or (c) repeated identical normalized judge `reason`; reset stagnation on progress, confirmed `wait` park, `done`, `set()`, `resume()`, `add_subgoal()`, `add_gate()`, `set_contract()`, and `authorize_new_user_prompt()`, and auto-pause with actionable guidance naming the stagnation signal(s) at `N=3` before the turn-budget check.
   - Wire per-turn tool-activity detection across all four call sites: `gateway/run_turn.py` + `gateway/run_goals.py` (supporting both owner-captured and non-owner messaging adapter turns), `tui_gateway/prompt_turn.py`, `hermes_cli/cli_loops_mixin.py`, and `hermes_cli/gateway_automation.py` + `gateway/session_viewer_automation.py`.
3. **Skip `judge_goal` on Fallback Error & Interruption Notices (`goal-loop-resilience`)**:
   - Add single-authority predicate `is_failed_turn_fallback_text(text: Any) -> bool` in `agent/turn_failure_copy.py` matching exact stripped canonical notices (`FAILED_TURN_NOTICE`, `PARTIAL_FAILED_TURN_NOTICE`, `AUTOMATION_INTERRUPTED_NOTICE`) or trailing `"\n\n" + notice` boundaries (never matching inline prose citations).
   - Guard at the `GoalManager.evaluate_after_turn()` (before `turns_used += 1`) and `judge_goal()` choke points returning `verdict="skipped"` with zero turns burned and zero auxiliary LLM calls.
   - Harden `gateway/run_goals.py` (`_turn_failed()` checking `failed`, `interrupted`, and non-max-iteration-handoff `completed is False`; `_run_post_turn_hooks()` also checking `is_failed_turn_fallback_text(final_text)` while preserving `/loop` tick release), `tui_gateway/prompt_turn.py::_is_successful_goal_turn()`, and `hermes_cli/cli_loops_mixin.py::_maybe_continue_goal_after_turn()`.
4. **Support `'bridge'` Wait Barrier End-to-End Across Wire Contract, Desktop, and TUI (`session-control-wait-barrier`)**:
   - Add `WaitBarrierBridge(type: Literal["bridge"], target: str, until_at: float, reason: str = "")` in `tui_gateway/contracts/config_free_tier_control.py` and include it in `GoalSnapshot.wait_barrier` (propagating automatically to `SessionControlReadResult` and `SessionControlUpdatePayload`).
   - Regenerate `apps/shared/src/gateway-contract.generated.ts` and `apps/shared/src/gateway-contract.openrpc.json` via `scripts/gen_gateway_contracts.py` (passing `tests/tui_gateway/contracts/test_generated.py`).
   - Extend Desktop's `SessionControlWaitBarrier` union and `parseWaitBarrier()` in `apps/desktop/src/store/session-control.ts`, render `'bridge'` barriers in `apps/desktop/src/app/chat/composer/status-stack/session-control-goal.tsx`, add `waitBridge` across `apps/desktop/src/i18n/types.ts`, `en.ts`, and all bundled locale overlays (`ar_chat.ts`, `de.ts`, `es.ts`, `fr.ts`, `ja.ts`, `ru.ts`, `zh.ts`, `zh-hant_chat.ts`), and pin `'bridge'` barrier rendering in Desktop Vitest and `ui-tui/src/__tests__/goalBar.test.tsx`.

## Capabilities

### New Capabilities

- `goal-loop-resilience`: Standing-goal judge feedback propagation, N=3 stagnation circuit-breaker across all turn surfaces, and fallback error/interruption judge-skip protection.
- `session-control-wait-barrier`: Full-stack wire contract (`WaitBarrierBridge`), generated TypeScript/OpenRPC definitions, and Desktop/TUI snapshot parsing and rendering for `'bridge'` wait barriers.

### Modified Capabilities

- None (no existing canonical specs under `O:/workspaces/oss/hermes-agent/openspec/specs/` define standing-goal judging or `SessionControlReadResult.wait_barrier`; cross-checked `session-handoff` and `upstream-sync-preservation` remain untouched and compatible).

## Scope & Boundaries

- **Target Repository**: `O:/workspaces/oss/hermes-agent` (isolated implementation worktree `O:/workspaces/.worktrees/wt-fix-goal-loop-stagnation-and-wait-barrier` on branch `fix/goal-loop-stagnation-and-wait-barrier` per `§9 AGENTS.md`).
- **In Scope**: `hermes_cli/goals.py`, `agent/turn_failure_copy.py`, `gateway/run_turn.py`, `gateway/run_goals.py`, `tui_gateway/prompt_turn.py`, `hermes_cli/cli_loops_mixin.py`, `hermes_cli/gateway_automation.py`, `gateway/session_viewer_automation.py`, `tui_gateway/contracts/config_free_tier_control.py`, generated `apps/shared/src/gateway-contract.{generated.ts,openrpc.json}`, `apps/desktop/src/store/session-control.ts`, `apps/desktop/src/app/chat/composer/status-stack/session-control-goal.tsx`, `apps/desktop/src/i18n/{types,en,ar_chat,de,es,fr,ja,ru,zh,zh-hant_chat}.ts`, and targeted Python/Vitest regression suites.
- **Out of Scope**: Changing `CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE` or `CONTINUATION_PROMPT_RELEASE_READY_TEMPLATE`, adding new `config.yaml` knobs or `.env` variables, altering `bridge_correlations.py` storage schema, modifying stock system prompts/`tools[]`, or mutating live `~/.hermes` / `state.db` / primary checkout.

## Grounding & Cross-References

- Exploration Document: [2026-12-10-fix-goal-loop-stagnation-and-wait-barrier-exploration.md](explorations/2026-12-10-fix-goal-loop-stagnation-and-wait-barrier-exploration.md)
- Cross-Checked Primary Specs: `O:/workspaces/oss/hermes-agent/openspec/specs/session-handoff/spec.md`, `O:/workspaces/oss/hermes-agent/openspec/specs/upstream-sync-preservation/spec.md`
- Coordinator Pre-Fetched KB Doc (informational; live code authoritative): `workspaces-docs:hermes-antigravity-session-bridge`
- Coordinator Pre-Fetched Honcho Recall: standing-goal continuations and HTTP 202 bridge correlation behavior confirmed.
