# Stage 1C Proposal Review — `fix-goal-loop-stagnation-and-wait-barrier`

Verdict: APPROVED

- **Change Root**: `O:/workspaces/oss/hermes-agent/openspec/changes/fix-goal-loop-stagnation-and-wait-barrier/`
- **Target Repo**: `O:/workspaces/oss/hermes-agent` (`main` @ `c287b188ea99ef9c1e11d0cab567dfdab9f4e7f3`)
- **Approved Scope Tier**: `ARCHITECTURE_OPENSPEC_TRACK_A`
- **Artifacts Reviewed (Round 2 Contract Audit)**: `.openspec.yaml`, `explorations/2026-12-10-fix-goal-loop-stagnation-and-wait-barrier-exploration.md`, `proposal.md`, `specs/goal-loop-resilience/spec.md`, `specs/session-control-wait-barrier/spec.md`, `design.md`, `tasks.md`
- **Review Summary**: Round 1 identified 2 `BLOCKER`s and 2 `NON-BLOCKING HARDENING` items (`CHANGES_REQUESTED`, board `#8`). In Round 2 (`#9`), `@designer` remediated both blockers and both hardening notes across `proposal.md`, `specs/`, `design.md`, and `tasks.md`. Zero blockers remain and both strict OpenSpec validation and `proof_validator.py` pass (`exit 0`).

---

## Axis 0 — Objective & Simplicity (YAGNI) Fit

- **Status**: PASS
- **Evaluation**: All four slices in `proposal.md` map 1:1 to the Commander's 4 objectives:
  1. Judge feedback injection in `GoalManager.next_continuation_prompt()` preserving `"[Continuing toward your standing goal]\nGoal:"` (`gateway/run_busy.py:322`).
  2. `N=3` stagnation circuit-breaker in `GoalManager.evaluate_after_turn()` covering zero tool activity, exact/near-duplicate replies, and repeated identical judge reasons.
  3. Skipping `judge_goal()` on canonical fallback error/interruption copy (`agent/turn_failure_copy.py`, `gateway/run_goals.py`, sibling surfaces).
  4. `WaitBarrierBridge` wire contract (`tui_gateway/contracts/config_free_tier_control.py`, generated TS/OpenRPC, Desktop store/UI/i18n, Ink TUI).
- **YAGNI Check**: Zero unrequested `config.yaml` knobs, zero cross-root spec mirrors, zero `bridge_correlations.py` schema changes, and zero speculative abstractions.

---

## Axis 1 — Governance, Executability & Deep-Module Design (Standards)

- **Status**: PASS
- **OpenSpec & Proof Gates**:
  - `C:\nvm4w\nodejs\openspec.cmd validate fix-goal-loop-stagnation-and-wait-barrier --strict --json`: `valid: true`, `issues: []`, exit `0`.
  - `proof_validator.py --tasks ... --mode enforce --json`: `ok: true`, `tasks_checked: 9`, `findings: []`, exit `0`.
- **Deep-Module & Seam Check**:
  - `agent/turn_failure_copy.py::is_failed_turn_fallback_text()` consolidates boundary-notice matching across 4 callers (`gateway/run_goals.py`, `tui_gateway/prompt_turn.py`, `hermes_cli/cli_loops_mixin.py`, `hermes_cli/goals.py`), sharing `_FALLBACK_BOUNDARY_NOTICES` with `untyped_failed_turn_display_kind()` (`L92-99`).
  - `hermes_cli/goals.py::turn_messages_have_tool_activity()` avoids duplicating compression-safe turn message slicing across surfaces.
  - `tui_gateway/contracts/config_free_tier_control.py::WaitBarrierBridge` preserves single source of truth via `scripts/gen_gateway_contracts.py`.
