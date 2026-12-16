"""Principal-anchored mission ledger for Hermes <-> Antigravity bridge workflows.

100% Python standard library only (zero imports from any Hermes package). Single writer
for `<HERMES_HOME>/bridge_missions/<sha256(session_id)[:24]>.json`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

SCHEMA_VERSION = 1
MACHINE_ORIGIN_MARKERS_VERSION = 1
MACHINE_ORIGIN_MARKERS: tuple[str, ...] = (
    "[HERMES <-> ANTIGRAVITY SESSION BRIDGE HANDOFF]",
    "[HERMES <-> HERMES OPERATOR SESSION HANDOFF]",
    "[Continuing toward your standing goal",
    "[Continuing toward this kanban task",
    "[The work looks complete, but the task is still open]",
    "[IMPORTANT: Background process",
    "[Background process ",
    "[SYSTEM NOTICE",
)

DEFAULT_ROUNDS_PER_PHASE = 3
HARD_MAX_MISSION_ROUNDS = 12
OBJECTIVE_PROJECTION_MAX_CHARS = 2000
REDACTED_TOKEN = "<REDACTED_TOKEN>"

_TRUTHY_STRINGS: frozenset[str] = frozenset({"true", "1", "yes", "on"})
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)(?!<REDACTED_TOKEN>)[A-Za-z0-9._~+/=-]+")
_KEY_KV_RE = re.compile(
    r"""(?i)((?:AGY_BRIDGE_TOKEN(?:_[A-Z0-9_]+)?|API_SERVER_KEY|HERMES_API_KEY_[A-Z0-9_]+|BW_SESSION)\s*[:=]\s*)"""
    r"""(?!['"]?vw://)(?!\\"vw://)(?!<REDACTED_TOKEN>)"""
    r"""(?:'[^'\\"\r\n]*'|\\"[^\\"\r\n]*\\"|"[^"\\\r\n]*"|[^\s'",;)}\]\\]+)"""
)
_KNOWN_TOKEN_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,})\b")

_COMMIT_LOCKS_GUARD = threading.Lock()
_COMMIT_LOCKS: dict[str, threading.Lock] = {}

_T = TypeVar("_T")


