# Specification: Goal Loop Resilience Specification

## Purpose

Defines standing-goal continuation feedback propagation, consecutive no-progress stagnation circuit-breaking across all execution surfaces, and fail-closed suppression of goal judging on Hermes-authored failure or interruption boundary notices so autonomous goal loops remain targeted, bounded, and immune to synthetic failure loops.

## Requirements

### Requirement: Judge feedback injection in standing-goal continuation prompts
When a standing-goal judge returns a valid non-error `continue` verdict with a non-empty reason, the system SHALL inject a whitespace-normalized, length-bounded judge feedback block into the generated continuation prompt immediately after the canonical two-line goal header, while preserving compatibility with existing prefix matchers and zero-argument prompt builders.

#### Scenario: Valid continue verdict includes judge feedback across plain, contract, and subgoal prompts
- **WHEN** a standing-goal evaluation receives a valid `continue` verdict (neither parse-failed nor transport-failed) with a non-empty judge reason
- **THEN** the emitted continuation prompt MUST begin with the exact two-line prefix `[Continuing toward your standing goal]\nGoal: <goal>`
- **AND** the prompt MUST include the normalized, bounded judge feedback block immediately after the goal header across plain, completion-contract, and subgoal prompt variants
- **AND** existing continuation-event prefix matchers and forensic parsers MUST continue recognizing the prompt as a standing-goal continuation

#### Scenario: Internal judge failures and zero-argument prompt builds omit stale feedback
- **WHEN** a continuation prompt is built after a judge parse failure or transport failure, or is requested without explicit judge feedback (such as during `/goal resume`, barrier lift, bridge-timeout wake, or compression recovery)
- **THEN** the emitted continuation prompt MUST omit the judge feedback block
- **AND** direct formatting of standing-goal template constants with existing placeholder keys MUST remain backward-compatible without requiring new placeholders

#### Scenario: Overly long or multi-line judge reason is normalized and bounded
- **WHEN** a valid `continue` verdict supplies a multi-line reason exceeding the feedback character budget
- **THEN** the continuation prompt MUST collapse excess whitespace and truncate the injected feedback cleanly within the configured character limit without altering the leading goal header or system prompt

### Requirement: Stagnation circuit-breaker auto-pauses goals after three consecutive no-progress continue turns
The standing-goal manager SHALL track consecutive no-progress `continue` turns using non-sensitive response and judge-reason digests (covering zero tool activity, exact or near-duplicate assistant replies, and repeated identical judge reasons), and SHALL auto-pause the active goal once consecutive stagnant turns reach `3` before consuming further continuation turns.

#### Scenario: Three consecutive zero-tool continue turns trigger auto-pause
- **WHEN** an active standing goal receives three consecutive valid `continue` verdicts on turns that executed zero tool calls
- **THEN** turns 1 and 2 MUST continue with judge feedback while incrementing the consecutive stagnation counter to `1` and `2`
- **AND** turn 3 MUST auto-pause the goal (`status="paused"`, `should_continue=False`, `continuation_prompt=None`) with an actionable pause reason naming the stagnation signal and user-facing resume/clear guidance

#### Scenario: Tool activity with distinct output and distinct judge reason resets the stagnation counter
- **WHEN** an active standing goal has accumulated one or two consecutive stagnant turns and the next turn executes at least one tool call, produces a non-near-duplicate assistant response, and receives a distinct judge reason
- **THEN** the consecutive stagnation counter MUST reset to `0` and the goal MUST continue normally

#### Scenario: Exact or near-duplicate assistant replies across consecutive continue turns trigger auto-pause
- **WHEN** consecutive valid `continue` turns produce identical normalized responses OR near-duplicate responses with cosmetic counter/punctuation drift (hashed token-shingle similarity at or above the near-duplicate threshold, whether tool activity was reported as true or omitted by the caller)
- **THEN** each consecutive exact or near-duplicate reply MUST increment the consecutive stagnation counter without persisting raw assistant text in state metadata
- **AND** reaching `3` consecutive stagnant turns MUST auto-pause the goal before budget exhaustion

#### Scenario: Repeated identical judge reason across consecutive continue turns triggers auto-pause
- **WHEN** consecutive valid `continue` turns return the same normalized non-empty judge reason across distinct assistant replies
- **THEN** each repeated identical judge reason MUST increment the consecutive stagnation counter using a non-reversible reason digest
- **AND** reaching `3` consecutive stagnant turns MUST auto-pause the goal with a pause reason identifying the stagnation signal

#### Scenario: Non-continue verdicts, parse or transport errors, human prompt arrivals, and user control mutations preserve clean stagnation state
- **WHEN** a turn resolves to a confirmed parked `wait` barrier, `done`, or `blocked`, or fails judge parsing or transport, or when a new human user prompt is authorized, or when the user runs goal set, resume, subgoal addition, gate addition, or contract update
- **THEN** judge parse and transport failures MUST NOT increment the stagnation counter
- **AND** a fall-through unobservable `wait` directive that does not park MUST NOT reset stagnation
- **AND** confirmed `wait` park, `done`, new human prompt authorization, set, resume, subgoal addition, gate addition, and contract update MUST reset the stagnation counter to `0` and clear the prior response and judge-reason digests
- **AND** legacy persisted goal rows omitting the new stagnation fields MUST deserialize cleanly with default counter `0` and empty digests

#### Scenario: All execution surfaces report per-turn tool activity consistently
- **WHEN** a turn finishes on the messaging/local gateway (both owner-captured and standalone non-owner adapters), TUI gateway, classic CLI, or viewer automation RPC surface
- **THEN** each surface MUST derive per-turn tool activity from the current turn's messages (safe across mid-turn context compression) and pass it to standing-goal evaluation without breaking callers that omit the optional parameter

### Requirement: Skip goal judging on fallback error and interruption notices
The system SHALL detect Hermes-authored failure and interruption boundary notices and SHALL skip standing-goal judging on failed, interrupted, incomplete, or fallback-notice turns across all execution surfaces and at the central goal-manager choke point without burning turn budget or invoking the auxiliary judge model.

#### Scenario: Bare or appended canonical failure notice is skipped without judging or spending budget
- **WHEN** a turn returns any canonical Hermes boundary notice (`Your request was not processed. Send it again if you still want me to carry it out.`, partial failed-turn notice, or automation-interrupted notice) either standalone or appended after a blank-line paragraph separator (`\n\n`)
- **THEN** post-turn goal hooks and the goal manager choke point MUST skip auxiliary-model judging, return a non-continuing `skipped` decision, preserve `turns_used` and stagnation state unchanged, and enqueue zero continuation turns

#### Scenario: Gateway post-turn hook treats interrupted and non-handoff incomplete turns as failed while releasing loop ticks
- **WHEN** a gateway turn settles as interrupted, failed, non-max-iteration-handoff incomplete, or carries a canonical fallback failure notice (including turns executed outside owner result capture)
- **THEN** the gateway post-turn hook MUST skip standing-goal evaluation completely
- **AND** any active `/loop` wakeup tick awaiting completion MUST still be released with empty response text so the loop scheduler does not wedge
- **AND** a non-failed, non-interrupted max-iterations handoff turn MUST remain eligible for goal judging

#### Scenario: Real assistant prose mentioning a failure notice inline is not falsely skipped
- **WHEN** an assistant turn completes normally and quotes or discusses a failure notice string inline inside ordinary prose without ending in the canonical boundary notice paragraph
- **THEN** the fallback-notice detector MUST return false and allow normal goal judging to proceed
