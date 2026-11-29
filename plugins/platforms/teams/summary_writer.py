"""Pipeline-facing Teams outbound delivery (meeting-summary writer).

Lives inside the Teams platform plugin so the meeting pipeline reuses one Teams
"""

from __future__ import annotations

import html
import hashlib
import json
import os
from typing import Any, Callable, Optional
from urllib.parse import quote

from gateway.config import PlatformConfig
from agent.i18n import t
from gateway.platforms._shared import get_scoped_secret as _get_scoped_secret

import httpx


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


# (catalog key of the heading, payload attr); headings resolve through ``t()`` at render time.
_LIST_SECTIONS = (("platform.teams.summary.key_decisions", "key_decisions"),
                  ("platform.teams.summary.action_items", "action_items"),
                  ("platform.teams.summary.risks", "risks"))
# Env fallbacks for delivery config keys, applied only where nothing else set the key (access_token is a scoped secret).
_ENV_KEYS = {"delivery_mode": "TEAMS_DELIVERY_MODE", "incoming_webhook_url": "TEAMS_INCOMING_WEBHOOK_URL",
             "access_token": "TEAMS_GRAPH_ACCESS_TOKEN", "team_id": "TEAMS_TEAM_ID", "channel_id": "TEAMS_CHANNEL_ID", "chat_id": "TEAMS_CHAT_ID"}


