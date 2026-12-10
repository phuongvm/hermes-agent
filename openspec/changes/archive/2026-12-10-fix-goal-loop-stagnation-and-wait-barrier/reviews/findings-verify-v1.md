# Phase 3 Independent Implementation Review — `fix-goal-loop-stagnation-and-wait-barrier`

Verdict: APPROVED

- **Candidate Commit**: `27d35312188294b061716a5b08b7ab3faefe58bc`
- **Worktree**: `O:/workspaces/.worktrees/wt-fix-goal-loop-stagnation-and-wait-barrier` (branch `fix/goal-loop-stagnation-and-wait-barrier`, base `c287b188ea99ef9c1e11d0cab567dfdab9f4e7f3`)
- **Primary Checkout (`O:/workspaces/oss/hermes-agent`)**: `main`, clean (`git diff --quiet HEAD` exit `0`)
- **Diff Summary**: 27 files changed, `+1390 / -62`, `git diff --check` exit `0`, 9/9 tasks checked `[x]` in `tasks.md`
- **Summary**: Independent line-by-line diff audit, blast-radius caller check, and full multi-runtime verification (136/136 Python pytest, 69/69 Desktop Vitest + typecheck, 1/1 Ink TUI `build:ink` + Vitest + typecheck, `scripts/check --only health`, `openspec validate --strict`, and `proof_validator.py`) all pass with exit `0` and **zero BLOCKERs**.

---

## Axis 0 — Objective & YAGNI Fit

- **Status**: PASS
- **Evaluation**: All 27 changed files map strictly to the four approved slices in `proposal.md` (`judge_feedback` injection, `N=3` stagnation breaker + tool-activity wiring, fallback error/interruption judge skip, and `WaitBarrierBridge` wire contract + TS/OpenRPC + Desktop/i18n/TUI). No unrequested `config.yaml` keys, no core/plugin crossings, no schema drift in `bridge_correlations.py`, and primary checkout untouched.

---

## Axis 1 — Standards, Code Quality & Blast-Radius Audit

- **Status**: PASS (0 `BLOCKER`s; 1 `NON-BLOCKING HARDENING` note)
- **Fowler Smells & Repo Conventions**:
  - `apps/desktop/src/store/session-control.ts`: Decomposed `parseWaitBarrier()` into per-type helpers (`parseUntilWaitBarrier`, `parseSessionWaitBarrier`, `parsePidWaitBarrier`, `parseBridgeWaitBarrier`) dispatched via `WAIT_BARRIER_PARSERS` table (`Object.hasOwn` lookup, avoiding condition ladders per `AGENTS.md`).
  - `apps/desktop/src/app/chat/composer/status-stack/session-control-goal.tsx`: Extracted typed `formatWaitBarrierDetail()` switch helper (`WaitBarrierCopy` interface).
  - `agent/turn_failure_copy.py`: Shared `_FALLBACK_BOUNDARY_NOTICES` tuple across `untyped_failed_turn_display_kind()` (`L100`) and `is_failed_turn_fallback_text()` (`L105-115`).
  - `hermes_cli/goals.py:1` and `gateway/run_turn.py:1`: Added explicit `# health: allow FILE_LINES -- ...` waivers for pre-existing `> 2000`-line files; `scripts/check --only health` passed (`0 blocking, 0 advisory`).
- **`tests/AGENTS.md` Compliance (`tests/hermes_cli/test_goal_loop_resilience.py`, 853 lines)**:
  - Zero `time.sleep` / `asyncio.sleep` calls (`HX013` clean).
  - Zero source-reading or change-detector tests (tests exercise real `GoalManager`, `GatewayRunner`, `CLILoopsMixin`, `_is_successful_goal_turn`, `invoke`, and Pydantic contract models).
  - Proper `isolated_hermes_home` fixture overriding both `Path.home` and `HERMES_HOME` with `goals._DB_CACHE.clear()`.
