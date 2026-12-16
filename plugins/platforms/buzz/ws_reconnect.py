"""Deep WebSocket disconnect classification, bounded-jitter backoff, and outage telemetry for Buzz.

Isolates Nostr/WebSocket disconnect taxonomy, secret-safe error sanitization, bounded ±25%
exponential reconnect jitter, minimum-stable-session dwell hysteresis, and ``platform_metrics``
serialization behind a narrow, pure-Python interface with injectable clocks and RNG.
"""

import random
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Callable, Optional

ALL_WS_ERROR_CODES: tuple[str, ...] = (
    "ws_handshake_http_5xx",
    "ws_handshake_http_4xx",
    "ws_auth_failed",
    "ws_idle_timeout",
    "ws_handshake_timeout",
    "ws_relay_closed",
    "ws_connection_closed",
    "ws_network_error",
    "ws_disconnect",
)

_HTTP_STATUS_RE = re.compile(r"\bHTTP[/\s]+(\d{3})\b", re.IGNORECASE)
_AUTH_ERROR_RE = re.compile(
    r"(?:nip-42\s+auth|websocket\s+auth\s+(?:rejected|failed)|\bauth\s+(?:challenge|rejected|failed)\b)",
    re.IGNORECASE,
)
_CONTROL_WS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\s]+")
_URL_USERINFO_RE = re.compile(r"((?:wss?|https?)://)[^/\s@]+@")
_URL_QUERY_RE = re.compile(r"((?:wss?|https?)://[^\s?#]+)\?[^\s#]+")
_NSEC_KEY_RE = re.compile(r"\bnsec1[02-9ac-hj-np-z]{10,}\b", re.IGNORECASE)
_HEX64_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
_SECRET_KV_RE = re.compile(r"(?i)\b(token|secret|password|api_key|private_key)=[^\s&;,]+")
_NETWORK_PHRASES: tuple[str, ...] = (
    "connection refused",
    "connection reset",
    "network is unreachable",
    "host is unreachable",
    "broken pipe",
    "connection aborted",
    "name resolution",
    "getaddrinfo",
    "dns",
)


@dataclass(frozen=True)
class DisconnectReport:
    error_code: str
    error_message: str
    attempt: int
    retrying_since: str


@dataclass(frozen=True)
class ReconnectReport:
    attempts: int
    downtime_s: float
    last_error_code: str
    last_error: str
    reconnected_at: str


def _format_utc(now_utc: Optional[datetime] = None) -> str:
    dt = datetime.now(UTC) if now_utc is None else now_utc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return dt.isoformat()


def sanitize_ws_error(exc: BaseException, *, max_len: int = 240) -> str:
    """Return a single-line, secret-redacted, control-stripped error summary bounded to ``max_len``."""
    raw = _CONTROL_WS_RE.sub(" ", str(exc)).strip()
    if not raw:
        raw = type(exc).__name__
    redacted = _URL_USERINFO_RE.sub(r"\1<redacted>@", raw)
    redacted = _URL_QUERY_RE.sub(r"\1?<redacted>", redacted)
    redacted = _NSEC_KEY_RE.sub("nsec1<redacted>", redacted)
    redacted = _HEX64_RE.sub("<redacted_hex64>", redacted)
    redacted = _SECRET_KV_RE.sub(r"\1=<redacted>", redacted)
    bound = max(16, int(max_len))
    if len(redacted) <= bound:
        return redacted
    return redacted[: bound - 3].rstrip() + "..."


def _extract_http_status_code(exc: BaseException, raw_text: str) -> Optional[int]:
    resp = getattr(exc, "response", None)
    for candidate in (getattr(resp, "status_code", None), getattr(exc, "status_code", None)):
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return candidate
    match = _HTTP_STATUS_RE.search(raw_text)
    return int(match.group(1)) if match else None


def _is_ws_connection_closed(exc: BaseException, lowered: str) -> bool:
    if any(cls.__name__.startswith("ConnectionClosed") for cls in type(exc).__mro__):
        return True
    return "no close frame" in lowered or "connection closed" in lowered


def classify_ws_disconnect(exc: BaseException) -> str:
    """Classify a WebSocket disconnect/handshake error into a source-controlled ``snake_case`` code."""
    raw = str(exc) or ""
    lowered = raw.lower()

    status_code = _extract_http_status_code(exc, raw)
    if status_code is not None:
        if status_code in (401, 403):
            return "ws_auth_failed"
        if 500 <= status_code <= 599:
            return "ws_handshake_http_5xx"
        if 400 <= status_code <= 499:
            return "ws_handshake_http_4xx"

    # Tight NIP-42 AUTH check: never match arbitrary ConnectionError (idle watchdog & CLOSED also use ConnectionError).
    if _AUTH_ERROR_RE.search(raw):
        return "ws_auth_failed"

    if "went silent" in lowered or "keepalive probe failed" in lowered:
        return "ws_idle_timeout"

    if isinstance(exc, TimeoutError) or "timed out" in lowered:
        return "ws_handshake_timeout"

    if _is_ws_connection_closed(exc, lowered):
        return "ws_connection_closed"

    if (
        "relay closed the websocket" in lowered
        or "subscription closed" in lowered
        or "relay closed subscription" in lowered
        or (type(exc) is ConnectionError and not any(p in lowered for p in _NETWORK_PHRASES))
    ):
        return "ws_relay_closed"

    if isinstance(exc, OSError):
        return "ws_network_error"

    return "ws_disconnect"


