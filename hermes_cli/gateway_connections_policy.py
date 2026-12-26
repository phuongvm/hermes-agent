"""Self-relay prevention, asymmetric host tenant policy, and registry auto-heal.

Deep policy module backing :mod:`hermes_cli.gateway_connections`,
:mod:`hermes_cli.webapp_relay_target`, and :mod:`hermes_cli.web_routers.webapp`.
Keeps :mod:`hermes_cli.gateway_connections_normalize` 100% pure so cross-language
``normalize_cases.json`` parity with Electron ``connection-registry.ts`` remains untouched.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import urlsplit

from hermes_cli import ui_preferences
from hermes_cli.cloud_agents.self_id import own_identity
from hermes_cli.cloud_agents.sync import url_key
from hermes_cli.gateway_connections_normalize import (
    LOCAL_CONNECTION_ID,
    REGISTRY_QUARANTINE_CAP,
    ConnectionStoreError,
    normalize_remote_base_url,
)

__all__ = [
    "ALL_FLEET_TENANT_DOMAINS",
    "CROSS_TENANT_QUARANTINE_REASON",
    "SELF_RELAY_QUARANTINE_REASON",
    "TENANT_DOMAINS",
    "VALID_TENANTS",
    "HostTenantPolicy",
    "heal_registry",
    "is_remote_url_allowed",
    "is_self_relay_url",
    "own_self_urls",
    "resolve_host_tenant_policy",
]

VALID_TENANTS: frozenset[str] = frozenset({"ptdev", "inspire-robotics"})
TENANT_DOMAINS: dict[str, tuple[str, ...]] = {
    "ptdev": ("ptdev.vip",),
    "inspire-robotics": ("inspire-robotics.com",),
}
ALL_FLEET_TENANT_DOMAINS: tuple[str, ...] = ("ptdev.vip", "inspire-robotics.com")
SELF_RELAY_QUARANTINE_REASON = "self-relay-auto-healed"
CROSS_TENANT_QUARANTINE_REASON = "cross-tenant-blocked"


@dataclass(frozen=True)
class HostTenantPolicy:
    """Resolved outbound saved-connection and relay tenant policy for this Hermes host."""

    tenant: Optional[str] = None
    allowed_remote_domains: tuple[str, ...] = ()
    denied_remote_domains: tuple[str, ...] = ()
    allowed_remote_tenants: tuple[str, ...] = ()

    @property
    def enforced(self) -> bool:
        return bool(self.denied_remote_domains or self.allowed_remote_domains)


def _resolved_root(root: Optional[Path] = None) -> Path:
    return Path(root).resolve() if root is not None else ui_preferences.store_path().parent


def _read_home_config(home: Path) -> Mapping[str, Any]:
    """Read effective host config for *home* through :class:`ConfigStore` (via ``config_backend``)."""
    from hermes_cli.config_effective import RootConfigUnavailable
    from hermes_cli.config_store import ConfigLayer, ConfigStore, OnReadError

    try:
        doc = ConfigStore.for_home(home).read(
            ConfigLayer.EFFECTIVE,
            on_error=OnReadError.RECOVER,
            readonly=True,
            backup=False,
        )
    except RootConfigUnavailable:
        return {}
    return doc if isinstance(doc, Mapping) else {}


def _merged_host_config(root: Optional[Path] = None) -> dict[str, Any]:
    """Load effective host config, overlaying active profile config onto the root store config."""
    from hermes_cli.config_store import ConfigLayer, ConfigStore, OnReadError

    resolved_root = _resolved_root(root)
    merged: dict[str, Any] = dict(_read_home_config(resolved_root))
    active = ConfigStore.active().read(
        ConfigLayer.EFFECTIVE,
        on_error=OnReadError.RECOVER,
        readonly=True,
        backup=False,
    )
    if isinstance(active, Mapping):
        for section in ("dashboard", "webapp", "gateway"):
            base_sec = merged.get(section)
            act_sec = active.get(section)
            if isinstance(base_sec, Mapping) and isinstance(act_sec, Mapping):
                merged[section] = {**base_sec, **act_sec}
            elif isinstance(act_sec, Mapping):
                merged[section] = dict(act_sec)
    return merged


def _canonical_url_set(urls: Iterable[Any]) -> frozenset[str]:
    out: set[str] = set()
    for raw in urls:
        key = url_key(raw)
        if key:
            out.add(key)
    return frozenset(out)


def own_self_urls(app_state: Any = None, *, root: Optional[Path] = None) -> frozenset[str]:
    """Canonical public URLs identifying this Hermes instance (`dashboard.public_url` + `webapp.public_url`)."""
    urls: set[str] = set(own_identity(app_state).urls)
    cfg = _read_home_config(_resolved_root(root))
    for section_name in ("dashboard", "webapp"):
        section = cfg.get(section_name)
        if isinstance(section, Mapping):
            key = url_key(section.get("public_url"))
            if key:
                urls.add(key)
    return frozenset(u for u in urls if u)


def is_self_relay_url(
    url: Any,
    self_urls: Optional[Iterable[str]] = None,
    *,
    app_state: Any = None,
) -> bool:
    """True when *url* canonicalizes to one of this host's own public URLs."""
    candidate = url_key(url)
    if not candidate:
        return False
    known = own_self_urls(app_state) if self_urls is None else _canonical_url_set(self_urls)
    return candidate in known


