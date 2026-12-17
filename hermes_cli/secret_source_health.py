"""Per-home health of external secret sources (Vaultwarden, Bitwarden, 1Password, ...).

``env_loader`` reports the outcome of every secret-source pass here. This module owns three things the
pass itself must not care about:

* the per-home health record (``ok`` / ``degraded``) that ``/api/status`` exposes as ``components.secrets``;
* a rate-limited structured ``secret_source_failed`` WARNING. It carries source names, error kinds,
  counts and env-var NAMES only, never a value;
* the degraded re-pull backoff (30 s, doubling, capped at 300 s, monotonic clock). After the first fetch
  attempt the process-global pass latches the home as applied, so a vault that was locked or unreachable
  at boot stayed empty until a gateway restart. ``repull_due`` tells the pass when a degraded home may
  re-fetch, and the home heals on its own once the vault answers again.

Nothing here holds or logs a secret value.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any

from hermes_constants import hermes_home_key

logger = logging.getLogger("hermes_cli.env_loader")

REPULL_INITIAL_S = 30.0
REPULL_MAX_S = 300.0
FAILURE_LOG_WINDOW_S = 300.0

# Placeholder values left in .env for names a vault manages (``__VAULTWARDEN_MANAGED__``, ...).
_MANAGED_PLACEHOLDER = re.compile(r"^__[A-Z0-9_]+__$")

_clock = time.monotonic  # monkeypatched by tests

_LOCK = threading.Lock()
_HEALTH: dict[str, dict[str, Any]] = {}
# home key -> (monotonic time the next re-pull is due, delay used to compute it)
_REPULL: dict[str, tuple[float, float]] = {}
# home key -> (monotonic time of the last emitted warning, signature it carried, suppressed since)
_FAILURE_LOG: dict[str, tuple[float, tuple, int]] = {}


def is_unresolved(value: str | None) -> bool:
    """True when *value* leaves a credential unusable: unset, blank, or a vault-managed placeholder."""
    if value is None:
        return True
    text = value.strip()
    return not text or bool(_MANAGED_PLACEHOLDER.match(text))


def declared_names(secrets_cfg: Mapping[str, Any] | None, source_names: Iterable[str]) -> set[str]:
    """Env-var names the given sources are configured to supply (the ``env:`` map of mapped sources)."""
    names: set[str] = set()
    if not isinstance(secrets_cfg, Mapping):
        return names
    for source in source_names:
        section = secrets_cfg.get(source)
        env_map = section.get("env") if isinstance(section, Mapping) else None
        if isinstance(env_map, Mapping):
            names.update(n for n in env_map if isinstance(n, str) and n)
    return names


def record_pass(
    hermes_home,
    *,
    failed: Mapping[str, str | None],
    missing: Iterable[str],
    preserved: int,
) -> dict[str, Any]:
    """Record one secret-source pass for *hermes_home* and return its health record.

    *failed* maps each failed source name to its error kind (or None). *missing* holds the declared
    names still unresolved after the pass and after preservation. Degraded passes log a rate-limited
    WARNING and arm the re-pull backoff. A healthy pass clears the backoff and logs the recovery once.
    """
    home_key = hermes_home_key(hermes_home)
    missing_names = sorted(set(missing))
    failed_sources = sorted(failed)
    degraded = bool(failed_sources or missing_names)
    now = _clock()
    record: dict[str, Any] = {
        "status": "degraded" if degraded else "ok",
        "failed_sources": failed_sources,
        "preserved_count": int(preserved),
        "missing_count": len(missing_names),
        "missing": missing_names,  # names only; never exposed on the public status payload
    }
    with _LOCK:
        previous = _HEALTH.get(home_key)
        _HEALTH[home_key] = record
        if degraded:
            _, last_delay = _REPULL.get(home_key, (0.0, 0.0))
            delay = REPULL_INITIAL_S if last_delay <= 0 else min(last_delay * 2, REPULL_MAX_S)
            _REPULL[home_key] = (now + delay, delay)
            emit, suppressed = _should_log_failure(home_key, now, failed_sources, missing_names)
        else:
            _REPULL.pop(home_key, None)
            _FAILURE_LOG.pop(home_key, None)
            emit, suppressed = False, 0
    if degraded and emit:
        kinds = sorted({str(kind) for kind in failed.values() if kind})
        logger.warning(
            "secret_source_failed source=%s kind=%s preserved=%d missing=[%s] retry_in=%ds suppressed=%d",
            ",".join(failed_sources) or "-", ",".join(kinds) or "-", int(preserved),
            ",".join(missing_names), int(_REPULL[home_key][1]), suppressed,
        )
    elif not degraded and previous is not None and previous.get("status") == "degraded":
        logger.info("secret_source_recovered home=%s", home_key)
    return dict(record)


def _should_log_failure(home_key: str, now: float, failed: list[str], missing: list[str]) -> tuple[bool, int]:
    """Once per window per home, or at once when the failure signature changes. Caller holds _LOCK."""
    signature = (tuple(failed), tuple(missing))
    last = _FAILURE_LOG.get(home_key)
    if last is not None:
        last_at, last_sig, suppressed = last
        if last_sig == signature and now - last_at < FAILURE_LOG_WINDOW_S:
            _FAILURE_LOG[home_key] = (last_at, last_sig, suppressed + 1)
            return False, 0
        _FAILURE_LOG[home_key] = (now, signature, 0)
        return True, suppressed
    _FAILURE_LOG[home_key] = (now, signature, 0)
    return True, 0


def repull_due(hermes_home) -> bool:
    """True when *hermes_home* is degraded and its backoff interval has elapsed."""
    home_key = hermes_home_key(hermes_home)
    with _LOCK:
        entry = _REPULL.get(home_key)
    return entry is not None and _clock() >= entry[0]


def health(hermes_home, *, include_names: bool = False) -> dict[str, Any] | None:
    """The last recorded health for *hermes_home*, or None when no secret source ran for it.

    The default shape is safe for the public ``/api/status`` payload: status, failed source names and
    counts only. ``include_names`` adds the missing env-var names for authenticated diagnostics.
    """
    home_key = hermes_home_key(hermes_home)
    with _LOCK:
        record = _HEALTH.get(home_key)
        retry = _REPULL.get(home_key)
    if record is None:
        return None
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in record.items() if k != "missing"}
    if include_names:
        out["missing"] = list(record["missing"])
    if retry is not None:
        out["retry_in_s"] = max(0, int(round(retry[0] - _clock())))
    return out


def forget(hermes_home=None) -> None:
    """Drop recorded health (all homes when None): the home has no secret source any more, or tests."""
    with _LOCK:
        if hermes_home is None:
            _HEALTH.clear()
            _REPULL.clear()
            _FAILURE_LOG.clear()
            return
        home_key = hermes_home_key(hermes_home)
        _HEALTH.pop(home_key, None)
        _REPULL.pop(home_key, None)
        _FAILURE_LOG.pop(home_key, None)
