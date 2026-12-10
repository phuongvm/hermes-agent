# Design: Fix Goal Loop Stagnation, Judge Feedback Blindness, Fallback Judging, and Bridge Wait-Barrier Wire Contract

## 1. Architectural Overview & Deep-Module Strategy (`codebase-design`)

All four defects stem from leaky seams where state or classification rules were split across surfaces instead of concentrated behind narrow, high-leverage **Interfaces**:

1. **Standing-goal continuation & stagnation control (`hermes_cli/goals.py`)**: `GoalManager` already owns `GoalState` persistence, quality gates, bridge wait barriers, parse/transport auto-pause breakers, and continuation prompt rendering. Deepening `GoalManager` with (a) bounded judge-feedback injection inside `next_continuation_prompt()`, (b) the `N=3` stagnation circuit-breaker + `turn_messages_have_tool_activity()` helper, and (c) choke-point fallback-notice skipping gives **Leverage** across all 4 call sites (Gateway, TUI Gateway, Classic CLI, Viewer Automation RPC) and **Locality** for future maintenance.
2. **Canonical fallback-notice recognition (`agent/turn_failure_copy.py`)**: `agent/turn_failure_copy.py` already owns `FAILED_TURN_NOTICE`, `PARTIAL_FAILED_TURN_NOTICE`, `AUTOMATION_INTERRUPTED_NOTICE`, and `is_max_iteration_handoff()`. Adding `is_failed_turn_fallback_text(text: Any) -> bool` directly beside those constants establishes a single source of truth consumed by 4 real adapters (Gateway, TUI Gateway, Classic CLI, and `GoalManager`) — passing both the **Two-Adapter Seam Rule** and **The Deletion Test**.
3. **Wire-contract single source of truth (`tui_gateway/contracts/config_free_tier_control.py`)**: Declaring `WaitBarrierBridge` in Python and regenerating `apps/shared/src/gateway-contract.{generated.ts,openrpc.json}` via `scripts/gen_gateway_contracts.py` lets `tsc` and strict parsers enforce the exact 4-variant discriminated union across backend, Desktop, and Ink TUI.

---

## 2. End-to-End Flow & State-Machine Diagrams

### 2.1 Post-Turn Guard, Judge Feedback & Stagnation Circuit-Breaker

```mermaid
flowchart TD
    A["Turn completes on Gateway / TUI Gateway / Classic CLI / Viewer RPC"] --> B{"Surface guard:\nfailed OR interrupted OR\nnon-handoff completed==False OR\nis_failed_turn_fallback_text(text)?"}
    B -- "Yes" --> C["Skip goal hook (0 turns, 0 LLM);\nGateway still releases /loop tick with ''"]
    B -- "No" --> D["Derive turn_had_tool_calls via\nturn_messages_have_tool_activity(messages, history_offset)"]
    D --> E["GoalManager.evaluate_after_turn(last_response, ..., turn_had_tool_calls=...)"]
    E --> F{"Active & not waiting?"}
    F -- "No" --> G["Return inactive / waiting (0 turns burned)"]
    F -- "Yes" --> H{"Choke point:\nis_failed_turn_fallback_text(last_response)?"}
    H -- "Yes" --> I["Return skipped (0 turns burned, 0 LLM)"]
    H -- "No" --> J["turns_used += 1; run gates -> bridge correlation wait check"]
    J --> K["judge_goal(...) -> (verdict, reason, parse_failed, wait_directive, transport_failed)"]
    K --> L{"verdict"}
    L -- "confirmed wait park / done" --> M["Reset stagnation (only inside parked is not None for wait);\napply wait or mark done"]
    L -- "blocked" --> N["Auto-pause (judged unachievable)"]
    L -- "continue (or unobservable wait fall-through)" --> O{"parse_failed OR transport_failed?"}
    O -- "Yes" --> P["Update parse/transport counters only (do not touch stagnation);\ncheck parse>=3 / transport>=5; omit judge_feedback"]
    O -- "No" --> Q["Compute resp_hash, resp_fp (<=64 shingle hashes), reason_hash;\nstagnant = (turn_had_tool_calls is False) OR near_dup_reply OR repeated_reason"]
    Q --> R["consecutive_stagnant_turns = (+1 if stagnant else 0);\nupdate last_response_hash, last_response_fingerprint, last_reason_hash"]
    R --> S{"consecutive_stagnant_turns >= 3?"}
    S -- "Yes" --> T["Auto-pause (stagnation breaker) with actionable guidance"]
    S -- "No" --> U{"turns_used >= max_turns?"}
    U -- "Yes" --> V["Auto-pause (turn budget exhausted)"]
    U -- "No" --> W["next_continuation_prompt(judge_feedback=reason)\nPreserves '[Continuing toward your standing goal]\\nGoal:'"]
```