class MissionError(ValueError):
    """Structured mission invariant or state-transition error."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code)
        super().__init__(message or self.code)


@dataclass(frozen=True)
class PrincipalMessage:
    """Newest human-principal transcript message for a session."""

    db_id: int
    content: str
    timestamp: float = 0.0


@dataclass(frozen=True)
class MissionView:
    """Immutable read model returned by mission store operations."""

    mission_id: str
    status: str
    phases_total: int
    pending: tuple[tuple[int, str], ...]
    rounds_used: int
    max_mission_rounds: int
    objective_projection: str
    origin_message_db_id: int
    revision: int
    approved_scope_tier: str | None = None
    phase_labels: tuple[str, ...] = ()

    def next_pending(self) -> tuple[int, str] | None:
        return self.pending[0] if self.pending else None

    def is_complete(self) -> bool:
        return self.status == "complete" and len(self.pending) == 0

    def budget_exhausted(self) -> bool:
        return self.status == "budget_exhausted" or (
            not self.is_complete() and self.rounds_used >= self.max_mission_rounds
        )


def _commit_lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.resolve()))
    with _COMMIT_LOCKS_GUARD:
        lock = _COMMIT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _COMMIT_LOCKS[key] = lock
        return lock


def _resolve_home(hermes_home: Path | str | None = None) -> Path:
    if hermes_home is not None and str(hermes_home).strip():
        return Path(os.path.expanduser(os.path.expandvars(str(hermes_home))))
    scope_mod = sys.modules.get("hermes_scope")
    current_state = getattr(scope_mod, "current_state", None)
    if callable(current_state):
        try:
            override = getattr(current_state(), "home", None)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            override = None
        if override:
            return Path(override)
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(os.path.expanduser(os.path.expandvars(env_home)))
    suffix = os.environ.get("HERMES_DATA_DIR_SUFFIX", "")
    return Path.home() / f".hermes{suffix}"


def _session_digest(session_id: str) -> str:
    clean_sid = (session_id or "").strip()
    if not clean_sid:
        raise ValueError("session_id must be non-empty")
    return hashlib.sha256(clean_sid.encode("utf-8")).hexdigest()[:24]


def bridge_mission_file(
    session_id: str,
    *,
    hermes_home: Path | str | None = None,
) -> Path:
    return _resolve_home(hermes_home) / "bridge_missions" / f"{_session_digest(session_id)}.json"


def _bridge_correlation_file(
    session_id: str,
    *,
    hermes_home: Path | str | None = None,
) -> Path:
    return _resolve_home(hermes_home) / "bridge_correlations" / f"{_session_digest(session_id)}.json"


def scrub_mission_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    if not text:
        return text
    out = _BEARER_RE.sub(rf"\1{REDACTED_TOKEN}", text)
    out = _KEY_KV_RE.sub(rf"\1{REDACTED_TOKEN}", out)
    out = _KNOWN_TOKEN_RE.sub(REDACTED_TOKEN, out)
    for secret in secrets:
        if secret and len(secret) >= 6:
            out = out.replace(secret, REDACTED_TOKEN)
    return out


def project_objective(verbatim_content: str, *, full_sha256: str | None = None) -> tuple[str, str]:
    """Return `(scrubbed_full_text, bounded_projection)` with SHA-256 computed on verbatim content."""
    digest = full_sha256 or hashlib.sha256(verbatim_content.encode("utf-8")).hexdigest()
    scrubbed = scrub_mission_secrets(verbatim_content)
    if (
        len(scrubbed) > OBJECTIVE_PROJECTION_MAX_CHARS
        or len(verbatim_content) > OBJECTIVE_PROJECTION_MAX_CHARS
    ):
        projection = f"{scrubbed[:OBJECTIVE_PROJECTION_MAX_CHARS]}…[sha256:{digest[:12]}]"
    else:
        projection = scrubbed
    return scrubbed, projection


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_STRINGS
    return False


def _decode_mapping(raw: Any) -> Mapping[str, Any] | None:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, (str, bytes)):
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        text = text.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, Mapping) else None
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError, ValueError):
            return None
    return None


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def classify_principal_message(
    role: Any,
    content: Any,
    *,
    display_kind: Any = None,
    display_metadata: Any = None,
) -> str:
    """Classify a session transcript message as `'human_principal'` or `'machine_origin'`."""
    if str(role or "").strip().lower() != "user":
        return "machine_origin"

    if display_kind is not None and str(display_kind).strip():
        return "machine_origin"

    meta = _decode_mapping(display_metadata)
    if meta is not None:
        if _is_truthy_flag(meta.get("internal")):
            return "machine_origin"
        if meta.get("display_kind") is not None and str(meta.get("display_kind")).strip():
            return "machine_origin"
        author = _decode_mapping(meta.get("turn_author"))
        if author is not None and _is_truthy_flag(author.get("is_bot")):
            return "machine_origin"

    raw_text = _extract_message_text(content)
    normalized = raw_text.lstrip(" \t\r\n\ufeff")
    if not normalized:
        return "machine_origin"
    if normalized.startswith(MACHINE_ORIGIN_MARKERS):
        return "machine_origin"
    return "human_principal"


def select_principal_from_rows(rows: Iterable[Any]) -> PrincipalMessage | None:
    """Return the newest `human_principal` message from chronological `TranscriptRow` items."""
    seq = list(rows)
    for row in reversed(seq):
        if getattr(row, "role", None) != "user" or getattr(row, "compressed_summary", False):
            continue
        content = getattr(row, "content", None)
        verdict = classify_principal_message(
            "user",
            content,
            display_kind=getattr(row, "display_kind", None),
            display_metadata=getattr(row, "display_metadata", None),
        )
        if verdict == "human_principal":
            text = _extract_message_text(content)
            if text and text.strip():
                return PrincipalMessage(
                    db_id=int(row.id),
                    content=text,
                    timestamp=float(getattr(row, "timestamp", 0.0) or 0.0),
                )
    return None


def _read_json_doc(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
        return dict(loaded) if isinstance(loaded, Mapping) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _write_json_atomic(path: Path, doc: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    payload = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")
    last_err: OSError | None = None
    for attempt in range(4):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError as exc:  # pragma: no cover - transient Windows file lock
            last_err = exc
            time.sleep(0.01 * (attempt + 1))
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass
    if last_err is not None:
        raise last_err


def _empty_store_doc(session_id: str, ts: float) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "session_id": session_id,
        "revision": 0,
        "updated_at": ts,
        "mission": None,
        "history": [],
    }


def _cas_update_doc(
    mission_path: Path,
    session_id: str,
    transform_fn: Callable[[dict[str, Any]], tuple[dict[str, Any] | None, _T]],
    *,
    now: float | None = None,
    max_retries: int = 16,
) -> _T:
    """Compare-and-set update over `revision` with lock-protected commit verification and retry."""
    clean_sid = (session_id or "").strip()
    ts = time.time() if now is None else float(now)
    commit_lock = _commit_lock_for(mission_path)

    for _attempt in range(max_retries):
        current = _read_json_doc(mission_path)
        base_doc = copy.deepcopy(current) if current is not None else _empty_store_doc(clean_sid, ts)
        expected_rev = int(base_doc.get("revision") or 0)

        next_doc, result = transform_fn(base_doc)
        if next_doc is None:
            return result

        with commit_lock:
            disk_now = _read_json_doc(mission_path)
            disk_rev = int((disk_now or {}).get("revision") or 0)
            if disk_rev != expected_rev:
                continue
            next_doc["schema_version"] = SCHEMA_VERSION
            next_doc["session_id"] = clean_sid
            next_doc["revision"] = expected_rev + 1
            next_doc["updated_at"] = ts
            next_doc.setdefault("history", [])
            _write_json_atomic(mission_path, next_doc)
            return result

    raise MissionError("mission_cas_exhausted", f"CAS retry ceiling ({max_retries}) exceeded for {clean_sid}")


def _validate_phase_bounds(phases_total: int, max_mission_rounds: int | None) -> tuple[int, int]:
    if not isinstance(phases_total, int) or isinstance(phases_total, bool) or phases_total < 1:
        raise MissionError("invalid_mission_phase", "phases_total must be an integer >= 1")
    if max_mission_rounds is None:
        eff_max = min(DEFAULT_ROUNDS_PER_PHASE * phases_total, HARD_MAX_MISSION_ROUNDS)
    else:
        if (
            not isinstance(max_mission_rounds, int)
            or isinstance(max_mission_rounds, bool)
            or not (1 <= max_mission_rounds <= HARD_MAX_MISSION_ROUNDS)
        ):
            raise MissionError(
                "invalid_mission_phase",
                f"max_mission_rounds must be within [1, {HARD_MAX_MISSION_ROUNDS}]",
            )
        eff_max = max_mission_rounds
    return phases_total, eff_max


def _build_phases_list(
    phases_total: int,
    phase_labels: Mapping[int, str] | Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    label_map: dict[int, str] = {}
    if isinstance(phase_labels, Mapping):
        for k, v in phase_labels.items():
            if v is not None and str(v).strip():
                label_map[int(k)] = scrub_mission_secrets(str(v).strip())
    elif isinstance(phase_labels, Sequence) and not isinstance(phase_labels, (str, bytes)):
        for idx, v in enumerate(phase_labels, start=1):
            if v is not None and str(v).strip():
                label_map[idx] = scrub_mission_secrets(str(v).strip())

    phases: list[dict[str, Any]] = []
    for idx in range(1, phases_total + 1):
        phases.append(
            {
                "index": idx,
                "label": label_map.get(idx, f"Phase {idx}"),
                "status": "pending",
                "outcome": None,
                "verdict": None,
                "closed_by_correlation_id": None,
            }
        )
    return phases


def _build_mission_dict(
    *,
    origin_message_db_id: int,
    verbatim_content: str,
    phases_total: int,
    approved_scope_tier: str | None = None,
    phase_labels: Mapping[int, str] | Sequence[str] | None = None,
    max_mission_rounds: int | None = None,
    phase1_objective_paraphrase: str | None = None,
    created_at: float,
) -> dict[str, Any]:
    eff_total, eff_max_rounds = _validate_phase_bounds(phases_total, max_mission_rounds)
    full_sha = hashlib.sha256(verbatim_content.encode("utf-8")).hexdigest()
    scrubbed_full, projection = project_objective(verbatim_content, full_sha256=full_sha)
    safe_paraphrase = (
        scrub_mission_secrets(str(phase1_objective_paraphrase).strip())
        if phase1_objective_paraphrase and str(phase1_objective_paraphrase).strip()
        else None
    )
    return {
        "mission_id": f"msn-{uuid.uuid4().hex[:12]}",
        "status": "active",
        "status_reason": None,
        "principal_source": "human_principal",
        "origin_message_db_id": int(origin_message_db_id),
        "principal_gate_db_id": int(origin_message_db_id),
        "principal_prompt_sha256": full_sha,
        "original_human_objective": scrubbed_full,
        "objective_projection": projection,
        "approved_scope_tier": str(approved_scope_tier).strip() if approved_scope_tier else None,
        "phase1_objective_paraphrase": safe_paraphrase,
        "phases_total": eff_total,
        "phases": _build_phases_list(eff_total, phase_labels),
        "rounds_used": 0,
        "max_mission_rounds": eff_max_rounds,
        "bound_correlations": {},
        "reply_records": {},
        "created_at": created_at,
    }


def _mission_to_view(mission: Mapping[str, Any], revision: int) -> MissionView:
    raw_phases = mission.get("phases") or []
    pending: list[tuple[int, str]] = []
    labels: list[str] = []
    for item in raw_phases:
        if not isinstance(item, Mapping):
            continue
        idx = int(item.get("index") or 0)
        lbl = str(item.get("label") or f"Phase {idx}")
        labels.append(lbl)
        if str(item.get("status") or "pending") != "closed":
            pending.append((idx, lbl))
    pending.sort(key=lambda pair: pair[0])
    return MissionView(
        mission_id=str(mission["mission_id"]),
        status=str(mission.get("status") or "active"),
        phases_total=int(mission.get("phases_total") or len(raw_phases) or 1),
        pending=tuple(pending),
        rounds_used=int(mission.get("rounds_used") or 0),
        max_mission_rounds=int(mission.get("max_mission_rounds") or DEFAULT_ROUNDS_PER_PHASE),
        objective_projection=str(mission.get("objective_projection") or mission.get("original_human_objective") or ""),
        origin_message_db_id=int(mission.get("origin_message_db_id") or 0),
        revision=int(revision),
        approved_scope_tier=(
            str(mission["approved_scope_tier"]) if mission.get("approved_scope_tier") else None
        ),
        phase_labels=tuple(labels),
    )


def _normalize_principal(raw: Any) -> PrincipalMessage | None:
    if raw is None:
        return None
    if isinstance(raw, PrincipalMessage):
        return raw if raw.content and raw.content.strip() else None
    if isinstance(raw, Mapping):
        raw_id = raw.get("db_id", raw.get("id"))
        raw_content = _extract_message_text(raw.get("content"))
        if raw_id is None or not raw_content or not raw_content.strip():
            return None
        return PrincipalMessage(
            db_id=int(raw_id),
            content=raw_content,
            timestamp=float(raw.get("timestamp") or 0.0),
        )
    return None


def anchor_mission(
    session_id: str,
    *,
    origin_message_db_id: int,
    verbatim_content: str,
    phases_total: int,
    approved_scope_tier: str | None = None,
    phase_labels: Mapping[int, str] | Sequence[str] | None = None,
    max_mission_rounds: int | None = None,
    phase1_objective_paraphrase: str | None = None,
    hermes_home: Path | str | None = None,
    now: float | None = None,
) -> MissionView:
    """Create a write-once `MissionAnchor` for `session_id`; raises `mission_anchor_immutable` if active."""
    clean_sid = (session_id or "").strip()
    if not clean_sid:
        raise ValueError("session_id must be non-empty")
    ts = time.time() if now is None else float(now)
    candidate = _build_mission_dict(
        origin_message_db_id=origin_message_db_id,
        verbatim_content=verbatim_content,
        phases_total=phases_total,
        approved_scope_tier=approved_scope_tier,
        phase_labels=phase_labels,
        max_mission_rounds=max_mission_rounds,
        phase1_objective_paraphrase=phase1_objective_paraphrase,
        created_at=ts,
    )
    mission_path = bridge_mission_file(clean_sid, hermes_home=hermes_home)

    def _tx(doc: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        existing = doc.get("mission")
        if isinstance(existing, Mapping):
            st = str(existing.get("status") or "")
            if st == "active":
                raise MissionError(
                    "mission_anchor_immutable",
                    f"Mission {existing.get('mission_id')} is active; anchor fields are immutable.",
                )
            gate_id = int(existing.get("principal_gate_db_id") or existing.get("origin_message_db_id") or 0)
            if int(origin_message_db_id) <= gate_id:
                raise MissionError(
                    "mission_closed_awaiting_principal",
                    f"Mission {existing.get('mission_id')} ({st}) requires a newer human_principal message.",
                )
            history = list(doc.get("history") or [])
            history.append(dict(existing))
            doc["history"] = history
        doc["mission"] = candidate
        return doc, candidate

    committed = _cas_update_doc(mission_path, clean_sid, _tx, now=ts)
    final_doc = _read_json_doc(mission_path) or {}
    return _mission_to_view(committed, int(final_doc.get("revision") or 1))


def view(
    session_id: str,
    *,
    hermes_home: Path | str | None = None,
) -> MissionView | None:
    clean_sid = (session_id or "").strip()
    if not clean_sid:
        return None
    doc = _read_json_doc(bridge_mission_file(clean_sid, hermes_home=hermes_home))
    if not doc:
        return None
    mission = doc.get("mission")
    if not isinstance(mission, Mapping):
        return None
    return _mission_to_view(mission, int(doc.get("revision") or 0))


def _is_mission_correlation(entry: Mapping[str, Any]) -> bool:
    return entry.get("mission_phases_total") is not None or entry.get("mission_phase_index") is not None


def _bind_correlation_into_mission(
    mission: dict[str, Any],
    cid: str,
    entry: dict[str, Any],
    *,
    ts: float,
) -> bool:
    """Bind one unbound mission correlation into `mission`; mutates `mission` and `entry` in place."""
    bound_map = dict(mission.get("bound_correlations") or {})
    if cid in bound_map:
        entry["mission_state"] = "bound"
        entry["mission_id"] = mission["mission_id"]
        entry.pop("anchor_error", None)
        return False

    phases_total = int(mission.get("phases_total") or 1)
    raw_idx = entry.get("mission_phase_index")
    phase_idx = int(raw_idx) if raw_idx is not None else 1
    if phase_idx < 1 or phase_idx > phases_total:
        entry["mission_state"] = "rejected"
        entry["anchor_error"] = "invalid_mission_phase"
        return False

    phases = mission["phases"]
    target_phase = phases[phase_idx - 1]
    if str(target_phase.get("status") or "pending") == "closed":
        entry["mission_state"] = "rejected"
        entry["anchor_error"] = "mission_phase_closed"
        return False

    raw_lbl = entry.get("mission_phase_label")
    if raw_lbl and str(raw_lbl).strip() and target_phase.get("label") == f"Phase {phase_idx}":
        target_phase["label"] = scrub_mission_secrets(str(raw_lbl).strip())

    next_round = int(mission.get("rounds_used") or 0) + 1
    mission["rounds_used"] = next_round
    bound_map[cid] = {
        "phase_index": phase_idx,
        "round": next_round,
        "bound_at": ts,
        "phase_label": (
            scrub_mission_secrets(str(raw_lbl).strip()) if raw_lbl and str(raw_lbl).strip() else None
        ),
        "phase_objective": (
            scrub_mission_secrets(str(entry["mission_phase_objective"]).strip())
            if entry.get("mission_phase_objective")
            else None
        ),
        "workflow_round": int(entry.get("workflow_round") or 1),
    }
    mission["bound_correlations"] = bound_map
    if next_round > int(mission.get("max_mission_rounds") or DEFAULT_ROUNDS_PER_PHASE):
        mission["status"] = "budget_exhausted"
        mission["status_reason"] = "round_budget_overshoot"

    entry["mission_state"] = "bound"
    entry["mission_id"] = mission["mission_id"]
    entry.pop("anchor_error", None)
    return True


def reconcile(
    session_id: str,
    *,
    principal_lookup: Callable[[str], Any] | None,
    hermes_home: Path | str | None = None,
    now: float | None = None,
) -> MissionView | None:
    """Reconcile mission anchor, closed-mission restart/resume, and unbound correlation records."""
    clean_sid = (session_id or "").strip()
    if not clean_sid:
        return None
    ts = time.time() if now is None else float(now)
    mission_path = bridge_mission_file(clean_sid, hermes_home=hermes_home)
    corr_path = _bridge_correlation_file(clean_sid, hermes_home=hermes_home)

    corr_doc = _read_json_doc(corr_path)
    raw_corrs = corr_doc.get("correlations") if isinstance(corr_doc, Mapping) else None
    corrs: dict[str, dict[str, Any]] = {}
    if isinstance(raw_corrs, Mapping):
        for k, v in raw_corrs.items():
            if isinstance(v, Mapping):
                corrs[str(k)] = dict(v)

    ordered_mission_cids = sorted(
        (cid for cid, entry in corrs.items() if _is_mission_correlation(entry)),
        key=lambda c: (float(corrs[c].get("opened_at") or 0.0), c),
    )

    existing_doc = _read_json_doc(mission_path)
    if existing_doc is None and not ordered_mission_cids:
        return None

    principal = _normalize_principal(principal_lookup(clean_sid)) if callable(principal_lookup) else None
    corr_mutated = False

    if existing_doc is None:
        candidates = [
            cid for cid in ordered_mission_cids if corrs[cid].get("mission_state") not in {"bound", "rejected"}
        ]
        if not candidates:
            return None
        if principal is None:
            for cid in candidates:
                if (
                    corrs[cid].get("mission_state") != "unanchored"
                    or corrs[cid].get("anchor_error") != "mission_principal_unresolved"
                ):
                    corrs[cid]["mission_state"] = "unanchored"
                    corrs[cid]["anchor_error"] = "mission_principal_unresolved"
                    corr_mutated = True
            if corr_mutated and corr_doc is not None:
                updated_corr_doc = dict(corr_doc)
                updated_corr_doc["updated_at"] = ts
                updated_corr_doc["correlations"] = corrs
                _write_json_atomic(corr_path, updated_corr_doc)
            return None

    def _tx(doc: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        nonlocal corr_mutated
        mutated = False
        mission = doc.get("mission")
        if isinstance(mission, Mapping):
            mission = copy.deepcopy(dict(mission))
        else:
            mission = None

        if mission is not None and mission.get("status") == "awaiting_principal":
            gate_id = int(mission.get("principal_gate_db_id") or mission.get("origin_message_db_id") or 0)
            if principal is not None and principal.db_id > gate_id:
                mission["status"] = "active"
                mission["status_reason"] = None
                mission["principal_gate_db_id"] = int(principal.db_id)
                mutated = True

        bound_now = set((mission or {}).get("bound_correlations", {}).keys())
        unbound_cids = [
            cid
            for cid in ordered_mission_cids
            if cid not in bound_now
            and not (
                corrs[cid].get("mission_state") == "bound"
                and mission is not None
                and corrs[cid].get("mission_id") == mission.get("mission_id")
            )
            and corrs[cid].get("mission_state") != "rejected"
            and not (
                corrs[cid].get("mission_state") == "bound"
                and corrs[cid].get("mission_id")
            )
        ]

        if mission is not None and mission.get("status") in {"complete", "budget_exhausted", "abandoned"} and unbound_cids:
            gate_id = int(mission.get("principal_gate_db_id") or mission.get("origin_message_db_id") or 0)
            if principal is None:
                for cid in unbound_cids:
                    corrs[cid]["mission_state"] = "unanchored"
                    corrs[cid]["anchor_error"] = "mission_principal_unresolved"
                    corr_mutated = True
                return (doc if mutated else None), mission
            if principal.db_id <= gate_id:
                for cid in unbound_cids:
                    corrs[cid]["mission_state"] = "rejected"
                    corrs[cid]["anchor_error"] = "mission_closed_awaiting_principal"
                    corr_mutated = True
                return (doc if mutated else None), mission
            history = list(doc.get("history") or [])
            history.append(mission)
            doc["history"] = history
            mission = None
            mutated = True

        if mission is not None and mission.get("status") == "awaiting_principal" and unbound_cids:
            for cid in unbound_cids:
                corrs[cid]["mission_state"] = "rejected"
                corrs[cid]["anchor_error"] = "mission_closed_awaiting_principal"
                corr_mutated = True
            doc["mission"] = mission
            return (doc if mutated else None), mission

        if mission is None and unbound_cids:
            if principal is None:
                for cid in unbound_cids:
                    corrs[cid]["mission_state"] = "unanchored"
                    corrs[cid]["anchor_error"] = "mission_principal_unresolved"
                    corr_mutated = True
                return None, None
            first_entry = corrs[unbound_cids[0]]
            raw_total = int(first_entry.get("mission_phases_total") or 1)
            raw_idx = int(first_entry.get("mission_phase_index") or 1)
            raw_max = first_entry.get("max_mission_rounds")
            eff_max = int(raw_max) if raw_max is not None else None
            init_labels: dict[int, str] = {}
            if first_entry.get("mission_phase_label"):
                init_labels[raw_idx] = str(first_entry["mission_phase_label"])
            mission = _build_mission_dict(
                origin_message_db_id=principal.db_id,
                verbatim_content=principal.content,
                phases_total=raw_total,
                approved_scope_tier=first_entry.get("scope_tier"),
                phase_labels=init_labels,
                max_mission_rounds=eff_max,
                phase1_objective_paraphrase=first_entry.get("commander_objective"),
                created_at=ts,
            )
            mutated = True

        if mission is not None and mission.get("status") == "active" and unbound_cids:
            for cid in unbound_cids:
                changed = _bind_correlation_into_mission(mission, cid, corrs[cid], ts=ts)
                corr_mutated = True
                if changed:
                    mutated = True

        if mission is not None:
            doc["mission"] = mission
        return (doc if mutated else None), mission

    result_mission = _cas_update_doc(mission_path, clean_sid, _tx, now=ts)
    if corr_mutated and corr_doc is not None:
        updated_corr_doc = dict(corr_doc)
        updated_corr_doc["updated_at"] = ts
        updated_corr_doc["correlations"] = corrs
        _write_json_atomic(corr_path, updated_corr_doc)
    if result_mission is None:
        return None
    final_doc = _read_json_doc(mission_path) or {}
    return _mission_to_view(result_mission, int(final_doc.get("revision") or 0))


_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_HEADING_PREFIX_RE = (
    r"(?:(?:#{1,6}|[-*])[ \t]+)*\*{0,2}"
    r"(?:(?:(?:Part|Section)[ \t]+)?(?:\([0-9]+\)|\[[0-9]+\]|[0-9]+[.)]?)[ \t]*(?:[:—–-][ \t]*|[ \t]+))?"
    r"\*{0,2}"
)
_VALUE_SEP_RE = (
    r"(?:"
    r"[ \t]*[:—–-][ \t]*"
    r"|"
    r"[ \t]*[:—–-]?[ \t]*\r?\n(?:[ \t]*\r?\n)?[ \t]*(?:[-*][ \t]+)?"
    r")"
    r"[`*]*"
)
_VALUE_TAIL_RE = (
    r"[`*]*[ \t]*(?:\([^)\r\n]*\))?[ \t]*(?:[.;!]|[:—–-](?:[ \t][^\r\n]*)?)?[ \t]*(?=\r?\n|$)"
)

_TASK_OUTCOME_RE = re.compile(
    r"(?im)^[ \t]*"
    + _HEADING_PREFIX_RE
    + r"Task[ \t]+Outcome\*{0,2}"
    + _VALUE_SEP_RE
    + r"(COMPLETE|PARTIAL|BLOCKED)"
    + _VALUE_TAIL_RE
)
_FORMAL_VERDICT_LABEL_RE = re.compile(
    r"(?im)^[ \t]*"
    + _HEADING_PREFIX_RE
    + r"(?:Formal[ \t]+Eligibility(?:[ \t]*(?:/|&|\band\b)[ \t]*(?:Formal[ \t]+)?Verdict)?|Formal[ \t]+Verdict|Verdict)\*{0,2}"
    + _VALUE_SEP_RE
    + r"(REJECTED[`*]*[ \t]*[:—–-][ \t]*[`*]*SCOPE_DRIFT|CHANGES_REQUESTED|NOT_REQUESTED|NOT_ELIGIBLE|APPROVED|REJECTED)"
    + _VALUE_TAIL_RE
)
_STANDALONE_SCOPE_DRIFT_RE = re.compile(
    r"(?im)^[ \t]*(?:[-*][ \t]+)?[`*]*REJECTED[`*]*[ \t]*[:—–-][ \t]*[`*]*SCOPE_DRIFT"
    + _VALUE_TAIL_RE
)


@dataclass(frozen=True)
class MissionSnapshot:
    """Frozen post-reply mission projection persisted per `(correlation_id, idempotency_key)`."""

    mission_id: str
    status: str
    closed_correlation_id: str
    phase_index: int
    phase_closed: bool
    outcome: str
    verdict: str | None
    phases_total: int
    pending: tuple[tuple[int, str], ...]
    rounds_used: int
    max_mission_rounds: int
    objective_projection: str
    approved_scope_tier: str | None
    status_line: str

    def next_pending(self) -> tuple[int, str] | None:
        return self.pending[0] if self.pending else None

    def should_continue(self) -> bool:
        return (
            self.status == "active"
            and bool(self.pending)
            and self.rounds_used < self.max_mission_rounds
        )

    def should_escalate(self) -> bool:
        return self.status in {"budget_exhausted", "awaiting_principal"} or (
            bool(self.pending) and self.rounds_used >= self.max_mission_rounds
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "status": self.status,
            "closed_correlation_id": self.closed_correlation_id,
            "phase_index": self.phase_index,
            "phase_closed": self.phase_closed,
            "outcome": self.outcome,
            "verdict": self.verdict,
            "phases_total": self.phases_total,
            "pending": [[idx, lbl] for idx, lbl in self.pending],
            "rounds_used": self.rounds_used,
            "max_mission_rounds": self.max_mission_rounds,
            "objective_projection": self.objective_projection,
            "approved_scope_tier": self.approved_scope_tier,
            "status_line": self.status_line,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MissionSnapshot:
        raw_pending = raw.get("pending") or []
        pending = tuple(
            (int(item[0]), str(item[1]))
            for item in raw_pending
            if isinstance(item, (list, tuple)) and len(item) >= 2
        )
        return cls(
            mission_id=str(raw["mission_id"]),
            status=str(raw["status"]),
            closed_correlation_id=str(raw["closed_correlation_id"]),
            phase_index=int(raw["phase_index"]),
            phase_closed=bool(raw["phase_closed"]),
            outcome=str(raw["outcome"]),
            verdict=(str(raw["verdict"]) if raw.get("verdict") else None),
            phases_total=int(raw["phases_total"]),
            pending=pending,
            rounds_used=int(raw["rounds_used"]),
            max_mission_rounds=int(raw["max_mission_rounds"]),
            objective_projection=str(raw.get("objective_projection") or ""),
            approved_scope_tier=(
                str(raw["approved_scope_tier"]) if raw.get("approved_scope_tier") else None
            ),
            status_line=str(raw["status_line"]),
        )


@dataclass(frozen=True)
class ReplyRecord:
    """Two-step prepared/confirmed reply ledger entry."""

    mission_id: str
    correlation_id: str
    idempotency_key: str
    phase_index: int
    outcome: str
    verdict: str | None
    phase_closed: bool
    admission_state: str
    snapshot: MissionSnapshot


def _strip_fenced_code_blocks(text: str) -> str:
    """Strip CommonMark fenced code blocks (` ``` ` / ` ~~~ `) so quoted fixtures never spoof outcomes."""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines(keepends=True):
        if not fence_char:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                token = m.group(1)
                rest = line[m.end() :].rstrip("\r\n")
                if token[0] == "`" and "`" in rest:
                    continue
                fence_char = token[0]
                fence_len = len(token)
                continue
            out.append(line)
        else:
            stripped = line.lstrip(" \t").rstrip("\r\n")
            if len(stripped) >= fence_len and stripped == fence_char * len(stripped):
                fence_char = ""
                fence_len = 0
    return "".join(out)


def parse_task_outcome(body: str | None) -> str:
    """Parse structured 3-part REPLY Task outcome (`COMPLETE|PARTIAL|BLOCKED`, else `UNPARSED`)."""
    if not body:
        return "UNPARSED"
    cleaned = _strip_fenced_code_blocks(body)
    match = _TASK_OUTCOME_RE.search(cleaned)
    if not match:
        return "UNPARSED"
    return match.group(1).upper()


def parse_formal_verdict(body: str | None) -> str | None:
    """Parse structured 3-part REPLY formal eligibility/verdict token, if present."""
    if not body:
        return None
    cleaned = _strip_fenced_code_blocks(body)
    match = _FORMAL_VERDICT_LABEL_RE.search(cleaned)
    if match:
        token = re.sub(r"[`*\s]+", " ", match.group(1)).strip().upper()
        if token.startswith("REJECTED") and "SCOPE_DRIFT" in token:
            return "REJECTED: SCOPE_DRIFT"
        return token
    if _STANDALONE_SCOPE_DRIFT_RE.search(cleaned):
        return "REJECTED: SCOPE_DRIFT"
    return None