- **Blast-Radius Caller Compatibility**:
  - `hermes_cli/loops.py:588` (`LoopManager.complete_tick` calling `judge_goal`): checks `verdict == "done"` and `verdict == "blocked"`; a `"skipped"` verdict safely falls through to normal cap/reschedule without stopping or mis-grading.
  - `hermes_cli/kanban.py:861` (`_goal_mode_handoff_rejection` calling `judge_goal`): returns `("skipped", reason)` on fallback copy, causing `_goal_gate_error` (`L891`) to reject the handoff instead of accepting a failure notice as `done`.
  - `hermes_cli/goal_command.py:53` (`_resume`): zero-arg `mgr.next_continuation_prompt()` emits the standard continuation prompt with no stale judge feedback.
  - `gateway/run_busy.py:322` (`_is_goal_continuation_event`): verified matching against plain, contract, and subgoal prompts with injected judge feedback.
- **[NON-BLOCKING HARDENING]**:
  - None blocking; note that `hermes_cli/goals.py:1583` (`mark_done()`) also calls `state.reset_stagnation()`, which is consistent with `verdict == "done"` inside `evaluate_after_turn()`.

---

## Axis 2 — Spec Fidelity Verification

- **Status**: PASS
- **`specs/goal-loop-resilience/spec.md`**:
  - **Item 1 (Judge Feedback Injection)**: `_JUDGE_FEEDBACK_MAX_CHARS = 500`, `_render_judge_feedback_block()`, `_inject_judge_feedback()`, `GoalManager.next_continuation_prompt(*, judge_feedback=None)` (`hermes_cli/goals.py:978-996, 2160-2180`). Preserves `[Continuing toward your standing goal]\nGoal: {goal}` lines 1–2 and original template placeholders; omits feedback on parse/transport failures and zero-arg calls.
  - **Item 2 (`N=3` Stagnation Circuit-Breaker)**: `DEFAULT_MAX_CONSECUTIVE_STAGNANT_TURNS = 3`, non-reversible `GoalState` fields (`consecutive_stagnant_turns`, `last_response_hash`, `last_response_fingerprint`, `last_reason_hash`) with backward-compatible `from_json()` (`L605-653`). `_response_stagnation_fingerprint()` uses Unicode non-digit/non-punctuation word-bigram hashes (`<= 64` 8-hex digests, min 3 shingles, Jaccard `>= 0.80`); `last_reason_hash` catches repeated identical judge reasons; `evaluate_after_turn()` pauses cleanly at `N=3` before `turns_used >= max_turns` with signal-labeled reason/message; resets on `set`, `set_contract`, `resume`, `mark_done`, `add_subgoal`, `add_gate`, `authorize_new_user_prompt`, bridge wait, `if parked is not None:` judge wait (preserving unobservable PID fall-through), and `done`. All 4 caller surfaces (`gateway/run_turn.py:227-233` + `gateway/run_goals.py:482-503` 3-tier `_turn_had_tool_calls`, `tui_gateway/prompt_turn.py:412-422`, `hermes_cli/cli_loops_mixin.py:898-902`, `hermes_cli/gateway_automation.py:170-175` + `gateway/session_viewer_automation.py:100-104`) wired cleanly.
  - **Item 3 (Fallback Notice Judge Skip)**: `agent/turn_failure_copy.py:105-115` (`is_failed_turn_fallback_text`) matches exact stripped or `\n\n`-appended canonical notices without matching inline prose; choke-point guards in `judge_goal()` (`hermes_cli/goals.py:1259-1260`) and `evaluate_after_turn()` (`L2005-2006`, before `turns_used += 1`) return `"skipped"` with zero turns/LLM calls; `gateway/run_goals.py:434-447, 469-480` checks `failed`, `interrupted`, non-handoff `completed is False`, and `is_failed_turn_fallback_text(final_text)` while still releasing `/loop` ticks with `""`; `tui_gateway/prompt_turn.py:82-83` and `hermes_cli/cli_loops_mixin.py:888` skip fallback notices.