### 2.2 `'bridge'` Wait-Barrier Wire Contract Propagation

```mermaid
flowchart LR
    M["tui_gateway/methods_session_control.py\n_extract_wait_barrier()"] --> C["tui_gateway/contracts/config_free_tier_control.py\nWaitBarrierBridge + GoalSnapshot.wait_barrier"]
    C --> G["scripts/gen_gateway_contracts.py"]
    G --> TS["apps/shared/src/gateway-contract.generated.ts\n+ gateway-contract.openrpc.json"]
    TS --> DS["apps/desktop/src/store/session-control.ts\nSessionControlWaitBarrier + parseWaitBarrier()"]
    DS --> UI["apps/desktop/.../session-control-goal.tsx\n+ apps/desktop/src/i18n/{types,en,*}.ts"]
    TS --> TUI["ui-tui/src/app/goalStatus.ts\n'on bridge <target>'"]
```

---

## 3. Detailed Seam Specifications

### 3.1 Item 1 — Judge Feedback Injection (`hermes_cli/goals.py`)

- **Constants & Pure Helpers**:
  - `_JUDGE_FEEDBACK_MAX_CHARS = 500`
  - `_CONTINUATION_HEADER_PREFIX = "[Continuing toward your standing goal]\n"`
  - `_render_judge_feedback_block(judge_feedback: Optional[str]) -> str`:
    - Collapse whitespace via `cleaned = " ".join(str(judge_feedback or "").split())`.
    - Return `""` if `not cleaned`.
    - Bound with `bounded = _truncate(cleaned, _JUDGE_FEEDBACK_MAX_CHARS)`.
    - Return `f"Judge feedback on your last turn (why the goal is not yet complete):\n{bounded}\n\n"`.
  - `_inject_judge_feedback(prompt: str, goal: str, judge_feedback: Optional[str]) -> str`:
    - Compute `block = _render_judge_feedback_block(judge_feedback)`.
    - If `not block`: return `prompt` verbatim.
    - Let `header = f"[Continuing toward your standing goal]\nGoal: {goal}\n\n"`.
    - If `prompt.startswith(header)`: return `header + block + prompt[len(header):]`.
    - Otherwise return `prompt` unchanged (fail-safe guard ensuring `RELEASE_READY` or unexpected headers are never mangled).
- **Backward Compatibility**:
  - `CONTINUATION_PROMPT_TEMPLATE`, `CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE`, and `CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE` keep their exact existing format placeholders (`{goal}`, `{contract_block}`, `{subgoals_block}`), preserving direct callers like `tests/gateway/test_goal_status_notice.py:37` (`CONTINUATION_PROMPT_TEMPLATE.format(goal=goal)`).
  - `GoalManager.next_continuation_prompt(self, *, judge_feedback: Optional[str] = None) -> Optional[str]` defaults `judge_feedback=None`, preserving zero-arg callers (`goal_command.py:53`, `run_goals.py:736`, `cli_loops_mixin.py:735`, `prompt_turn.py:125`, `gateway_automation.py:96`, `test_goals.py:137`).
  - Lines 1–2 of the output remain verbatim `"[Continuing toward your standing goal]\nGoal: {goal}"`, preserving `gateway/run_busy.py:322::_is_goal_continuation_event()` and `evals/postmortem/forensics/goal_loop.py:34`.
  - In `evaluate_after_turn()` (`hermes_cli/goals.py:1974`), pass `judge_feedback=reason if (not parse_failed and not transport_failed and reason and reason.strip()) else None`.

