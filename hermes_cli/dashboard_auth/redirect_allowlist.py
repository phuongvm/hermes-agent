"""Trusted HTTPS Webapp origin allowlist and native PKCE redirect validation.

Isolates server-side configuration loading, exact-origin HTTPS normalization,
and reject-only ``redirect_uri`` validation for browser-hosted Hermes Webapps
completing RFC 8252 native PKCE sign-in against remote gateways.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import urllib.parse
from typing import Callable

from fastapi import HTTPException

from hermes_cli.dashboard_auth.prefix import _REJECT_CHARS, _warn_once

logger = logging.getLogger(__name__)

CALLBACK_PATH = "/webapp/gateway-connections/oauth/callback"
PUBLIC_REDIRECT_FLOW_ID = "native_pkce_public_redirect"
ENV_ALLOWED_WEBAPP_REDIRECT_ORIGINS = "HERMES_DASHBOARD_ALLOWED_WEBAPP_REDIRECT_ORIGINS"
_UNIFORM_REJECT_DETAIL = "redirect_uri is not allowed"

_warned_malformed_redirect_origins: set = set()


def _warn_malformed_origin(source: str, raw: object) -> None:
    cleaned = repr(raw)
    _warn_once(
        _warned_malformed_redirect_origins,
        (source, cleaned),
        cleaned,
        "%s entry %r was ignored because it is not a canonical root HTTPS Webapp origin "
        "(expected https://<ascii-host>[:<non-443-port>] with no path, query, fragment, "
        "wildcard, IP literal, or single-label host).",
        source,
        raw,
    )


def _is_valid_dns_hostname(hostname: str) -> bool:
    """True when *hostname* is a multi-label ASCII DNS name (no IP literals or numeric TLDs)."""
    if not hostname or "." not in hostname or len(hostname) > 253:
        return False
    if hostname.startswith(".") or hostname.endswith(".") or ".." in hostname:
        return False
    labels = hostname.split(".")
    if labels[-1].isdigit():
        return False
    for label in labels:
        if not label or len(label) > 63:
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
        if not all(ch.isalnum() or ch == "-" for ch in label):
            return False
    return True


def normalize_webapp_redirect_origin(raw: str) -> str:
    """Return canonical ``https://<lowercase-ascii-host>[:<non-443-port>]`` or ``""``."""
    if not isinstance(raw, str) or not raw:
        return ""
    if (
        not raw.isascii()
        or "\\" in raw
        or "*" in raw
        or "#" in raw
        or "?" in raw
        or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw)
        or any(ch in _REJECT_CHARS for ch in raw)
    ):
        return ""
    try:
        parsed = urllib.parse.urlparse(raw)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme != "https" or not parsed.netloc or not hostname:
        return ""
    if parsed.path != "" or parsed.params != "" or parsed.query != "" or parsed.fragment != "":
        return ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return ""
    if "%" in parsed.netloc or "[" in parsed.netloc or "]" in parsed.netloc:
        return ""
    if parsed.netloc.endswith(":"):
        return ""
    try:
        ipaddress.ip_address(hostname)
        return ""
    except ValueError:
        pass
    canonical_host = hostname.lower()
    if not _is_valid_dns_hostname(canonical_host):
        return ""
    if port is not None:
        if not (1 <= port <= 65535):
            return ""
        _, port_str = parsed.netloc.rsplit(":", 1)
        if port_str != str(port):
            return ""
    if port in (None, 443):
        return f"https://{canonical_host}"
    return f"https://{canonical_host}:{port}"


def _load_configured_origins() -> object:
    try:
        from hermes_cli.config import load_config
    except ImportError:
        return []
    try:
        cfg = load_config()
    except Exception as exc:
        logger.debug(
            "dashboard-auth.redirect_allowlist: load_config() raised %s; "
            "falling back to empty allowlist",
            exc,
            exc_info=True,
        )
        return []
    dashboard = cfg.get("dashboard") if isinstance(cfg, dict) else None
    oauth = dashboard.get("oauth") if isinstance(dashboard, dict) else None
    if not isinstance(oauth, dict):
        return []
    return oauth.get("allowed_webapp_redirect_origins", [])


