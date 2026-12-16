"""Auth-failure tracking and 401-retry wrapper for HonchoSessionManager."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable

from agent.redact import redact_sensitive_text as _redact_sensitive_text

logger = logging.getLogger("plugins.memory.honcho.session")


class HonchoAuthError(RuntimeError):
    """Auth failure that survived a forced refresh and one retry. Raised, not swallowed, so
    callers can tell a rejected credential from an empty result."""


# Matched narrowly: a false positive spends a token rotation, and a lost rotation revokes the grant.
_AUTH_ERROR_MARKERS = (
    "invalid or expired access token",
    "authentication failed",
    "unauthorized",
)

# A 401 in text counts only with HTTP context ("HTTP 401", "status 401"), never as a bare number.
_HTTP_401_RE = re.compile(r"\b(?:http|status(?:[ _]code)?\s*[:=]?)\s*401\b")


def _is_auth_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    if status == 401:
        return True
    # The transport reported a concrete non-auth status; trust it over text.
    if isinstance(status, int) and status not in (0, 401):
        return False
    text = str(exc).lower()
    if _HTTP_401_RE.search(text):
        return True
    return any(marker in text for marker in _AUTH_ERROR_MARKERS)


_REAUTH_REQUIRED_MESSAGE = (
    "Honcho OAuth grant is revoked and cannot be refreshed; "
    "re-authenticate with 'hermes honcho setup'."
)


def _auth_error_message(exc: BaseException, *, auth_kind: str = "oauth") -> str:
    detail = _redact_sensitive_text(str(exc), force=True)
    if auth_kind == "local_placeholder":
        return (
            f'Honcho rejected placeholder "local" auth (self-hosted server has authentication enabled): {detail}. '
            "Configure a signed JWT in HONCHO_API_KEY (or honcho.json apiKey), or set HONCHO_LOCAL_AUTH=1 for non-JWT env keys."
        )
    if auth_kind == "static":
        return (
            f"Honcho rejected the configured static API key or JWT credential: {detail}. "
            "Verify HONCHO_API_KEY / honcho.json apiKey or run 'hermes honcho setup'."
        )
    return (
        f"Honcho rejected our credentials and a forced token refresh did not recover: {detail}. "
        "Re-authenticate with 'hermes honcho setup'."
    )


class SessionAuthMixin:
    """Auth state + ``_authed_call`` for HonchoSessionManager (state lives in __init__)."""

    def _record_auth_failure(self, exc: BaseException, *, auth_kind: str = "oauth") -> None:
        detail = _redact_sensitive_text(str(exc), force=True)
        if auth_kind == "local_placeholder":
            if self._auth_failure is None:
                logger.error(
                    'Honcho authentication failed: placeholder "local" auth was rejected by an auth-enabled '
                    "self-hosted server; memory sync and recall are paused until HONCHO_API_KEY or "
                    "honcho.json apiKey is configured: %s",
                    detail,
                )
            self._auth_failure = (
                f'placeholder "local" auth rejected by auth-enabled self-hosted server ({detail}); '
                "configure HONCHO_API_KEY or honcho.json apiKey"
            )
            return
        if auth_kind == "static":
            if self._auth_failure is None:
                logger.error(
                    "Honcho authentication failed: static API key or JWT credential was rejected; "
                    "memory sync and recall are paused until HONCHO_API_KEY or honcho.json apiKey is updated: %s",
                    detail,
                )
            self._auth_failure = f"static API key or JWT credential rejected ({detail})"
            return
        if self._auth_failure is None:
            logger.error("Honcho authentication failed and token refresh did not recover; "
                         "memory sync and recall are paused until the user re-authenticates: %s", detail)
        self._auth_failure = detail

    def _classify_auth_failure(self, failed_token: str | None) -> str:
        """Classify a 401 credential context into ``local_placeholder``, ``oauth``, or ``static``."""
        from plugins.memory.honcho import oauth
        from plugins.memory.honcho.client import _host_block, resolve_effective_api_key
        from utils import read_json_or_empty

        token_str = failed_token if isinstance(failed_token, str) else None
        if token_str == "local":
            return "local_placeholder"

        cfg_key = getattr(self._config, "api_key", None)
        cfg_key_str = cfg_key if isinstance(cfg_key, str) else None
        if (token_str and oauth.is_oauth_access_token(token_str)) or (
            cfg_key_str and oauth.is_oauth_access_token(cfg_key_str)
        ):
            return "oauth"

        raw_attr = getattr(self._config, "raw", None)
        raw = raw_attr if isinstance(raw_attr, dict) else {}
        host = getattr(self._config, "host", "") or ""
        if host and raw and oauth.OAuthCredential.from_host_block(_host_block(raw, host)) is not None:
            return "oauth"

        if host and not raw:
            try:
                disk_raw = read_json_or_empty(self._bound_config_path())
                if oauth.OAuthCredential.from_host_block(_host_block(disk_raw, host)) is not None:
                    return "oauth"
            except Exception:
                pass

        if token_str is None and self._config is not None:
            try:
                _, source = resolve_effective_api_key(self._config)
                if source == "local_placeholder":
                    return "local_placeholder"
            except Exception:
                pass

        return "static"

    def _clear_auth_failure(self) -> None:
        if self._auth_failure is not None:
            logger.info("Honcho authentication recovered; memory sync and recall resumed")
            self._auth_failure = None
            self._auth_notice_emitted = False

    def pop_auth_notice(self) -> str | None:
        """Return the pending auth-failure message once; later calls return None."""
        if self._auth_failure is None or self._auth_notice_emitted:
            return None
        self._auth_notice_emitted = True
        return self._auth_failure

    def _bound_config_path(self) -> Path:
        """Config path for OAuth checks, bound to this manager's profile: background threads can't
        see the ContextVar-backed ambient profile, so the bound path keeps them on THIS profile's
        honcho.json; ambient resolution is only the fallback for configless managers (tests)."""
        from plugins.memory.honcho.client import HonchoClientConfig, resolve_config_path

        return self._config.bound_config_path() if isinstance(self._config, HonchoClientConfig) else resolve_config_path()

    def _reauth_required(self) -> bool:
        """True when the grant is dead and only a new login can fix it (no network call)."""
        try:
            from plugins.memory.honcho import oauth

            # Fast path: runs before every SDK call, so skip path resolution when nothing is dead.
            host = getattr(self._config, "host", "") or ""
            return bool(oauth.any_dead_grants() and host and oauth.reauth_required(self._bound_config_path(), host))
        except Exception:
            return False

    def _force_reauth(self, failed_access_token: str | None = None) -> bool:
        """Rotate the token after a 401 and rebind the client. False for a static API key, a dead
        grant, or a failed exchange. ``failed_access_token`` is the bearer the operation sent; sibling
        waiters rotate the live client's ``api_key`` in place, so it cannot be read back here."""
        try:
            from plugins.memory.honcho import oauth
            from plugins.memory.honcho.client import reset_honcho_client

            host = getattr(self._config, "host", "") or ""
            if not host:
                return False
            token = oauth.force_refresh_token(self._bound_config_path(), host, failed_access_token=failed_access_token)
            if not token:
                return False
            if not oauth.apply_token_to_client(self.honcho, token):
                # SDK shape changed: rebuild the client and drop objects holding the old transport.
                reset_honcho_client()
                with self._cache_lock:
                    self._client_generation += 1
                    self._peers_cache.clear()
                    self._sessions_cache.clear()
            return True
        except Exception:
            logger.warning("Honcho post-401 token refresh failed", exc_info=True)
            return False

    def _authed_call(self, op_name: str, operation: Callable[[], Any]) -> Any:
        """Run an authenticated SDK operation, forcing one token refresh on a 401. ``operation``
        must re-resolve peer/session objects itself: a failed in-place refresh rebuilds the
        client, orphaning objects captured earlier."""
        if self._reauth_required():
            exc = HonchoAuthError(_REAUTH_REQUIRED_MESSAGE)
            self._record_auth_failure(exc)
            raise exc
        # Snapshot the bearer first: after a 401 the client's api_key may already hold a sibling's rotation.
        try:
            failed_token = getattr(getattr(self.honcho, "_http", None), "api_key", None)
        except Exception:
            failed_token = None
        try:
            result = operation()
        except HonchoAuthError:
            raise
        except Exception as e:
            if not _is_auth_error(e):
                raise
            auth_kind = self._classify_auth_failure(failed_token)
            if auth_kind != "oauth":
                self._record_auth_failure(e, auth_kind=auth_kind)
                raise HonchoAuthError(_auth_error_message(e, auth_kind=auth_kind)) from e
            logger.warning("Honcho %s hit an auth error; forcing token refresh and retrying once: %s",
                           op_name, _redact_sensitive_text(str(e), force=True))
            if not self._force_reauth(failed_access_token=failed_token):
                self._record_auth_failure(e, auth_kind="oauth")
                raise HonchoAuthError(_auth_error_message(e, auth_kind="oauth")) from e
            try:
                result = operation()
            except Exception as retry_exc:
                if not _is_auth_error(retry_exc):
                    raise
                self._record_auth_failure(retry_exc, auth_kind="oauth")
                raise HonchoAuthError(_auth_error_message(retry_exc, auth_kind="oauth")) from retry_exc
        self._clear_auth_failure()
        return result