### 3.2 Item 2 — Stagnation Circuit-Breaker (`N=3`)

- **Core State & Helpers (`hermes_cli/goals.py`)**:
  - Constants:
    - `DEFAULT_MAX_CONSECUTIVE_STAGNANT_TURNS = 3`
    - `_STAGNATION_FINGERPRINT_MAX_SHINGLES = 64`
    - `_STAGNATION_NEAR_DUP_MIN_SHINGLES = 3` (prevents 1–2 word replies like `"step 1"` vs `"step 2"` from colliding while catching real stalled replies)
    - `_STAGNATION_NEAR_DUP_THRESHOLD = 0.80` (Jaccard similarity over hashed word-bigram shingles)
  - `GoalState` additions (strictly non-reversible digests — zero raw assistant/user text persisted):
    - `consecutive_stagnant_turns: int = 0` (added to `ints` tuple in `GoalState.from_json()` at `L592`).
    - `last_response_hash: Optional[str] = None` (16-hex SHA-256 of normalized response; legacy rows default to `None`).
    - `last_response_fingerprint: list[str] = field(default_factory=list)` (sorted, deduplicated, bounded `<= 64` 8-hex SHA-256 hashes of normalized word bigrams; legacy rows default to `[]`).
    - `last_reason_hash: Optional[str] = None` (16-hex SHA-256 of normalized judge reason; legacy rows default to `None`).
  - Pure Helpers:
    - `_response_stagnation_hash(text: str) -> str`:
      `normalized = " ".join(str(text or "").lower().split())` -> `hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]` (empty string returns `""`).
    - `_response_stagnation_fingerprint(text: str) -> list[str]`:
      - Extract Unicode word tokens excluding digits/punctuation: `tokens = re.findall(r"[^\W\d_]+", str(text or "").lower(), re.UNICODE)` (strips step counters, timestamps, bullet symbols, and punctuation noise).
      - Build unique word bigrams (`f"{tokens[i]} {tokens[i + 1]}"`) if `len(tokens) >= 2`, else unique unigrams.
      - Hash each shingle with `hashlib.sha256(s.encode("utf-8")).hexdigest()[:8]`, sort deduplicated hashes, and keep `[:_STAGNATION_FINGERPRINT_MAX_SHINGLES]`.
    - `_responses_are_near_duplicate(prev_hash: Optional[str], cur_hash: str, prev_fp: Sequence[str], cur_fp: Sequence[str]) -> bool`:
      - Exact normalized equality: return `True` if `prev_hash and cur_hash and prev_hash == cur_hash`.
      - Near-duplicate shingle Jaccard: if `min(len(prev_fp), len(cur_fp)) >= _STAGNATION_NEAR_DUP_MIN_SHINGLES`, compute `len(set(prev_fp) & set(cur_fp)) / len(set(prev_fp) | set(cur_fp))` and return `similarity >= _STAGNATION_NEAR_DUP_THRESHOLD`.
      - Else return `False`.
    - `turn_messages_have_tool_activity(messages: Any, history_offset: int = 0) -> Optional[bool]`:
      - If `not isinstance(messages, (list, tuple))` or `not messages`: return `None`.
      - Compression-safe turn slicing (mirrors `gateway/media_repair.py::_current_turn_messages`):
        - If `history_offset > 0` and `len(messages) >= history_offset`: `turn_msgs = messages[history_offset:]`.
        - Else locate the last index `i` where `isinstance(messages[i], dict) and messages[i].get("role") == "user"`; if found, `turn_msgs = messages[i:]`, else `turn_msgs = messages`.
      - Return `True` if any `m` in `turn_msgs` is a dict with `m.get("role") in ("tool", "function")` or `(m.get("role") == "assistant" and bool(m.get("tool_calls")))`, else `False`.
  - `GoalState.reset_stagnation()` method: resets `consecutive_stagnant_turns = 0`, `last_response_hash = None`, `last_response_fingerprint = []`, and `last_reason_hash = None`.
  - Reset sites:
    - `GoalManager.set()` (fresh `GoalState`), `GoalManager.resume()`, `GoalManager.add_subgoal()`, `GoalManager.add_gate()`, `GoalManager.set_contract()`, and `GoalManager.authorize_new_user_prompt()` (a fresh human prompt breaks any prior assistant stagnation streak and preserves `tests/test_goal_release_state_machine.py:527-560`).
    - Inside `evaluate_after_turn()`:
      - On bridge-wait park (`open_bridge_corrs`): call `state.reset_stagnation()` before saving/returning.
      - On judge `wait` verdict (`L1931-1934`): call `state.reset_stagnation()` and `self._save()` **strictly inside `if parked is not None:`** (NOT when `_apply_wait_directive` returns `None` for an unobservable/exited PID and falls through to `continue`!).
      - On `verdict == "done"`: call `state.reset_stagnation()` before saving/returning.
  - Stagnation update inside `evaluate_after_turn(..., turn_had_tool_calls: Optional[bool] = None)`:
    - Runs on valid `continue` (including unobservable `wait` fall-through) strictly when `not parse_failed and not transport_failed`.
    - `resp_hash = _response_stagnation_hash(last_response)`
    - `resp_fp = _response_stagnation_fingerprint(last_response)`
    - `reason_hash = _response_stagnation_hash(reason) if (reason and reason.strip()) else None`
    - Evaluate all three stagnation signals:
      - `no_tools = (turn_had_tool_calls is False)`
      - `near_dup_reply = _responses_are_near_duplicate(state.last_response_hash, resp_hash, state.last_response_fingerprint, resp_fp)`
      - `repeated_reason = bool(state.last_reason_hash and reason_hash and reason_hash == state.last_reason_hash)`
      - `is_stagnant = no_tools or near_dup_reply or repeated_reason`
    - `state.consecutive_stagnant_turns = (state.consecutive_stagnant_turns + 1) if is_stagnant else 0`
    - `state.last_response_hash = resp_hash`
    - `state.last_response_fingerprint = resp_fp`
    - `state.last_reason_hash = reason_hash`
    - Check breaker **after** `consecutive_transport_failures` / `consecutive_parse_failures` checks and **before** `state.turns_used >= state.max_turns`:
      - If `state.consecutive_stagnant_turns >= DEFAULT_MAX_CONSECUTIVE_STAGNANT_TURNS`:
        format active signals (`signals = ", ".join(s for flag, s in ((no_tools, "no tool activity"), (near_dup_reply, "repeated/near-duplicate reply"), (repeated_reason, "repeated judge reason")) if flag) or "no observable progress"`) and call `self._pause_decision(f"no observable progress for {n_stag} consecutive turns ({signals})", "continue", reason, f"⏸ Goal paused — no observable progress for {n_stag} consecutive turns ({signals}): {reason}. Provide guidance and use /goal resume to continue, or /goal clear to stop.")`.