- **`specs/session-control-wait-barrier/spec.md`**:
  - **Item 4 (`'bridge'` Wait Barrier)**: `WaitBarrierBridge` added to `tui_gateway/contracts/config_free_tier_control.py:744-768`; `apps/shared/src/gateway-contract.generated.ts` and `gateway-contract.openrpc.json` regenerated and byte-verified by `test_generated.py`; Desktop `SessionControlWaitBarrier` and `parseBridgeWaitBarrier()` (`apps/desktop/src/store/session-control.ts`) accept valid payloads and reject empty/whitespace `target`, non-finite `until_at`, missing keys, and extra keys; `session-control-goal.tsx` renders bridge target + deadline + reason; `waitBridge` added across `types.ts`, `en.ts`, and all 8 locale overlays (`ar_chat.ts`, `de.ts`, `es.ts`, `fr.ts`, `ja.ts`, `ru.ts`, `zh.ts`, `zh-hant_chat.ts`); Ink TUI `ui-tui/src/__tests__/goalBar.test.tsx` pins `on bridge <target>`.

---

## Independent Verification Evidence (All Commands Run on `27d35312188294b061716a5b08b7ab3faefe58bc`, Exit `0`)

1. **Python 13-File Regression Suite** (`HERMES_GOVERNANCE_AUDIT_DISABLE=1`, isolated `HERMES_HOME`/`HERMES_TEST_SANDBOX_HOME`/`TEMP`/`TMP`/`--basetemp`):
   - Command: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider --basetemp=O:/workspaces/.worktrees/pytest-tmp/rev-basetemp -q tests/hermes_cli/test_goal_loop_resilience.py tests/hermes_cli/test_goals.py tests/test_goal_release_state_machine.py tests/hermes_cli/test_goal_bridge_wait_barrier.py tests/gateway/test_goal_continuation_drain.py tests/gateway/test_goal_verdict_send.py tests/gateway/test_goal_resume_restart.py tests/gateway/test_goal_status_notice.py tests/gateway/test_session_viewer_automation.py tests/tui_gateway/contracts/test_generated.py tests/gateway/test_canonical_wire_contract.py tests/tui_gateway/test_goal_command.py tests/tui_gateway/test_session_control.py`
   - Output: **`136 passed in 67.87s (0:01:07)`**, exit `0`.
2. **Desktop Vitest + Typecheck** (PM `node v26.12.1`, `pnpm 12.15.0` in `apps/desktop`):
   - `pnpm exec vitest run src/store/session-control.test.ts src/app/chat/composer/status-stack/session-control.test.tsx src/i18n/catalog-completeness.test.ts`: **`3 passed (3)`, `69 passed (69)`** (`29 + 30 + 10`), exit `0`.
   - `pnpm run typecheck` (`node scripts/typecheck.mjs`): exit `0`.
3. **Ink TUI Build, Vitest + Typecheck** (PM `node v26.12.1`, `pnpm 12.15.0` in `ui-tui`):
   - `pnpm run build:ink` (`esbuild src/entry-exports.ts` -> `dist\entry-exports.js`): exit `0`.
   - `pnpm exec vitest run src/__tests__/goalBar.test.tsx`: **`1 passed (1)`**, exit `0`.
   - `pnpm run typecheck` (`node ../scripts/build/run-tsrs.mjs --noEmit -p tsconfig.json`): exit `0`.
4. **Code Health & Diff Hygiene**:
   - `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E scripts/check --only health`: `25 files vs c287b188ea99: 0 blocking, 0 advisory`, exit `0`.
   - `git -C O:/workspaces/.worktrees/wt-fix-goal-loop-stagnation-and-wait-barrier diff --check c287b188ea99ef9c1e11d0cab567dfdab9f4e7f3..HEAD`: exit `0`.
   - `git -C O:/workspaces/oss/hermes-agent diff --quiet HEAD` (primary on `main`): exit `0`.
5. **OpenSpec & Governance Proof Gate**:
   - `C:\nvm4w\nodejs\openspec.cmd validate fix-goal-loop-stagnation-and-wait-barrier --strict --json`: `valid=true, issues=[]`, exit `0`.
   - `proof_validator.py --tasks O:/workspaces/oss/hermes-agent/openspec/changes/fix-goal-loop-stagnation-and-wait-barrier/tasks.md --mode enforce --json`: `ok=true, findings=[]` (0 unchecked tasks remaining), exit `0`.
