# Specification: Session Control Wait Barrier Specification

## Purpose

Defines full-stack wire-contract, code-generation, and client-rendering support for the `'bridge'` wait-barrier variant emitted when a standing goal is parked on an outbound peer bridge correlation, ensuring `session.control.read` and `session.control.update` snapshots validate cleanly and display accurately in Desktop and Ink TUI surfaces.

## Requirements

### Requirement: Wire contract supports discriminated bridge wait barriers
The session-control wire contract SHALL declare a `'bridge'` wait-barrier model carrying `type: "bridge"`, string correlation `target`, numeric `until_at`, and optional string `reason` (defaulting to `""`) within the `GoalSnapshot.wait_barrier` discriminated union, and generated TypeScript and OpenRPC contract artifacts MUST stay synchronized with the Python source of truth.

#### Scenario: SessionControlReadResult and SessionControlUpdatePayload validate active bridge wait barriers
- **WHEN** a session has an active standing goal parked on an outbound bridge correlation and `session.control.read` or `session.control.update` serializes its snapshot
- **THEN** Pydantic wire validation MUST accept `{"type": "bridge", "target": "<correlation_id>", "until_at": <float>, "reason": "<str>"}` under strict `extra="forbid"` rules
- **AND** malformed `'bridge'` barriers with unexpected extra fields, missing `target`, or non-numeric `until_at` MUST continue to fail wire validation

#### Scenario: Generated TypeScript and OpenRPC contract files match Python contract definitions
- **WHEN** the contract generator runs after adding the bridge wait-barrier schema
- **THEN** the committed TypeScript contract file and OpenRPC schema document MUST include the `WaitBarrierBridge` variant in `GoalSnapshot.wait_barrier`
- **AND** the contract-freshness test suite MUST pass byte-for-byte with zero drift

### Requirement: Desktop and Ink TUI parse and render bridge wait barriers without dropping goal state
Desktop's session-control store, goal status card, bundled localization catalogs, and Ink TUI's goal status line SHALL accept and render `'bridge'` wait barriers without dropping the parent goal snapshot or breaking locale completeness checks.

#### Scenario: Desktop store parser preserves goal snapshots with valid bridge wait barriers and rejects malformed ones
- **WHEN** Desktop receives a `SessionControlSnapshot` whose `goal.wait_barrier` has `type: "bridge"`, non-empty non-whitespace string `target`, finite numeric `until_at`, and string `reason`
- **THEN** `parseSessionControlSnapshot` MUST retain the full `goal` object with the typed `'bridge'` wait barrier instead of discarding the goal snapshot
- **AND** a `'bridge'` wait barrier with empty or whitespace-only `target`, non-finite `until_at`, missing required keys, or unknown extra keys MUST still be rejected by strict parsing

#### Scenario: Desktop goal card and all bundled locales render bridge wait-barrier status
- **WHEN** a Desktop session goal card displays a goal parked on a `'bridge'` wait barrier
- **THEN** the card MUST enter the waiting visual state, display the localized bridge wait label with the correlation target (and formatted deadline time when `until_at > 0`) plus the wait reason when present, and expose wait-barrier actions (`Resume now`, `Pause goal`)
- **AND** all bundled Desktop locale catalogs MUST define the bridge wait-barrier translation key with matching function arity so TypeScript compilation and locale completeness tests pass

#### Scenario: Ink TUI renders bridge wait barriers on the standing-goal bar
- **WHEN** Ink TUI computes the standing-goal bar line for an active goal parked on a `'bridge'` wait barrier
- **THEN** the goal bar MUST render the parked glyph and label with `on bridge <target>` and the barrier reason when present