- **Surface Wiring (All 4 Call Sites)**:
  1. `gateway/run_turn.py` + `gateway/run_goals.py` (works for BOTH owner-captured sessions AND standalone non-owner messaging adapters where `execution_result.get()` is `None`):
     - In `gateway/run_turn.py::_handle_message_with_agent` (mirroring `event._streamed_final_response` at `gateway/run_turn_persistence.py:832`), when `event is not None and isinstance(agent_result, dict) and "messages" in agent_result`, stash:
       `event._goal_turn_had_tool_calls = turn_messages_have_tool_activity(agent_result.get("messages"), int(agent_result.get("history_offset") or 0))`
     - In `gateway/run_goals.py`, add `_turn_had_tool_calls(agent_result: Any = None, event: Any = None) -> Optional[bool]` with 3-tier resolution order:
       1. `agent_result` dict directly (`if isinstance(agent_result, dict) and "messages" in agent_result`) -> `turn_messages_have_tool_activity(...)`.
       2. `getattr(event, "_goal_turn_had_tool_calls", None)` (`if isinstance(stashed, bool): return stashed`).
       3. Fallback to `execution_result.get()` (`captured.get("terminal_result", captured.get("result"))`).
     - In `_run_post_turn_hooks()`: compute `turn_had_tool_calls = self._turn_had_tool_calls(agent_result=agent_result, event=event)` and pass it into `_post_turn_goal_continuation(..., turn_had_tool_calls=turn_had_tool_calls)` (optional kwarg defaulting to `None` on `_post_turn_goal_continuation`).
  2. `tui_gateway/prompt_turn.py:410`:
     - In `_handle_goal_after_turn()`, compute `turn_had_tool_calls = turn_messages_have_tool_activity(result.get("messages"), int(result.get("history_offset") or 0)) if isinstance(result, dict) and "messages" in result else None` and pass to `goal_mgr.evaluate_after_turn(...)`.
  3. `hermes_cli/cli_loops_mixin.py:897`:
     - In `_maybe_continue_goal_after_turn()`, compute `turn_had_tool_calls = turn_messages_have_tool_activity(getattr(self, "conversation_history", None))` and pass to `mgr.evaluate_after_turn(...)`.
  4. `hermes_cli/gateway_automation.py:170` + `gateway/session_viewer_automation.py:92-101`:
     - `GatewayGoalManager.evaluate_after_turn(..., turn_had_tool_calls=None)` passes `turn_had_tool_calls=turn_had_tool_calls` in `_rpc` kwargs when `turn_had_tool_calls is not None` (keeps wire calls lean and backward-compatible with older gateways).
     - `gateway/session_viewer_automation.py::_special` forwards `turn_had_tool_calls=kwargs.get("turn_had_tool_calls")` (if `isinstance(..., bool)` else `None`) into `mgr.evaluate_after_turn(...)`.

