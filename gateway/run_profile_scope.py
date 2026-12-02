"""Worker half of ``gateway.run._async_profile_runtime_scope``.

Entering a routed profile's scope reads its ``.env`` (secrets) and ``config.yaml`` + ``.env``
(terminal policy). On the gateway loop a stalled read starves every other task until the liveness
watchdog exits the process with 75 (#144883), so the async seam builds both here, in a worker
thread, and the loop binds the prepared values without reading either file.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from terminal_backends.terminal_scope import get_terminal_scope

DEFAULT_SCOPE_ATTR = "_is_default_profile_scope"


def is_default_profile_scope(fn: object) -> bool:
    target = getattr(fn, "__func__", fn)
    return getattr(target, DEFAULT_SCOPE_ATTR, False) is True


def prepare_profile_runtime_scope(profile_home: Path, load_secrets: Callable, enter_scope: Callable) -> tuple:
    """Hydrate and load *profile_home*'s secrets (``load_secrets``), then build its terminal policy by
    entering the real synchronous scope with them (``enter_scope``), so the policy is built under the
    target's home and secrets exactly as ``bind_state`` builds it inline (a managed ``${VAR}`` in
    ``terminal:`` resolves against this profile, never the caller's). The facade passes both, so
    this module never imports it. Returns ``(secrets, terminal policy)``; an unreadable policy
    comes back as the refusal scope, never an exception."""
    secrets = load_secrets(profile_home)
    with enter_scope(profile_home, secrets):
        return secrets, get_terminal_scope()


@asynccontextmanager
async def enter_async_profile_runtime_scope(
    profile_home: Path,
    load_secrets: Callable,
    enter_scope: Callable,
):
    """Prepare secrets and terminal policy off-loop, falling back to 1-arg ``enter_scope`` when
    a unit test monkeypatched ``gateway.run._profile_runtime_scope``."""
    target = Path(profile_home)
    if not is_default_profile_scope(enter_scope):
        with enter_scope(target) as value:
            yield value
        return
    secrets, terminal = await asyncio.to_thread(
        prepare_profile_runtime_scope, target, load_secrets, enter_scope,
    )
    with enter_scope(target, secrets, prepared_terminal_scope=terminal) as value:
        yield value


@asynccontextmanager
async def enter_async_adapter_profile_scope(
    current_scope_fn: Callable,
    profile: str | None,
    build_async_scope: Callable,
):
    """Enter an adapter's off-loop profile scope, honoring sync ``_profile_scope`` monkeypatches."""
    if not is_default_profile_scope(current_scope_fn):
        with current_scope_fn(profile) as value:
            yield value
        return
    async with build_async_scope(profile) as value:
        yield value
