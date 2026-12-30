"""Atomic file-backed store for open outbound Hermes <-> Antigravity bridge REQUEST correlations.

100% Python standard library only. Shares the deterministic `<HERMES_HOME>/bridge_correlations/<sha256[:24]>.json`
wire format with `.agents/skills/notify-antigravity/scripts/notify_antigravity.py` so subprocess CLI
dispatches park `GoalManager` in `WAIT` with zero SQLite `state.db` lock contention.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

DEFAULT_BRIDGE_CORRELATION_TTL_S = 900
_RETENTION_AFTER_CLOSE_S = 3600.0


def _resolve_home(hermes_home: Path | str | None = None) -> Path:
    if hermes_home is not None and str(hermes_home).strip():
        return Path(hermes_home)
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home())


def bridge_correlation_file(
    session_id: str,
    *,
    hermes_home: Path | str | None = None,
) -> Path:
    clean_sid = (session_id or "").strip()
    digest = hashlib.sha256(clean_sid.encode("utf-8")).hexdigest()[:24]
    return _resolve_home(hermes_home) / "bridge_correlations" / f"{digest}.json"


def _read_doc(corr_path: Path) -> dict[str, Any] | None:
    if not corr_path.is_file():
        return None
    try:
        loaded = json.loads(corr_path.read_text(encoding="utf-8-sig"))
        return dict(loaded) if isinstance(loaded, Mapping) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _write_doc_atomic(corr_path: Path, doc: Mapping[str, Any]) -> None:
    corr_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = corr_path.parent / f".{corr_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    payload = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")
    last_err: OSError | None = None
    for attempt in range(4):
        try:
            os.replace(tmp_path, corr_path)
            return
        except PermissionError as exc:  # pragma: no cover - transient Windows AV/reader lock
            last_err = exc
            time.sleep(0.01 * (attempt + 1))
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass
    if last_err is not None:
        raise last_err


def _prune_entries(raw_map: Mapping[str, Any], ts: float) -> dict[str, dict[str, Any]]:
    kept: dict[str, dict[str, Any]] = {}
    for cid, entry in raw_map.items():
        if not isinstance(entry, Mapping):
            continue
        item = dict(entry)
        exp = float(item.get("expires_at") or 0.0)
        st = str(item.get("status") or "")
        if st == "open" and exp <= ts:
            item["status"] = "expired"
            item.setdefault("closed_at", ts)
        if item.get("status") == "open" or (ts - exp) < _RETENTION_AFTER_CLOSE_S:
            kept[str(cid)] = item
    return kept


def record_open_bridge_correlation(
    session_id: str,
    correlation_id: str,
    *,
    hermes_home: Path | str | None = None,
    target_node: str = "agent4070",
    target_session: str | None = None,
    summary: str = "",
    safety_mode: str = "read_only_default",
    workflow_round: int = 1,
    max_rounds: int = 3,
    commander_objective: str | None = None,
    scope_tier: str | None = None,
    mission_phase_index: int | None = None,
    mission_phases_total: int | None = None,
    mission_phase_label: str | None = None,
    mission_phase_objective: str | None = None,
    max_mission_rounds: int | None = None,
    mission_reopen_phase: bool | None = None,
    mission_reopen_reason: str | None = None,
    mission_reopen_evidence_sha256: str | None = None,
    ttl_seconds: int = DEFAULT_BRIDGE_CORRELATION_TTL_S,
    now: float | None = None,
) -> dict[str, Any]:
    """Record or refresh an open outbound REQUEST correlation for `session_id`."""
    clean_sid = (session_id or "").strip()
    clean_cid = (correlation_id or "").strip()
    if not clean_sid or not clean_cid:
        raise ValueError("session_id and correlation_id must be non-empty")
    ts = time.time() if now is None else float(now)
    eff_ttl = max(1, int(ttl_seconds))
    corr_path = bridge_correlation_file(clean_sid, hermes_home=hermes_home)
    existing_doc = _read_doc(corr_path) or {}
    raw_corrs = existing_doc.get("correlations")
    corrs = _prune_entries(raw_corrs, ts) if isinstance(raw_corrs, Mapping) else {}

    record: dict[str, Any] = {
        "correlation_id": clean_cid,
        "session_id": clean_sid,
        "target_node": target_node,
        "target_session": target_session,
        "summary": summary,
        "safety_mode": safety_mode,
        "workflow_round": int(workflow_round),
        "max_rounds": int(max_rounds),
        "commander_objective": commander_objective,
        "scope_tier": scope_tier,
        "opened_at": ts,
        "ttl_seconds": eff_ttl,
        "expires_at": ts + eff_ttl,
        "status": "open",
    }
    if mission_phase_index is not None:
        record["mission_phase_index"] = int(mission_phase_index)
    if mission_phases_total is not None:
        record["mission_phases_total"] = int(mission_phases_total)
    if mission_phase_label is not None:
        record["mission_phase_label"] = str(mission_phase_label)
    if mission_phase_objective is not None:
        record["mission_phase_objective"] = str(mission_phase_objective)
    if max_mission_rounds is not None:
        record["max_mission_rounds"] = int(max_mission_rounds)
    if mission_reopen_phase:
        record["mission_reopen_phase"] = True
    if mission_reopen_reason is not None:
        record["mission_reopen_reason"] = str(mission_reopen_reason)
    if mission_reopen_evidence_sha256 is not None:
        record["mission_reopen_evidence_sha256"] = str(mission_reopen_evidence_sha256).lower()
    corrs[clean_cid] = record
    _write_doc_atomic(
        corr_path,
        {
            "schema_version": 1,
            "session_id": clean_sid,
            "updated_at": ts,
            "correlations": corrs,
        },
    )
    return record


def list_open_bridge_correlations(
    session_id: str,
    *,
    hermes_home: Path | str | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Return unexpired `status == 'open'` bridge correlations for `session_id` ordered by `opened_at`."""
    clean_sid = (session_id or "").strip()
    if not clean_sid:
        return []
    ts = time.time() if now is None else float(now)
    corr_path = bridge_correlation_file(clean_sid, hermes_home=hermes_home)
    doc = _read_doc(corr_path)
    if not doc:
        return []
    raw_corrs = doc.get("correlations")
    if not isinstance(raw_corrs, Mapping):
        return []

    open_items: list[dict[str, Any]] = []
    mutated = False
    updated_corrs: dict[str, dict[str, Any]] = {}
    for cid, entry in raw_corrs.items():
        if not isinstance(entry, Mapping):
            continue
        item = dict(entry)
        exp = float(item.get("expires_at") or 0.0)
        st = str(item.get("status") or "")
        if st == "open":
            if exp > ts:
                open_items.append(item)
                updated_corrs[str(cid)] = item
            else:
                item["status"] = "expired"
                item["closed_at"] = ts
                mutated = True
                if (ts - exp) < _RETENTION_AFTER_CLOSE_S:
                    updated_corrs[str(cid)] = item
        elif (ts - exp) < _RETENTION_AFTER_CLOSE_S:
            updated_corrs[str(cid)] = item
        else:
            mutated = True

    if mutated:
        try:
            _write_doc_atomic(
                corr_path,
                {
                    "schema_version": 1,
                    "session_id": clean_sid,
                    "updated_at": ts,
                    "correlations": updated_corrs,
                },
            )
        except OSError:
            pass

    open_items.sort(key=lambda r: float(r.get("opened_at") or 0.0))
    return open_items