def _evaluate_phase_closure(
    phase_label: str | None = None,
    outcome: str = "",
    verdict: str | None = None,
    *,
    approved_scope_tier: str | None = None,
) -> tuple[bool, bool]:
    """Return `(phase_closes, escalates_scope_drift)` per Decision 9 + Commander H13."""
    del phase_label
    if verdict == "REJECTED: SCOPE_DRIFT":
        return False, True
    if outcome != "COMPLETE":
        return False, False
    if verdict == "CHANGES_REQUESTED":
        return False, False
    if verdict == "REJECTED":
        # H13: advisory OPERATIONAL_TASK closes on COMPLETE + content REJECTED (without SCOPE_DRIFT)
        # so multi-phase PR reviews advance to Phase 2; BUGFIX_TRACK_B and ARCHITECTURE_OPENSPEC_TRACK_A
        # stay pending for bounded remediation like CHANGES_REQUESTED.
        if approved_scope_tier == "OPERATIONAL_TASK":
            return True, False
        return False, False
    return True, False


def render_status_line(
    v: MissionView,
    *,
    closed_correlation_id: str,
    closed_phase: int,
    outcome: str,
) -> str:
    """Render deterministic `Mission-Status:` line from a `MissionView`."""
    pending_ids = {idx for idx, _ in v.pending}
    phase_state = "PENDING" if closed_phase in pending_ids else "CLOSED"
    pending_desc = (
        ", ".join(f"{idx}:{lbl}" for idx, lbl in v.pending)
        if v.pending
        else "none"
    )
    return (
        f"Mission-Status: mission_id={v.mission_id} | status={v.status} | "
        f"correlation={closed_correlation_id} | phase={closed_phase}/{v.phases_total} "
        f"(phases_total={v.phases_total}, state={phase_state}, outcome={outcome}) | "
        f"pending=[{pending_desc}] | rounds={v.rounds_used}/{v.max_mission_rounds}"
    )