def resolve_allowed_webapp_redirect_origins() -> frozenset[str]:
    """Resolve trusted HTTPS Webapp origins from env (when non-blank) or ``config.yaml``."""
    env_raw = os.environ.get(ENV_ALLOWED_WEBAPP_REDIRECT_ORIGINS, "")
    if env_raw and env_raw.strip():
        source = f"{ENV_ALLOWED_WEBAPP_REDIRECT_ORIGINS} env var"
        raw_items: list[object] = [item.strip() for item in env_raw.split(",") if item.strip()]
    else:
        source = "dashboard.oauth.allowed_webapp_redirect_origins in config.yaml"
        loaded = _load_configured_origins()
        if loaded is None:
            return frozenset()
        if not isinstance(loaded, list):
            _warn_malformed_origin(source, loaded)
            return frozenset()
        raw_items = loaded

    valid: set[str] = set()
    for item in raw_items:
        normalized = normalize_webapp_redirect_origin(item) if isinstance(item, str) else ""
        if normalized:
            valid.add(normalized)
        else:
            _warn_malformed_origin(source, item)
    return frozenset(valid)


def _reject_redirect() -> HTTPException:
    return HTTPException(status_code=400, detail=_UNIFORM_REJECT_DETAIL)


def validate_native_redirect_uri(
    raw: str,
    *,
    allowed_origins: frozenset[str] | None = None,
    loopback_validator: Callable[[str], str] | None = None,
) -> str:
    """Validate *raw* as either an RFC 8252 loopback URI or an allowlisted HTTPS Webapp callback."""
    if loopback_validator is None:
        from hermes_cli.dashboard_auth.routes import (
            _validate_loopback_redirect_uri as loopback_validator,
        )

    if not isinstance(raw, str) or not raw:
        return loopback_validator(raw)

    if not raw.lstrip().lower().startswith("https:"):
        return loopback_validator(raw)

    if (
        not raw.startswith("https://")
        or not raw.isascii()
        or "\\" in raw
        or "#" in raw
        or "?" in raw
        or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw)
        or any(ch in _REJECT_CHARS for ch in raw)
    ):
        raise _reject_redirect()

    try:
        parsed = urllib.parse.urlparse(raw)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise _reject_redirect() from exc

    if parsed.scheme != "https" or not parsed.netloc or not hostname:
        raise _reject_redirect()
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise _reject_redirect()
    if "%" in parsed.netloc or "[" in parsed.netloc or "]" in parsed.netloc:
        raise _reject_redirect()
    if parsed.netloc.endswith(".") or parsed.netloc.endswith(":"):
        raise _reject_redirect()
    if hostname.endswith(".") or hostname.startswith(".") or ".." in hostname:
        raise _reject_redirect()
    if port is not None and not (1 <= port <= 65535):
        raise _reject_redirect()

    canonical_host = hostname.lower()
    canonical_netloc = canonical_host if port in (None, 443) else f"{canonical_host}:{port}"
    if parsed.netloc != canonical_netloc:
        raise _reject_redirect()

    if parsed.params != "" or parsed.query != "" or parsed.fragment != "":
        raise _reject_redirect()
    if parsed.path != CALLBACK_PATH:
        raise _reject_redirect()

    canonical_uri = f"https://{canonical_netloc}{CALLBACK_PATH}"
    if raw != canonical_uri:
        raise _reject_redirect()

    origins = (
        resolve_allowed_webapp_redirect_origins()
        if allowed_origins is None
        else allowed_origins
    )
    if f"https://{canonical_netloc}" not in origins:
        raise _reject_redirect()
    return canonical_uri