def compute_backoff_delay(
    attempt: int,
    *,
    initial: float = 1.0,
    cap: float = 30.0,
    jitter_ratio: float = 0.25,
    rng: Callable[[], float] = random.random,
) -> float:
    """Bounded ±25% exponential reconnect delay strictly within ``[0.75 * base, min(1.25 * base, cap)]``."""
    n = max(1, int(attempt))
    base = min(float(initial) * (2 ** (n - 1)), float(cap))
    low = base * (1.0 - float(jitter_ratio))
    high = min(base * (1.0 + float(jitter_ratio)), float(cap))
    sample = min(max(float(rng()), 0.0), 1.0)
    return low + (high - low) * sample


class WsReconnectTracker:
    """Tracks WebSocket disconnect windows, dwell-guarded backoff, and ``platform_metrics``."""

    def __init__(self, *, min_stable_s: float = 15.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.min_stable_s: float = max(0.0, float(min_stable_s))
        self._clock: Callable[[], float] = clock
        self.ever_connected: bool = False
        self.reconnect_count: int = 0
        self.consecutive_failures: int = 0
        self.retrying_since: Optional[str] = None
        self.last_disconnect_at: Optional[str] = None
        self.last_disconnect_code: Optional[str] = None
        self.last_disconnect_reason: Optional[str] = None
        self.last_reconnect_at: Optional[str] = None
        self.last_downtime_s: Optional[float] = None
        self._disconnected_at_mono: Optional[float] = None
        self._connected_at_mono: Optional[float] = None
        self._carried_failures: int = 0

    @property
    def is_reconnecting(self) -> bool:
        return self._disconnected_at_mono is not None

    def record_disconnect(
        self,
        exc: BaseException,
        *,
        now_mono: Optional[float] = None,
        now_utc: Optional[datetime] = None,
    ) -> DisconnectReport:
        mono = self._clock() if now_mono is None else float(now_mono)
        stamp = _format_utc(now_utc)
        if self._disconnected_at_mono is None:
            if self._connected_at_mono is not None and (mono - self._connected_at_mono) >= self.min_stable_s:
                self._carried_failures = 0
            self.consecutive_failures = self._carried_failures + 1
            self._disconnected_at_mono = mono
            self.retrying_since = stamp
        else:
            self.consecutive_failures += 1

        code = classify_ws_disconnect(exc)
        reason = sanitize_ws_error(exc)
        self.last_disconnect_at = stamp
        self.last_disconnect_code = code
        self.last_disconnect_reason = reason
        return DisconnectReport(
            error_code=code,
            error_message=reason,
            attempt=self.consecutive_failures,
            retrying_since=self.retrying_since or stamp,
        )

    def record_connected(
        self,
        *,
        now_mono: Optional[float] = None,
        now_utc: Optional[datetime] = None,
    ) -> Optional[ReconnectReport]:
        mono = self._clock() if now_mono is None else float(now_mono)
        if not self.ever_connected:
            self.ever_connected = True
            self.consecutive_failures = 0
            self._disconnected_at_mono = None
            self._connected_at_mono = mono
            self.retrying_since = None
            self._carried_failures = 0
            return None
        if self._disconnected_at_mono is None:
            self._connected_at_mono = mono
            self._carried_failures = 0
            return None

        downtime_s = round(max(0.0, mono - self._disconnected_at_mono), 2)
        attempts = max(1, self.consecutive_failures)
        stamp = _format_utc(now_utc)

        self.reconnect_count += 1
        self._carried_failures = attempts
        self.consecutive_failures = 0
        self._disconnected_at_mono = None
        self._connected_at_mono = mono
        self.retrying_since = None
        self.last_reconnect_at = stamp
        self.last_downtime_s = downtime_s
        return ReconnectReport(
            attempts=attempts,
            downtime_s=downtime_s,
            last_error_code=self.last_disconnect_code or "ws_disconnect",
            last_error=self.last_disconnect_reason or "",
            reconnected_at=stamp,
        )

    def next_backoff_delay(self, *, rng: Callable[[], float] = random.random) -> float:
        attempt = self.consecutive_failures or self._carried_failures or 1
        return compute_backoff_delay(attempt, rng=rng)

    def snapshot_metrics(self) -> dict[str, Any]:
        return {
            "reconnect_count": self.reconnect_count,
            "consecutive_failures": self.consecutive_failures,
            "last_disconnect_at": self.last_disconnect_at,
            "last_disconnect_code": self.last_disconnect_code,
            "last_disconnect_reason": self.last_disconnect_reason,
            "last_reconnect_at": self.last_reconnect_at,
            "last_downtime_s": self.last_downtime_s,
        }