def get_bridge_correlation_for_sessions(
    session_ids: Iterable[str],
    correlation_id: str,
    *,
    hermes_home: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return retained outbound REQUEST correlation record (`open` or `closed`) for deterministic REPLY inheritance."""
    clean_cid = (correlation_id or "").strip()
    if not clean_cid:
        return None
    seen: set[str] = set()
    for raw_sid in session_ids:
        sid = (raw_sid or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        doc = _read_doc(bridge_correlation_file(sid, hermes_home=hermes_home))
        if not doc:
            continue
        raw_corrs = doc.get("correlations")
        if isinstance(raw_corrs, Mapping):
            entry = raw_corrs.get(clean_cid)
            if isinstance(entry, Mapping):
                return dict(entry)
    return None


def resolve_bridge_correlation(
    session_id: str,
    correlation_id: str,
    *,
    hermes_home: Path | str | None = None,
    resolution: str = "replied",
    now: float | None = None,
) -> bool:
    """Close `correlation_id` for `session_id` if present and open. Returns True when transitioned."""
    clean_sid = (session_id or "").strip()
    clean_cid = (correlation_id or "").strip()
    if not clean_sid or not clean_cid:
        return False
    ts = time.time() if now is None else float(now)
    corr_path = bridge_correlation_file(clean_sid, hermes_home=hermes_home)
    doc = _read_doc(corr_path)
    if not doc:
        return False
    raw_corrs = doc.get("correlations")
    if not isinstance(raw_corrs, Mapping) or clean_cid not in raw_corrs:
        return False

    corrs = _prune_entries(raw_corrs, ts)
    target = corrs.get(clean_cid)
    if target is None:
        return False
    was_open = target.get("status") == "open"
    target["status"] = "closed"
    target["resolution"] = resolution
    target["closed_at"] = ts
    corrs[clean_cid] = target
    try:
        _write_doc_atomic(
            corr_path,
            {
                "schema_version": 1,
                "session_id": clean_sid,
                "updated_at": ts,
                "correlations": corrs,
            },
        )
    except OSError:
        return False
    return was_open


def resolve_bridge_correlation_for_sessions(
    session_ids: Iterable[str],
    correlation_id: str,
    *,
    hermes_home: Path | str | None = None,
    resolution: str = "replied",
    now: float | None = None,
) -> bool:
    """Resolve `correlation_id` across a session and its owner/lineage aliases."""
    any_closed = False
    seen: set[str] = set()
    for raw_sid in session_ids:
        sid = (raw_sid or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        if resolve_bridge_correlation(
            sid,
            correlation_id,
            hermes_home=hermes_home,
            resolution=resolution,
            now=now,
        ):
            any_closed = True
    return any_closed


def clear_session_bridge_correlations(
    session_id: str,
    *,
    hermes_home: Path | str | None = None,
    reason: str = "cleared",
    now: float | None = None,
) -> int:
    """Close all open bridge correlations for `session_id` (used on `/goal unwait`, `pause`, `resume`, `clear`)."""
    clean_sid = (session_id or "").strip()
    if not clean_sid:
        return 0
    ts = time.time() if now is None else float(now)
    corr_path = bridge_correlation_file(clean_sid, hermes_home=hermes_home)
    doc = _read_doc(corr_path)
    if not doc:
        return 0
    raw_corrs = doc.get("correlations")
    if not isinstance(raw_corrs, Mapping):
        return 0

    corrs = _prune_entries(raw_corrs, ts)
    cleared_count = 0
    for cid, entry in list(corrs.items()):
        if entry.get("status") == "open":
            entry["status"] = "dismissed"
            entry["resolution"] = reason
            entry["closed_at"] = ts
            corrs[cid] = entry
            cleared_count += 1

    if cleared_count > 0:
        try:
            _write_doc_atomic(
                corr_path,
                {
                    "schema_version": 1,
                    "session_id": clean_sid,
                    "updated_at": ts,
                    "correlations": corrs,
                },
            )
        except OSError:
            return 0
    return cleared_count


def migrate_session_bridge_correlations(
    old_session_id: str,
    new_session_id: str,
    *,
    hermes_home: Path | str | None = None,
    mission_phase_index: int | None = None,
    mission_phases_total: int | None = None,
    mission_phase_label: str | None = None,
    mission_phase_objective: str | None = None,
    now: float | None = None,
) -> int:
    """Migrate open bridge correlations across context-compression session rotation."""
    old_sid = (old_session_id or "").strip()
    new_sid = (new_session_id or "").strip()
    if not old_sid or not new_sid or old_sid == new_sid:
        return 0
    ts = time.time() if now is None else float(now)
    open_items = list_open_bridge_correlations(old_sid, hermes_home=hermes_home, now=ts)
    if not open_items:
        return 0

    new_path = bridge_correlation_file(new_sid, hermes_home=hermes_home)
    new_doc = _read_doc(new_path) or {}
    raw_new = new_doc.get("correlations")
    new_corrs = _prune_entries(raw_new, ts) if isinstance(raw_new, Mapping) else {}
    migrated = 0
    for item in open_items:
        cid = str(item.get("correlation_id") or "").strip()
        if not cid or cid in new_corrs:
            continue
        copied = {
            k: v
            for k, v in item.items()
            if not (
                k
                in {
                    "mission_phase_index",
                    "mission_phases_total",
                    "mission_phase_label",
                    "mission_phase_objective",
                    "max_mission_rounds",
                    "mission_reopen_phase",
                    "mission_reopen_reason",
                    "mission_reopen_evidence_sha256",
                }
                and (v is None or (k == "mission_reopen_phase" and v is False))
            )
        }
        copied["session_id"] = new_sid
        if mission_phase_index is not None:
            copied["mission_phase_index"] = int(mission_phase_index)
        if mission_phases_total is not None:
            copied["mission_phases_total"] = int(mission_phases_total)
        if mission_phase_label is not None:
            copied["mission_phase_label"] = str(mission_phase_label)
        if mission_phase_objective is not None:
            copied["mission_phase_objective"] = str(mission_phase_objective)
        new_corrs[cid] = copied
        migrated += 1

    if migrated > 0:
        try:
            _write_doc_atomic(
                new_path,
                {
                    "schema_version": 1,
                    "session_id": new_sid,
                    "updated_at": ts,
                    "correlations": new_corrs,
                },
            )
            clear_session_bridge_correlations(
                old_sid,
                hermes_home=hermes_home,
                reason=f"migrated_to:{new_sid}",
                now=ts,
            )
        except OSError:
            return 0
    return migrated