- **Path, Locale & Test-Name Verification against Live Repo**:
  - Verified all existing source paths in `proposal.md`, `design.md`, and `tasks.md` exist at the cited locations (`hermes_cli/goals.py`, `agent/turn_failure_copy.py`, `gateway/run_turn.py`, `gateway/run_goals.py`, `gateway/run_inbound.py`, `gateway/run_turn_persistence.py`, `gateway/run_busy.py`, `tui_gateway/prompt_turn.py`, `hermes_cli/cli_loops_mixin.py`, `hermes_cli/gateway_automation.py`, `gateway/session_viewer_automation.py`, `tui_gateway/contracts/config_free_tier_control.py`, `tui_gateway/methods_session_control.py`, `apps/desktop/src/store/session-control.ts`, `apps/desktop/src/app/chat/composer/status-stack/session-control-goal.tsx`, `ui-tui/src/app/goalStatus.ts`).
  - Verified all 10 Desktop `i18n` files defining `waitUntil` / `waitSession` / `waitPid`: `apps/desktop/src/i18n/types.ts` (`L3241-3243`), `en.ts` (`L3801-3803`), `ar_chat.ts` (`L246-248`), `de.ts` (`L4229-4231`), `es.ts` (`L4220-4222`), `fr.ts` (`L4238-4240`), `ja.ts` (`L2786-2788`), `ru.ts` (`L3012-3014`), `zh.ts` (`L3681-3683`), `zh-hant_chat.ts` (`L268-270`). Every bundled locale in `apps/desktop/src/i18n/catalog.ts:15-25` is accounted for.
  - Verified all existing test files referenced in `tasks.md` exist on disk (`tests/gateway/test_goal_status_notice.py`, `tests/gateway/test_goal_continuation_drain.py`, `tests/hermes_cli/test_goals.py`, `tests/test_goal_release_state_machine.py`, `tests/gateway/test_session_viewer_automation.py`, `tests/tui_gateway/test_goal_command.py`, `tests/gateway/test_goal_verdict_send.py`, `tests/gateway/test_goal_resume_restart.py`, `tests/tui_gateway/contracts/test_generated.py`, `tests/gateway/test_canonical_wire_contract.py`, `tests/hermes_cli/test_goal_bridge_wait_barrier.py`, `tests/tui_gateway/test_session_control.py`, `apps/desktop/src/store/session-control.test.ts`, `apps/desktop/src/app/chat/composer/status-stack/session-control.test.tsx`, `apps/desktop/src/i18n/catalog-completeness.test.ts`, `ui-tui/src/__tests__/goalBar.test.tsx`).
  - Worktree setup (`tasks.md` Task 1.1) accurately captures `node_modules` and `pnpm run build:ink` prerequisites.

---

## Axis 2 — Spec Fidelity & Round 2 Remediation Audit

- **Status**: PASS (0 `BLOCKER`s remaining)

### Round 1 Remediations Verified

1. **BLOCKER 1 — RESOLVED (`specs/goal-loop-resilience/spec.md:27-55`, `design.md:81-134`, `tasks.md` Task 1.2 & 2.2)**:
   - **Near-duplicate assistant replies**: `design.md:86-104` adds non-reversible hashed word-bigram fingerprinting (`_response_stagnation_fingerprint` with `re.findall(r"[^\W\d_]+", ..., re.UNICODE)`, `<= 64` 8-hex SHA-256 hashes, `_STAGNATION_NEAR_DUP_MIN_SHINGLES = 3`, Jaccard `>= 0.80`) alongside exact normalized `last_response_hash`. Short synthetic replies (`"step 1"` vs `"step 2"`) remain safe from false-positive collisions (`tests/hermes_cli/test_goals.py:192-200`, `tests/hermes_cli/test_goal_gates.py:190-192`).
   - **Repeated identical judge reasons**: `design.md:93, 122, 126` adds `last_reason_hash` (16-hex SHA-256 of whitespace/case-normalized `reason`) and treats repeated identical judge reasons as a stagnation signal, with signal-labeled pause copy (`design.md:134`).
   - **Existing test compatibility**: `GoalManager.authorize_new_user_prompt()` calls `reset_stagnation()` (`design.md:113`), preserving `tests/test_goal_release_state_machine.py:527-560` (now also included in Task 2.2 & Task 5.1 proof commands). Legacy `GoalState.from_json()` defaults cleanly (`0`, `None`, `[]`, `None`).