def _compute_summary_hash(payload: Any) -> str:
    """Compute a SHA-256 hash of the summary content for dedup comparison.

    Hashes the structural summary fields (title, summary, action_items,
    key_decisions, risks) so that recurring meetings with new transcripts
    produce different hashes and trigger re-delivery.
    """
    if hasattr(payload, "to_dict"):
        d = payload.to_dict()
    elif isinstance(payload, dict):
        d = payload
    else:
        d = {}

    content = json.dumps(
        {
            "title": d.get("title"),
            "summary": d.get("summary"),
            "action_items": sorted(d.get("action_items") or []),
            "key_decisions": sorted(d.get("key_decisions") or []),
            "risks": sorted(d.get("risks") or []),
            "start_time": d.get("start_time"),
            "end_time": d.get("end_time"),
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(content.encode()).hexdigest()


class TeamsSummaryWriter:
    """Pipeline-facing Teams outbound delivery surface.

    This stays inside the existing Teams platform plugin so the meeting-pipeline
    PR can reuse one Teams integration surface instead of introducing a second
    adapter elsewhere in the gateway core.
    """

    def __init__(
        self, platform_config: PlatformConfig | None = None, *,
        graph_client: Any | None = None, transport: httpx.AsyncBaseTransport | None = None,
        graph_client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        # Graph delivery needs a Graph client: *graph_client*, or one *graph_client_factory* builds from
        # the resolved access token ("" = app-only credentials). The caller owns Graph auth (the
        # teams-pipeline plugin passes its own); without either, Graph mode fails and webhook mode works.
        self._platform_config, self._graph_client, self._transport = platform_config, graph_client, transport
        self._graph_client_factory = graph_client_factory

    async def write_summary(
        self,
        payload: Any,
        config: dict[str, Any] | None,
        existing_record: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        merged = self._resolve_delivery_config(config)

        # Dedup: skip delivery only if content hasn't changed.
        # For recurring meetings with new transcripts, the summary content
        # will differ — so we detect the hash mismatch and re-deliver.
        if existing_record and not _parse_bool(merged.get("force_resend"), default=False):
            new_hash = _compute_summary_hash(payload)
            stored_hash = existing_record.get("content_hash")
            if stored_hash and stored_hash == new_hash:
                return dict(existing_record)
            # Hash mismatch or no stored hash → deliver (new content)

        mode = str(merged.get("delivery_mode") or merged.get("mode") or "").strip().lower()
        if not mode:
            if merged.get("incoming_webhook_url"):
                mode = "incoming_webhook"
            elif merged.get("chat_id") or (
                merged.get("team_id") and merged.get("channel_id")
            ):
                mode = "graph"

        # Extract meeting chat ID from payload metadata (thread_id)
        meeting_chat_id = None
        try:
            meeting_ref = getattr(payload, "meeting_ref", None)
            if meeting_ref:
                metadata = getattr(meeting_ref, "metadata", None) or {}
                meeting_chat_id = (
                    metadata.get("thread_id")
                    or metadata.get("recap_data", {}).get("threadId")
                )
                # Fallback: extract from join_web_url
                if not meeting_chat_id:
                    join_url = getattr(meeting_ref, "join_web_url", "") or ""
                    if join_url:
                        import urllib.parse as _up
                        decoded = _up.unquote(join_url)
                        import re as _re
                        m = _re.search(r"(19:meeting_[A-Za-z0-9_\-]+@thread\.v2)", decoded)
                        if m:
                            meeting_chat_id = m.group(1)
        except Exception:
            pass

        if mode == "incoming_webhook":
            result = await self._write_summary_via_incoming_webhook(payload, merged)
        elif mode == "graph":
            result = await self._write_summary_via_graph(payload, merged, meeting_chat_id=meeting_chat_id)
        else:
            raise ValueError(
                "Teams delivery_mode must be 'incoming_webhook' or 'graph'."
            )

        # Store content hash for future dedup comparison
        result["content_hash"] = _compute_summary_hash(payload)
        return result

    def _resolve_delivery_config(self, config: dict[str, Any] | None) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        platform_cfg = self._platform_config
        if platform_cfg is not None:
            merged.update(dict(platform_cfg.extra or {}))
            if platform_cfg.token and "access_token" not in merged:
                merged["access_token"] = platform_cfg.token
            if platform_cfg.home_channel:
                merged.setdefault("channel_id", platform_cfg.home_channel.chat_id)
        merged.update(dict(config or {}))

        env_defaults = {
            "delivery_mode": os.getenv("TEAMS_DELIVERY_MODE", ""),
            "incoming_webhook_url": os.getenv("TEAMS_INCOMING_WEBHOOK_URL", ""),
            "access_token": _get_scoped_secret("TEAMS_GRAPH_ACCESS_TOKEN", ""),
            "team_id": os.getenv("TEAMS_TEAM_ID", ""),
            "channel_id": os.getenv("TEAMS_CHANNEL_ID", ""),
            "chat_id": os.getenv("TEAMS_CHAT_ID", ""),
        }
        for key, value in env_defaults.items():
            if value and not merged.get(key):
                merged[key] = value
        return merged

    async def _write_summary_via_incoming_webhook(
        self,
        payload: Any,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        # Lazy import — see module-level note. The teams plugin loads on
        # every CLI invocation as a side effect of plugin discovery, but
        # 99% of those processes never reach this method.
        import httpx
        webhook_url = str(config.get("incoming_webhook_url") or "").strip()
        if not webhook_url:
            raise ValueError("TEAMS_INCOMING_WEBHOOK_URL is required for incoming_webhook mode.")
        body = {"text": self._render_summary_markdown(payload)}
        async with httpx.AsyncClient(timeout=20.0, transport=self._transport) as client:
            response = await client.post(webhook_url, json=body)
            response.raise_for_status()
        return {
            "delivery_mode": "incoming_webhook",
            "webhook_url": webhook_url,
            "status_code": response.status_code,
            "delivered": True,
        }

    async def _write_summary_via_graph(
        self,
        payload: Any,
        config: dict[str, Any],
        *,
        meeting_chat_id: str | None = None,
    ) -> dict[str, Any]:
        graph_client = self._build_graph_client(config)
        # Priority: meeting chat ID (dynamic) > config chat_id > team/channel
        chat_id = str(meeting_chat_id or "").strip()
        if not chat_id:
            chat_id = str(config.get("chat_id") or "").strip()
        if chat_id:
            path = f"/chats/{quote(chat_id, safe='')}/messages"
            response = await graph_client.post_json(
                path,
                json_body={"body": {"contentType": "html", "content": self._render_summary_html(payload)}},
            )
            return {
                "delivery_mode": "graph",
                "target_type": "chat",
                "chat_id": chat_id,
                "message_id": (response or {}).get("id"),
                "web_url": (response or {}).get("webUrl"),
            }

        team_id = str(config.get("team_id") or "").strip()
        channel_id = str(config.get("channel_id") or "").strip()
        if not team_id or not channel_id:
            raise ValueError(
                "Graph delivery mode requires chat_id, or both team_id and channel_id."
            )
        path = (
            f"/teams/{quote(team_id, safe='')}/channels/"
            f"{quote(channel_id, safe='')}/messages"
        )
        response = await graph_client.post_json(
            path,
            json_body={"body": {"contentType": "html", "content": self._render_summary_html(payload)}},
        )
        return {
            "delivery_mode": "graph",
            "target_type": "channel",
            "team_id": team_id,
            "channel_id": channel_id,
            "message_id": (response or {}).get("id"),
            "web_url": (response or {}).get("webUrl"),
        }

    def _build_graph_client(self, config: dict[str, Any]) -> Any:
        if self._graph_client is not None:
            return self._graph_client
        if self._graph_client_factory is None:
            raise ValueError("Graph delivery mode needs a Microsoft Graph client: install the teams-pipeline "
                             "plugin, or use delivery_mode: incoming_webhook.")
        return self._graph_client_factory(str(config.get("access_token") or "").strip())

    def _render_summary_markdown(self, payload: Any) -> str:
        summary = self._text(getattr(payload, "summary", None), t("platform.teams.summary.empty"))
        lines = [f"**{self._title(payload)}**", "", t("platform.teams.summary.summary_line", summary=summary)]
        for heading_key, attr in _LIST_SECTIONS:
            lines += ["", f"{t(heading_key)}:", *self._bullet_lines(getattr(payload, attr, None))]
        return "\n".join(lines)

    def _render_summary_html(self, payload: Any) -> str:
        # Use pre-rendered template-driven HTML when available (pipeline v1.0+)
        rendered = getattr(payload, "rendered_html", None)
        if rendered and isinstance(rendered, str) and rendered.strip():
            return rendered

        summary = html.escape(self._text(getattr(payload, "summary", None), t("platform.teams.summary.empty")))
        blocks = [f"<h2>{html.escape(self._title(payload))}</h2>",
                  f"<h3>{html.escape(t('platform.teams.summary.heading'))}</h3>", f"<p>{summary}</p>"]
        for heading_key, attr in _LIST_SECTIONS:
            rendered = "".join(f"<li>{html.escape(str(item))}</li>" for item in (getattr(payload, attr, None) or []) if str(item).strip())
            blocks += [f"<h3>{html.escape(t(heading_key))}</h3>",
                       f"<ul>{rendered}</ul>" if rendered else f"<p>{html.escape(t('platform.teams.summary.none_item'))}</p>"]
        return "".join(blocks)

    @staticmethod
    def _title(payload: Any) -> str:
        title = getattr(payload, "title", None)
        if title:
            return str(title)
        meeting_ref = getattr(payload, "meeting_ref", None)
        meeting_id = (getattr(meeting_ref, "meeting_id", None) if meeting_ref else None)
        return t("platform.teams.summary.title", meeting_id=meeting_id or t("platform.teams.summary.title_fallback"))

    @staticmethod
    def _text(value: Any, default: str) -> str:
        text = str(value or "").strip()
        return text or default

    @classmethod
    def _bullet_lines(cls, values: Any) -> list[str]:
        items = [str(item).strip() for item in (values or []) if str(item).strip()]
        return [f"- {item}" for item in items] or ["- None"]