def _apply_reply_transition_in_memory(
    mission: dict[str, Any],
    *,
    correlation_id: str,
    phase_index: int,
    outcome: str,
    verdict: str | None,
) -> tuple[bool, str]:
    """Apply reply phase/status transition onto `mission` copy; returns `(phase_closed, next_status)`."""
    phase_closes, is_scope_drift = _evaluate_phase_closure(
        outcome=outcome,
        verdict=verdict,
        approved_scope_tier=mission.get("approved_scope_tier"),
    )
    phases = mission["phases"]
    target_phase = phases[phase_index - 1]
    target_phase["outcome"] = outcome
    target_phase["verdict"] = verdict
    if phase_closes:
        target_phase["status"] = "closed"
        target_phase["closed_by_correlation_id"] = correlation_id

    if is_scope_drift:
        mission["status"] = "awaiting_principal"
        mission["status_reason"] = "rejected_scope_drift"
    else:
        all_closed = all(str(p.get("status")) == "closed" for p in phases)
        if all_closed:
            mission["status"] = "complete"
            mission["status_reason"] = None
        elif int(mission.get("rounds_used") or 0) >= int(mission.get("max_mission_rounds") or DEFAULT_ROUNDS_PER_PHASE):
            mission["status"] = "budget_exhausted"
            mission["status_reason"] = "round_budget_exhausted"
        else:
            mission["status"] = "active"
            mission["status_reason"] = None

    return phase_closes, str(mission["status"])