2. **BLOCKER 2 — RESOLVED (`design.md:136-143`, `proposal.md:21`, `specs/goal-loop-resilience/spec.md:56-58`, `tasks.md` Task 1.2 & 2.2)**:
   - `gateway/run_turn.py::_handle_message_with_agent` stashes `event._goal_turn_had_tool_calls = turn_messages_have_tool_activity(agent_result.get("messages"), int(agent_result.get("history_offset") or 0))` (mirroring `event._streamed_final_response` at `gateway/run_turn_persistence.py:832`).
   - `gateway/run_goals.py::_turn_had_tool_calls(agent_result=None, event=None)` resolves tool activity in deterministic 3-tier order: (1) `agent_result` dict directly, (2) `event._goal_turn_had_tool_calls`, (3) `execution_result.get()`. Both owner-captured and standalone non-owner messaging adapter turns preserve tool-activity signal.

### Explicit Verification of Remaining Spec Checks `(c)` and `(d)`

- **(c) Desktop `i18n` locale coverage — PASS**: All 9 bundled locales in `apps/desktop/src/i18n/catalog.ts` (`en`, `zh`, `zh-hant`, `ja`, `ar`, `ru`, `fr`, `de`, `es`) plus `types.ts` are explicitly covered with matching 1-arg `waitBridge: (target: string) => string` signature (`es.ts` explicit annotation style noted in `design.md:237`).
- **(d) Judge feedback phrasing & prefix invariant — PASS**: `design.md:68-73` renders `Judge feedback on your last turn (why the goal is not yet complete):\n{bounded}\n\n` immediately after `"[Continuing toward your standing goal]\nGoal: {goal}\n\n"`, satisfying the Commander's requirement while keeping lines 1–2 verbatim for `gateway/run_busy.py:322::_is_goal_continuation_event()` and `evals/postmortem/forensics/goal_loop.py:34`, and keeping `CONTINUATION_PROMPT_*_TEMPLATE` format keys intact (`tests/gateway/test_goal_status_notice.py:37`).

---

## Stage 1C Semantic Security & Ordering Checklist

1. **Choke-point & Turn-Budget Ordering (`hermes_cli/goals.py`)**: PASS — `is_failed_turn_fallback_text(last_response)` runs strictly before `state.turns_used += 1` (`L1873`), `_check_gates()`, and `judge_goal()`. Stagnation checks run after parse/transport failure checks and before `state.turns_used >= state.max_turns`.
2. **Wait Fall-Through Ordering (`design.md:30, 116`)**: PASS (Hardening #1 resolved) — Stagnation resets on judge `wait` strictly inside `if parked is not None:`, not when `_apply_wait_directive()` returns `None` and falls through to `continue`.
3. **Log & Persistence Privacy (`gateway/AGENTS.md`)**: PASS — `last_response_hash`, `last_response_fingerprint`, and `last_reason_hash` store non-reversible SHA-256 digests only; zero raw assistant/user text is added to `state_meta` or INFO+ logs.
4. **Wire-Contract Strictness (`tui_gateway/contracts/config_free_tier_control.py`, `apps/desktop/src/store/session-control.ts`)**: PASS (Hardening #2 resolved) — `WaitBarrierBridge(Result)` enforces `extra="forbid"` and discriminator `"type"`, and Desktop `parseWaitBarrier()` rejects empty/whitespace-only `target` (`value.target.trim().length > 0`).

---

## Verification Evidence (Independent Round 2 Execution)

- **OpenSpec Strict Validation**:
  - Command: `Set-Location O:/workspaces/oss/hermes-agent; & 'C:\nvm4w\nodejs\openspec.cmd' validate fix-goal-loop-stagnation-and-wait-barrier --strict --json`
  - Result: exit `0`, `{"items":[{"id":"fix-goal-loop-stagnation-and-wait-barrier","type":"change","valid":true,"issues":[]}],"summary":{"totals":{"items":1,"passed":1,"failed":0}}}`
- **Governance Proof Validator**:
  - Command: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E O:/workspaces/.agents/plugins/hermes-governance/core/proof_validator.py --tasks O:/workspaces/oss/hermes-agent/openspec/changes/fix-goal-loop-stagnation-and-wait-barrier/tasks.md --mode enforce --json`
  - Result: exit `0`, `{"ok":true,"mode":"enforce","tasks_checked":9,"findings":[]}`