def _extract_host(url: Any) -> Optional[str]:
    if not url or not isinstance(url, str):
        return None
    try:
        canonical = normalize_remote_base_url(url)
    except ConnectionStoreError:
        return None
    host = (urlsplit(canonical).hostname or "").strip().lower().rstrip(".")
    return host or None


def _host_matches_domain(host: str, domain: str) -> bool:
    clean_domain = domain.strip().lower().strip(".")
    if not clean_domain:
        return False
    return host == clean_domain or host.endswith(f".{clean_domain}")


def _parse_tenant_list(raw: Any) -> Optional[tuple[str, ...]]:
    if raw is None:
        return None
    items: list[str] = []
    if isinstance(raw, str):
        if not raw.strip():
            return None
        items = [part.strip().lower() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(part).strip().lower() for part in raw if str(part).strip()]
    else:
        return ()
    return tuple(dict.fromkeys(items))


def resolve_host_tenant_policy(
    app_state: Any = None,
    *,
    root: Optional[Path] = None,
    config: Optional[Mapping[str, Any]] = None,
    tenant: Optional[str] = None,
    allowed_remote_tenants: Optional[Iterable[str]] = None,
    self_urls: Optional[Iterable[str]] = None,
) -> HostTenantPolicy:
    """Resolve :class:`HostTenantPolicy` from ``config.yaml`` or fail-closed ``*.inspire-robotics.com`` hostname inference."""
    cfg = _merged_host_config(root) if config is None else config
    raw_dashboard = cfg.get("dashboard")
    dashboard_cfg: Mapping[str, Any] = raw_dashboard if isinstance(raw_dashboard, Mapping) else {}
    raw_webapp = cfg.get("webapp")
    webapp_cfg: Mapping[str, Any] = raw_webapp if isinstance(raw_webapp, Mapping) else {}
    raw_gateway = cfg.get("gateway")
    gateway_cfg: Mapping[str, Any] = raw_gateway if isinstance(raw_gateway, Mapping) else {}

    raw_tenant = (
        str(tenant or "").strip()
        or str(dashboard_cfg.get("tenant") or "").strip()
        or str(gateway_cfg.get("tenant") or "").strip()
    ).lower()

    if not raw_tenant:
        known_urls = (
            set(own_self_urls(app_state, root=root))
            if self_urls is None
            else set(_canonical_url_set(self_urls))
        )
        for candidate_raw in (dashboard_cfg.get("public_url"), webapp_cfg.get("public_url")):
            key = url_key(candidate_raw)
            if key:
                known_urls.add(key)
        for own_url in known_urls:
            host = _extract_host(own_url)
            if host and _host_matches_domain(host, "inspire-robotics.com"):
                raw_tenant = "inspire-robotics"
                break

    if not raw_tenant:
        return HostTenantPolicy()

    if raw_tenant not in VALID_TENANTS:
        # Unknown non-empty tenant declaration fails closed across all fleet tenant domains.
        return HostTenantPolicy(
            tenant=raw_tenant,
            allowed_remote_domains=(),
            denied_remote_domains=ALL_FLEET_TENANT_DOMAINS,
            allowed_remote_tenants=(),
        )

    if raw_tenant == "inspire-robotics":
        # Asymmetric invariant: Inspire-Robotics hosts MUST NEVER allow private ptdev gateways.
        return HostTenantPolicy(
            tenant="inspire-robotics",
            allowed_remote_domains=TENANT_DOMAINS["inspire-robotics"],
            denied_remote_domains=TENANT_DOMAINS["ptdev"],
            allowed_remote_tenants=("inspire-robotics",),
        )

    # tenant == "ptdev"
    configured_allowed = _parse_tenant_list(allowed_remote_tenants)
    if configured_allowed is None:
        configured_allowed = _parse_tenant_list(dashboard_cfg.get("allowed_remote_tenants"))
    if configured_allowed is None:
        configured_allowed = _parse_tenant_list(gateway_cfg.get("allowed_remote_tenants"))

    if configured_allowed is None:
        allowed_tenants: tuple[str, ...] = ("ptdev",)
    else:
        if any(t not in VALID_TENANTS for t in configured_allowed):
            allowed_tenants = tuple(t for t in configured_allowed if t in VALID_TENANTS)
        else:
            allowed_tenants = configured_allowed

    allowed_domains = tuple(
        domain
        for tenant_name in allowed_tenants
        for domain in TENANT_DOMAINS.get(tenant_name, ())
    )
    denied_domains = tuple(
        domain
        for tenant_name in ("ptdev", "inspire-robotics")
        if tenant_name not in allowed_tenants
        for domain in TENANT_DOMAINS[tenant_name]
    )
    return HostTenantPolicy(
        tenant="ptdev",
        allowed_remote_domains=allowed_domains,
        denied_remote_domains=denied_domains,
        allowed_remote_tenants=allowed_tenants,
    )