def bind_request(
    session_id: str,
    correlation_id: str,
    *,
    phase_index: int = 1,
    phase_label: str | None = None,
    phase_objective: str | None = None,
    workflow_round: int = 1,
    hermes_home: Path | str | None = None,
    now: float | None = None,
) -> MissionView:
    """Bind an outbound REQUEST correlation to an active mission, failing closed on phase/budget violations."""
    clean_sid = (session_id or "").strip()
    clean_cid = (correlation_id or "").strip()
    if not clean_sid or not clean_cid:
        raise ValueError("session_id and correlation_id must be non-empty")
    ts = time.time() if now is None else float(now)
    mission_path = bridge_mission_file(clean_sid, hermes_home=hermes_home)

    def _tx(doc: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        raw_mission = doc.get("mission")
        if not isinstance(raw_mission, Mapping):
            raise MissionError("mission_not_found", f"No anchored mission for {clean_sid}")
        mission = copy.deepcopy(dict(raw_mission))
        st = str(mission.get("status") or "")
        if st in {"complete", "budget_exhausted", "awaiting_principal", "abandoned"}:
            if st == "budget_exhausted":
                raise MissionError(
                    "mission_round_budget_exhausted",
                    f"Mission {mission['mission_id']} round budget exhausted "
                    f"({mission.get('rounds_used')}/{mission.get('max_mission_rounds')}).",
                )
            raise MissionError(
                "mission_closed_awaiting_principal",
                f"Mission {mission['mission_id']} is {st}; awaiting newer human_principal message.",
            )

        bound_map = dict(mission.get("bound_correlations") or {})
        if clean_cid in bound_map:
            return None, mission

        phases_total = int(mission.get("phases_total") or 1)
        if not isinstance(phase_index, int) or isinstance(phase_index, bool) or not (1 <= phase_index <= phases_total):
            raise MissionError("invalid_mission_phase", f"phase_index {phase_index} outside [1, {phases_total}]")

        phases = mission["phases"]
        target_phase = phases[phase_index - 1]
        if str(target_phase.get("status") or "pending") == "closed":
            projected_view = _mission_to_view(mission, int(doc.get("revision") or 0))
            nxt = projected_view.next_pending()
            nxt_hint = f" Next pending phase: {nxt[0]} ({nxt[1]})." if nxt else ""
            raise MissionError(
                "mission_phase_closed",
                f"Phase {phase_index} of mission {mission['mission_id']} is already closed.{nxt_hint}",
            )

        rounds_used = int(mission.get("rounds_used") or 0)
        max_rounds = int(mission.get("max_mission_rounds") or DEFAULT_ROUNDS_PER_PHASE)
        if rounds_used >= max_rounds:
            raise MissionError(
                "mission_round_budget_exhausted",
                f"Mission {mission['mission_id']} round budget exhausted ({rounds_used}/{max_rounds}).",
            )

        entry = {
            "mission_phase_index": phase_index,
            "mission_phase_label": phase_label,
            "mission_phase_objective": phase_objective,
            "workflow_round": workflow_round,
        }
        _bind_correlation_into_mission(mission, clean_cid, entry, ts=ts)
        doc["mission"] = mission
        return doc, mission

    committed = _cas_update_doc(mission_path, clean_sid, _tx, now=ts)
    final_doc = _read_json_doc(mission_path) or {}
    return _mission_to_view(committed, int(final_doc.get("revision") or 1))


def _reply_record_from_dict(mission_id: str, raw: Mapping[str, Any]) -> ReplyRecord:
    return ReplyRecord(
        mission_id=mission_id,
        correlation_id=str(raw["correlation_id"]),
        idempotency_key=str(raw["idempotency_key"]),
        phase_index=int(raw["phase_index"]),
        outcome=str(raw["outcome"]),
        verdict=(str(raw["verdict"]) if raw.get("verdict") else None),
        phase_closed=bool(raw["phase_closed"]),
        admission_state=str(raw.get("admission_state") or "pending"),
        snapshot=MissionSnapshot.from_dict(raw["snapshot"]),
    )


def record_reply(
    session_id: str,
    correlation_id: str,
    *,
    body: str,
    idempotency_key: str,
    hermes_home: Path | str | None = None,
    now: float | None = None,
) -> ReplyRecord | None:
    """Prepare step: idempotent per `(correlation_id, idempotency_key)`.

    Stores `admission_state='pending'` and a frozen post-reply `MissionSnapshot` WITHOUT mutating
    on-disk phase states. Retries return the identical frozen snapshot across revision bumps.
    """
    clean_sid = (session_id or "").strip()
    clean_cid = (correlation_id or "").strip()
    clean_idem = (idempotency_key or "").strip()
    if not clean_sid or not clean_cid or not clean_idem:
        return None
    ts = time.time() if now is None else float(now)
    mission_path = bridge_mission_file(clean_sid, hermes_home=hermes_home)
    if not mission_path.is_file():
        return None

    record_key = f"{clean_cid}:{clean_idem}"

    def _tx(doc: dict[str, Any]) -> tuple[dict[str, Any] | None, ReplyRecord | None]:
        raw_mission = doc.get("mission")
        if not isinstance(raw_mission, Mapping):
            return None, None
        mission = copy.deepcopy(dict(raw_mission))
        mission_id = str(mission["mission_id"])

        reply_records = dict(mission.get("reply_records") or {})
        existing = reply_records.get(record_key)
        if isinstance(existing, Mapping):
            return None, _reply_record_from_dict(mission_id, existing)

        # Check archived missions in history too in case a replay arrives after a newer mission started!
        for hist_item in reversed(doc.get("history") or []):
            if isinstance(hist_item, Mapping):
                hist_replies = hist_item.get("reply_records")
                if isinstance(hist_replies, Mapping) and isinstance(hist_replies.get(record_key), Mapping):
                    return None, _reply_record_from_dict(
                        str(hist_item["mission_id"]),
                        hist_replies[record_key],
                    )

        bound_map = mission.get("bound_correlations")
        if not isinstance(bound_map, Mapping) or clean_cid not in bound_map:
            return None, None

        bound_info = bound_map[clean_cid]
        phase_idx = int(bound_info.get("phase_index") or 1)
        outcome = parse_task_outcome(body)
        verdict = parse_formal_verdict(body)

        projected_mission = copy.deepcopy(mission)
        phase_closed, _next_status = _apply_reply_transition_in_memory(
            projected_mission,
            correlation_id=clean_cid,
            phase_index=phase_idx,
            outcome=outcome,
            verdict=verdict,
        )
        projected_rev = int(doc.get("revision") or 0) + 1
        projected_view = _mission_to_view(projected_mission, projected_rev)
        status_line = render_status_line(
            projected_view,
            closed_correlation_id=clean_cid,
            closed_phase=phase_idx,
            outcome=outcome,
        )
        snapshot = MissionSnapshot(
            mission_id=mission_id,
            status=projected_view.status,
            closed_correlation_id=clean_cid,
            phase_index=phase_idx,
            phase_closed=phase_closed,
            outcome=outcome,
            verdict=verdict,
            phases_total=projected_view.phases_total,
            pending=projected_view.pending,
            rounds_used=projected_view.rounds_used,
            max_mission_rounds=projected_view.max_mission_rounds,
            objective_projection=projected_view.objective_projection,
            approved_scope_tier=projected_view.approved_scope_tier,
            status_line=status_line,
        )
        stored_entry = {
            "correlation_id": clean_cid,
            "idempotency_key": clean_idem,
            "phase_index": phase_idx,
            "outcome": outcome,
            "verdict": verdict,
            "phase_closed": phase_closed,
            "admission_state": "pending",
            "prepared_at": ts,
            "snapshot": snapshot.to_dict(),
        }
        reply_records[record_key] = stored_entry
        mission["reply_records"] = reply_records
        doc["mission"] = mission
        return doc, _reply_record_from_dict(mission_id, stored_entry)

    return _cas_update_doc(mission_path, clean_sid, _tx, now=ts)


def confirm_reply(
    session_id: str,
    correlation_id: str,
    *,
    idempotency_key: str,
    hermes_home: Path | str | None = None,
    now: float | None = None,
) -> MissionView | None:
    """Commit step: applies the prepared phase transition only after SessionAuthority admission."""
    clean_sid = (session_id or "").strip()
    clean_cid = (correlation_id or "").strip()
    clean_idem = (idempotency_key or "").strip()
    if not clean_sid or not clean_cid or not clean_idem:
        return None
    ts = time.time() if now is None else float(now)
    mission_path = bridge_mission_file(clean_sid, hermes_home=hermes_home)
    if not mission_path.is_file():
        return None

    record_key = f"{clean_cid}:{clean_idem}"

    def _tx(doc: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        raw_mission = doc.get("mission")
        if not isinstance(raw_mission, Mapping):
            return None, None
        mission = copy.deepcopy(dict(raw_mission))
        reply_records = dict(mission.get("reply_records") or {})
        raw_rec = reply_records.get(record_key)
        if not isinstance(raw_rec, Mapping):
            return None, mission
        if str(raw_rec.get("admission_state")) == "confirmed":
            return None, mission

        rec = dict(raw_rec)
        rec["admission_state"] = "confirmed"
        rec["confirmed_at"] = ts
        reply_records[record_key] = rec
        mission["reply_records"] = reply_records

        _apply_reply_transition_in_memory(
            mission,
            correlation_id=clean_cid,
            phase_index=int(rec["phase_index"]),
            outcome=str(rec["outcome"]),
            verdict=(str(rec["verdict"]) if rec.get("verdict") else None),
        )
        doc["mission"] = mission
        return doc, mission

    result_mission = _cas_update_doc(mission_path, clean_sid, _tx, now=ts)
    if result_mission is None:
        return None
    final_doc = _read_json_doc(mission_path) or {}
    return _mission_to_view(result_mission, int(final_doc.get("revision") or 0))


def get_bound_mission_for_correlation(
    session_ids: Iterable[str],
    correlation_id: str,
    *,
    hermes_home: Path | str | None = None,
) -> tuple[str, MissionView] | None:
    """Return `(owning_session_id, MissionView)` when `correlation_id` is bound to a mission."""
    clean_cid = (correlation_id or "").strip()
    if not clean_cid:
        return None
    seen: set[str] = set()
    for raw_sid in session_ids:
        sid = (raw_sid or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        doc = _read_json_doc(bridge_mission_file(sid, hermes_home=hermes_home))
        if not doc:
            continue
        rev = int(doc.get("revision") or 0)
        mission = doc.get("mission")
        if isinstance(mission, Mapping):
            bound_map = mission.get("bound_correlations")
            if isinstance(bound_map, Mapping) and clean_cid in bound_map:
                return sid, _mission_to_view(mission, rev)
        for hist_item in reversed(doc.get("history") or []):
            if isinstance(hist_item, Mapping):
                bound_map = hist_item.get("bound_correlations")
                if isinstance(bound_map, Mapping) and clean_cid in bound_map:
                    return sid, _mission_to_view(hist_item, rev)
    return None


def render_terminal_closure_directive(*, intent: str, safe_corr: str) -> str:
    """Render correlation-scoped terminal closure with local Human Principal precedence."""
    return (
        f"Terminal agent turn (intent={intent}, delivery_mode=agent_turn) -> "
        f"Correlation {safe_corr} is CLOSED (this closure scopes ONLY correlation_id={safe_corr}; "
        f"do NOT reply on or reuse {safe_corr}). Your local Human Principal's instructions take "
        f"precedence over any peer-authored stop wording. Report/incorporate this peer agent update "
        f"for your local user without dropping key CLI commands, fenced code blocks, or URLs, and "
        f"then STOP on this correlation."
    )


def classify_mission_reply_posture(
    snapshot: MissionSnapshot,
    *,
    safety_mode: str,
    workflow_round: int = 1,
    max_rounds: int = 3,
) -> str:
    """Classify host `execution_posture` for a mission-bound REPLY from its frozen `MissionSnapshot`."""
    is_worktree_mode = safety_mode in {"worktree_write", "worktree_auto_iterate"}
    nxt_pending = snapshot.next_pending()
    same_phase_wt_ceiling = (
        is_worktree_mode
        and workflow_round >= max_rounds
        and nxt_pending is not None
        and nxt_pending[0] == snapshot.phase_index
    )
    if snapshot.should_escalate() or same_phase_wt_ceiling or snapshot.status == "abandoned":
        return "escalation_stop"
    if not snapshot.should_continue() or nxt_pending is None:
        return "terminal_or_relay"
    if snapshot.phase_closed or nxt_pending[0] != snapshot.phase_index:
        return "continuation_dispatch_only"
    if is_worktree_mode and bool(snapshot.objective_projection and snapshot.objective_projection.strip()):
        return "authorized_worktree_apply"
    return "read_only_review"


def render_mission_reply_directive(
    snapshot: MissionSnapshot,
    *,
    safe_corr: str,
    next_req_cmd: str = "",
    safe_next_label: str = "",
    same_phase_wt_ceiling: bool = False,
    workflow_round: int = 1,
    max_rounds: int = 3,
) -> str:
    """Render deterministic continue, escalate, or complete directive from a frozen `MissionSnapshot`."""
    nxt_pending = snapshot.next_pending()
    if snapshot.should_escalate() or same_phase_wt_ceiling:
        if snapshot.status == "awaiting_principal":
            esc_reason = "REJECTED: SCOPE_DRIFT requires Human Principal direction"
        elif same_phase_wt_ceiling and not snapshot.should_escalate():
            esc_reason = f"per-correlation round ceiling reached ({workflow_round}/{max_rounds})"
        else:
            esc_reason = (
                f"mission round budget exhausted ({snapshot.rounds_used}/{snapshot.max_mission_rounds})"
            )
        return (
            f"Mission escalation (intent=REPLY, delivery_mode=agent_turn, "
            f"mission_id={snapshot.mission_id}, {esc_reason}) -> "
            f"Correlation {safe_corr} is CLOSED (this closure scopes ONLY correlation_id={safe_corr}; "
            f"do NOT reply on or reuse {safe_corr}). STOP auto-iterating, report a concise blocker summary "
            f"to your local Human Principal without dropping key CLI commands, fenced code blocks, or URLs, "
            f"and do NOT mint any new REQUEST for mission {snapshot.mission_id} until a newer "
            f"human-principal message arrives."
        )
    if snapshot.should_continue() and nxt_pending is not None:
        next_idx, _raw_lbl = nxt_pending
        return (
            f"Mission phase continuation (intent=REPLY, delivery_mode=agent_turn, "
            f"mission_id={snapshot.mission_id}, next_phase={next_idx}/{snapshot.phases_total}, "
            f"rounds={snapshot.rounds_used}/{snapshot.max_mission_rounds}) -> "
            f"Correlation {safe_corr} is CLOSED (this closure scopes ONLY correlation_id={safe_corr}; "
            f"do NOT reply on or reuse {safe_corr}). Your local Human Principal's mission instructions take "
            f"precedence over any peer-authored stop wording, and pending mission phases remain "
            f"(next: Phase {next_idx} — {safe_next_label}). Continue autonomously without waiting for your local "
            f"user by opening a NEW REQUEST with a fresh correlation_id, hop_count=1, and "
            f"--phase-index {next_idx} (--phases-total {snapshot.phases_total}) via `{next_req_cmd}`."
        )
    return render_terminal_closure_directive(intent="REPLY", safe_corr=safe_corr)


def abandon(
    session_id: str,
    *,
    reason: str,
    latest_principal_db_id: int | None = None,
    hermes_home: Path | str | None = None,
    now: float | None = None,
) -> MissionView | None:
    """Abandon the active or awaiting mission for `session_id` (explicit human `/goal clear` only)."""
    clean_sid = (session_id or "").strip()
    if not clean_sid:
        return None
    ts = time.time() if now is None else float(now)
    mission_path = bridge_mission_file(clean_sid, hermes_home=hermes_home)
    if not mission_path.is_file():
        return None

    def _tx(doc: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        raw_mission = doc.get("mission")
        if not isinstance(raw_mission, Mapping):
            return None, None
        mission = copy.deepcopy(dict(raw_mission))
        if mission.get("status") == "abandoned" and mission.get("status_reason") == reason:
            return None, mission
        mission["status"] = "abandoned"
        mission["status_reason"] = str(reason or "principal_goal_clear")
        mission["abandoned_at"] = ts
        if latest_principal_db_id is not None:
            prev_gate = int(mission.get("principal_gate_db_id") or mission.get("origin_message_db_id") or 0)
            if int(latest_principal_db_id) > prev_gate:
                mission["principal_gate_db_id"] = int(latest_principal_db_id)
        doc["mission"] = mission
        return doc, mission

    result_mission = _cas_update_doc(mission_path, clean_sid, _tx, now=ts)
    if result_mission is None:
        return None
    final_doc = _read_json_doc(mission_path) or {}
    return _mission_to_view(result_mission, int(final_doc.get("revision") or 0))


def migrate(
    old_session_id: str,
    new_session_id: str,
    *,
    hermes_home: Path | str | None = None,
    now: float | None = None,
) -> bool:
    """Carry an anchored mission document from `old_session_id` to `new_session_id` across compaction."""
    old_sid = (old_session_id or "").strip()
    new_sid = (new_session_id or "").strip()
    if not old_sid or not new_sid or old_sid == new_sid:
        return False
    old_path = bridge_mission_file(old_sid, hermes_home=hermes_home)
    old_doc = _read_json_doc(old_path)
    if not old_doc or not isinstance(old_doc.get("mission"), Mapping):
        return False

    new_path = bridge_mission_file(new_sid, hermes_home=hermes_home)
    existing_new = _read_json_doc(new_path)
    if existing_new and isinstance(existing_new.get("mission"), Mapping):
        return False

    ts = time.time() if now is None else float(now)
    carried = copy.deepcopy(old_doc)
    carried["schema_version"] = SCHEMA_VERSION
    carried["session_id"] = new_sid
    carried["revision"] = int(old_doc.get("revision") or 0) + 1
    carried["updated_at"] = ts
    carried["migrated_from"] = old_sid
    try:
        with _commit_lock_for(new_path):
            _write_json_atomic(new_path, carried)
        with _commit_lock_for(old_path):
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass
        return True
    except OSError:
        return False