### 3.3 Item 3 — Fallback Error / Interruption Notice Skip

- **Single Authority Predicate (`agent/turn_failure_copy.py`)**:
  - Add tuple `_FALLBACK_BOUNDARY_NOTICES = (FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE, AUTOMATION_INTERRUPTED_NOTICE)`.
  - Add `is_failed_turn_fallback_text(text: Any) -> bool`:
    ```python
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    return any(
        stripped == notice or stripped.endswith(f"\n\n{notice}")
        for notice in _FALLBACK_BOUNDARY_NOTICES
    )
    ```
  - Also reuse `_FALLBACK_BOUNDARY_NOTICES` in `untyped_failed_turn_display_kind()` (`L92-99`) so there is zero drift.
- **Choke-Point Protection (`hermes_cli/goals.py`)**:
  - In `judge_goal()` (`L1133`): right after `if not last_response.strip():`, check `if is_failed_turn_fallback_text(last_response): return "skipped", "fallback error/interruption notice (not evaluated)", False, None, False`.
  - In `GoalManager.evaluate_after_turn()` (`L1871`, strictly **before** `state.turns_used += 1` at `L1873`):
    ```python
    if is_failed_turn_fallback_text(last_response):
        return _decision(state.status, False, None, "skipped", "fallback error/interruption notice", "")
    ```