def is_remote_url_allowed(
    url: Any,
    policy: Optional[HostTenantPolicy] = None,
    *,
    app_state: Any = None,
) -> bool:
    """True when *url* is permitted by *policy* (fail-closed on malformed URLs and denied tenant domains)."""
    host = _extract_host(url)
    if not host:
        return False
    active_policy = resolve_host_tenant_policy(app_state) if policy is None else policy
    if any(_host_matches_domain(host, domain) for domain in active_policy.denied_remote_domains):
        return False
    if any(_host_matches_domain(host, domain) for domain in ALL_FLEET_TENANT_DOMAINS):
        if active_policy.allowed_remote_domains:
            return any(_host_matches_domain(host, domain) for domain in active_policy.allowed_remote_domains)
    return True


def _quarantine_signature(reason: str, entry: Any) -> tuple[str, str, str]:
    if isinstance(entry, dict):
        return (
            reason,
            str(entry.get("id") or ""),
            str(url_key(entry.get("url")) or entry.get("url") or ""),
        )
    return (reason, "", repr(entry))


def heal_registry(
    registry: dict,
    *,
    self_urls: Optional[Iterable[str]] = None,
    tenant_policy: Optional[HostTenantPolicy] = None,
    app_state: Any = None,
    quarantine: bool = False,
) -> dict:
    """Strip self-relay and blocked cross-tenant rows from *registry*, demoting ``primary`` and ``lastUsed`` to ``"local"``."""
    resolved_self_urls = own_self_urls(app_state) if self_urls is None else _canonical_url_set(self_urls)
    resolved_policy = (
        resolve_host_tenant_policy(app_state, self_urls=resolved_self_urls)
        if tenant_policy is None
        else tenant_policy
    )
    if not resolved_self_urls and not resolved_policy.enforced:
        return registry

    connections = registry.get("connections")
    if not isinstance(connections, list):
        return registry

    kept: list[dict] = []
    removed: list[tuple[str, dict]] = []
    removed_ids: set[str] = set()

    for entry in connections:
        if not isinstance(entry, dict) or entry.get("kind") not in ("remote", "cloud"):
            kept.append(entry)
            continue
        raw_url = entry.get("url")
        if is_self_relay_url(raw_url, resolved_self_urls):
            removed.append((SELF_RELAY_QUARANTINE_REASON, entry))
            if isinstance(entry.get("id"), str):
                removed_ids.add(entry["id"])
            continue
        if resolved_policy.enforced and not is_remote_url_allowed(raw_url, resolved_policy):
            removed.append((CROSS_TENANT_QUARANTINE_REASON, entry))
            if isinstance(entry.get("id"), str):
                removed_ids.add(entry["id"])
            continue
        kept.append(entry)

    if not removed:
        return registry

    kept_ids = {c.get("id") for c in kept if isinstance(c, dict)}
    old_primary = registry.get("primary")
    old_last_used = registry.get("lastUsed")
    new_primary = (
        LOCAL_CONNECTION_ID
        if old_primary in removed_ids or old_primary not in kept_ids
        else old_primary
    )
    new_last_used = (
        LOCAL_CONNECTION_ID
        if old_last_used in removed_ids or old_last_used not in kept_ids
        else old_last_used
    )

    out = {
        **registry,
        "primary": new_primary,
        "lastUsed": new_last_used,
        "connections": kept,
    }
    if quarantine:
        existing_q = [q for q in (registry.get("quarantined") or []) if isinstance(q, dict)]
        seen = {
            _quarantine_signature(str(q.get("reason") or ""), q.get("entry"))
            for q in existing_q
        }
        next_q = list(existing_q)
        for reason, entry in removed:
            sig = _quarantine_signature(reason, entry)
            if sig not in seen and len(next_q) < REGISTRY_QUARANTINE_CAP:
                seen.add(sig)
                next_q.append({"reason": reason, "entry": entry})
        if next_q:
            out["quarantined"] = next_q
    return out