- **Surface Parity Hardening**:
  - `gateway/run_goals.py`:
    - Harden `_turn_failed()` (`L462-468`):
      ```python
      @staticmethod
      def _turn_failed() -> bool:
          from agent.turn_failure_copy import is_max_iteration_handoff
          from gateway.session_results import execution_result
          captured = execution_result.get() or {}
          result = captured.get("terminal_result", captured.get("result"))
          if not isinstance(result, dict):
              return False
          if result.get("failed") or result.get("interrupted"):
              return True
          return result.get("completed") is False and not is_max_iteration_handoff(result)
      ```
    - In `_run_post_turn_hooks()` (`L434`):
      `failed = self._turn_failed() or is_failed_turn_fallback_text(final_text)`
      This preserves L438-447: `_post_turn_goal_continuation` is skipped cleanly, while `_post_turn_loop_completion` still runs with `final_response=""` so `/loop` ticks release without wedging.
  - `tui_gateway/prompt_turn.py:73-86`:
    - In `_is_successful_goal_turn(result, status, raw)`: return `False` when `is_failed_turn_fallback_text(raw)`.
  - `hermes_cli/cli_loops_mixin.py:886-888`:
    - In `_maybe_continue_goal_after_turn()`: return early when `is_failed_turn_fallback_text(last_response)`.

### 3.4 Item 4 — `'bridge'` Wait Barrier End-to-End Contract & Clients

- **Python Contract (`tui_gateway/contracts/config_free_tier_control.py:732-760`)**:
  - Add:
    ```python
    class WaitBarrierBridge(Result):
        type: Literal["bridge"]
        target: str
        until_at: float
        reason: str = ""
    ```
  - Update `GoalSnapshot.wait_barrier`:
    ```python
    wait_barrier: WaitBarrierUntil | WaitBarrierTarget | WaitBarrierBridge | None = Field(
        default=None, discriminator="type"
    )
    ```
  - Export `WaitBarrierBridge` cleanly if module `__all__` exists (verify during apply).
- **Contract Generation**:
  - Run `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E scripts/gen_gateway_contracts.py` inside the isolated worktree to update:
    - `apps/shared/src/gateway-contract.generated.ts`
    - `apps/shared/src/gateway-contract.openrpc.json`
  - Verified by `tests/tui_gateway/contracts/test_generated.py`.
- **Desktop Store (`apps/desktop/src/store/session-control.ts`)**:
  - Add `| { reason: string; target: string; type: 'bridge'; until_at: number }` to `SessionControlWaitBarrier` (`L32-36`).
  - Add `'bridge'` branch to `parseWaitBarrier()` (`L229-271`) requiring exact fields `['type', 'target', 'until_at', 'reason']`, non-empty non-whitespace string `target` (`typeof value.target === 'string' && value.target.trim().length > 0`), finite number `until_at`, and string `reason`.
- **Desktop Goal Card & Complete i18n (`session-control-goal.tsx` + `apps/desktop/src/i18n/*`)**:
  - In `apps/desktop/src/app/chat/composer/status-stack/session-control-goal.tsx:583-591`, add `'bridge'` rendering:
    ```tsx
    {goal.wait_barrier.type === 'bridge' &&
      (goal.wait_barrier.until_at > 0
        ? `${ctrl.waitBridge(goal.wait_barrier.target)} · ${ctrl.waitUntil(new Date(goal.wait_barrier.until_at * 1000).toLocaleTimeString())}`
        : ctrl.waitBridge(goal.wait_barrier.target))}
    ```
  - Add `waitBridge: (target: string) => string` to:
    - `apps/desktop/src/i18n/types.ts` (next to `waitPid`)
    - `apps/desktop/src/i18n/en.ts`: ``waitBridge: target => `Waiting on bridge ${target}` ``
    - `apps/desktop/src/i18n/de.ts`, `es.ts` (matching its explicit `(target: string) => ...` annotation style), `fr.ts`, `ja.ts`, `ru.ts`, `zh.ts`, `zh-hant_chat.ts`, `ar_chat.ts` (matching `waitSession` / `waitPid` phrasing and exact 1-arg signature so `catalog-completeness.test.ts` and `pnpm run typecheck` pass).
- **Ink TUI (`ui-tui/src/app/goalStatus.ts` + `ui-tui/src/__tests__/goalBar.test.tsx`)**:
  - `goalStatus.ts:47` already formats non-`'until'` barriers as ``on ${barrier.type} ${barrier.target}``; once `WaitBarrierBridge` is generated in `@hermes/shared`, TypeScript narrows it cleanly. Add a dedicated `'bridge'` test assertion in `ui-tui/src/__tests__/goalBar.test.tsx` (after `pnpm run build:ink`).

---

## 4. Risks, Edge Cases & Mitigations

| Risk / Edge Case | Mitigation |
| :--- | :--- |
| **Breaking direct `CONTINUATION_PROMPT_TEMPLATE.format(goal=...)` callers (`test_goal_status_notice.py:37`)** | Never add new `{...}` placeholders to the template constants; inject judge feedback post-format right after the `Goal: {goal}\n\n` header. |
| **Breaking `gateway/run_busy.py:322` `_is_goal_continuation_event`** | Keep lines 1–2 verbatim `"[Continuing toward your standing goal]\nGoal: {goal}"`; assert `.startswith("[Continuing toward your standing goal]\nGoal:")` in unit tests across plain, contract, and subgoal prompts with feedback. |
| **False-positive stagnation pause on existing tests that omit `turn_had_tool_calls`** | `turn_had_tool_calls` defaults to `None`; near-duplicate matching requires `>= 3` word-bigram shingles (`_STAGNATION_NEAR_DUP_MIN_SHINGLES = 3`) so short synthetic replies like `"step 1"` vs `"step 2"` do not falsely collide, and `authorize_new_user_prompt()` calls `reset_stagnation()` so multi-turn human-prompt release-state tests (`tests/test_goal_release_state_machine.py:527-560`) remain green. |
| **Non-owner messaging adapter turns where `execution_result.get()` is `None`** | `gateway/run_turn.py::_handle_message_with_agent` stashes `event._goal_turn_had_tool_calls`, and `gateway/run_goals.py::_turn_had_tool_calls(agent_result, event)` checks `agent_result` dict first, then `event._goal_turn_had_tool_calls`, then `execution_result.get()`. |
| **False-positive fallback skip when an agent discusses `FAILED_TURN_NOTICE` in prose** | `is_failed_turn_fallback_text()` matches strictly exact stripped notice or trailing `"\n\n" + notice`, never arbitrary substrings. |
| **Worktree missing untracked `node_modules` or `@hermes/ink` `dist/`** | Task 1.1 explicitly prepares the worktree JS environment (`pnpm install --frozen-lockfile --offline` if needed) and `ui-tui` proofs run `pnpm run build:ink` before Vitest. |

---

## Architecture Updates

When this change is archived (Phase 5 post-archive sync), update the following architecture references (if present in `O:/workspaces/oss/hermes-agent` and KB):

1. **Standing-Goal Resilience (`hermes_cli/goals.py`, `agent/turn_failure_copy.py`, `gateway/run_turn.py`, `gateway/run_goals.py`)**: Document the three-tier standing-goal auto-pause backstops (`consecutive_transport_failures >= 5`, `consecutive_parse_failures >= 3`, `consecutive_stagnant_turns >= 3` tracking zero tool activity via `turn_messages_have_tool_activity` / `event._goal_turn_had_tool_calls`, exact & hashed token-shingle near-duplicate assistant replies via `last_response_hash` + `last_response_fingerprint`, and repeated identical judge reasons via `last_reason_hash`), bounded judge-feedback injection in `next_continuation_prompt()` preserving the two-line `run_busy.py` prefix invariant, and single-authority `is_failed_turn_fallback_text()` guard across all four turn surfaces plus `GoalManager`.
2. **Session Control Wire Contract (`tui_gateway/contracts/config_free_tier_control.py`, Desktop, Ink TUI)**: Document `WaitBarrierBridge` (`type: "bridge"`, `target`, `until_at`, `reason`) as the fourth discriminated variant of `GoalSnapshot.wait_barrier` across Python Pydantic, generated TS/OpenRPC, Desktop strict store/UI/i18n, and Ink TUI.
3. **KB Stale-Doc Refresh Checklist (Phase 5)**: Refresh `workspaces-docs:hermes-antigravity-session-bridge` to reflect `WaitBarrierBridge` wire contract support and goal-loop stagnation/fallback guards.
