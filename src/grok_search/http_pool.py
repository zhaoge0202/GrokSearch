"""Process-wide shared httpx.AsyncClient connection pool.

Maintains one keep-alive client per (event_loop, verify, follow_redirects, trust_env, timeout, proxy_env)
tuple so sequential requests reuse TCP/TLS connections. When tests monkeypatch httpx.AsyncClient
(or a caller requests isolation / pre-bound headers), pooling is bypassed transparently.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
import threading
from typing import Any
import weakref

import httpx

_REAL_ASYNC_CLIENT = httpx.AsyncClient
_POOL_LIMITS = httpx.Limits(max_connections=64, max_keepalive_connections=20, keepalive_expiry=30.0)
_PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

_POOL_LOCK = threading.Lock()
_POOLS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, httpx.AsyncClient]] = weakref.WeakKeyDictionary()


def _proxy_env_snapshot() -> tuple[tuple[str, str], ...]:
    return tuple((name, os.environ.get(name, "")) for name in _PROXY_ENV_VARS)


def _hashable_verify(verify: Any) -> Any:
    if isinstance(verify, (bool, str, bytes, type(None))):
        return verify
    return ("obj", id(verify))


def _timeout_key(timeout: Any) -> tuple | None:
    if timeout is None:
        return None
    if isinstance(timeout, httpx.Timeout):
        return (timeout.connect, timeout.read, timeout.write, timeout.pool)
    if isinstance(timeout, (int, float)):
        return (float(timeout),)
    return ("obj", id(timeout))


def _get_or_create_client(
    loop: asyncio.AbstractEventLoop,
    *,
    timeout: Any,
    verify: Any,
    follow_redirects: bool,
    trust_env: bool,
) -> httpx.AsyncClient:
    key = (
        _hashable_verify(verify),
        bool(follow_redirects),
        bool(trust_env),
        _timeout_key(timeout),
        _proxy_env_snapshot(),
    )
    with _POOL_LOCK:
        loop_pools = _POOLS.get(loop)
        if loop_pools is None:
            loop_pools = {}
            _POOLS[loop] = loop_pools
        client = loop_pools.get(key)
        if client is not None and not client.is_closed:
            return client
        kwargs: dict[str, Any] = {
            "verify": verify,
            "follow_redirects": follow_redirects,
            "limits": _POOL_LIMITS,
        }
        if timeout is not None:
            kwargs["timeout"] = timeout
        if not trust_env:
            kwargs["trust_env"] = trust_env
        client = _REAL_ASYNC_CLIENT(**kwargs)
        loop_pools[key] = client
        return client


@asynccontextmanager
async def acquire_client(
    client_cls: Any = None,
    *,
    timeout: Any = None,
    verify: Any = True,
    follow_redirects: bool = False,
    headers: dict[str, str] | None = None,
    trust_env: bool = True,
    isolate: bool = False,
):
    """Yield either a shared keep-alive AsyncClient or an isolated per-call instance.

    If `client_cls` is not the genuine `httpx.AsyncClient` (e.g. monkeypatched in tests),
    or if `isolate=True` / static default `headers` are passed, an unpooled client is created
    and closed on context exit with the exact caller keyword arguments preserved.
    """
    cls = _REAL_ASYNC_CLIENT if client_cls is None else client_cls
    if isolate or cls is not _REAL_ASYNC_CLIENT or headers is not None:
        kwargs: dict[str, Any] = {"verify": verify}
        if timeout is not None:
            kwargs["timeout"] = timeout
        if follow_redirects:
            kwargs["follow_redirects"] = follow_redirects
        if headers is not None:
            kwargs["headers"] = headers
        if not trust_env:
            kwargs["trust_env"] = trust_env
        async with cls(**kwargs) as client:
            yield client
        return

    loop = asyncio.get_running_loop()
    client = _get_or_create_client(
        loop,
        timeout=timeout,
        verify=verify,
        follow_redirects=follow_redirects,
        trust_env=trust_env,
    )
    yield client


def pool_size(loop: asyncio.AbstractEventLoop | None = None) -> int:
    """Count open pooled clients (for the given loop, or across all live loops)."""
    with _POOL_LOCK:
        if loop is not None:
            entries = _POOLS.get(loop) or {}
            return sum(1 for c in entries.values() if not c.is_closed)
        return sum(1 for entries in _POOLS.values() for c in entries.values() if not c.is_closed)


async def aclose_loop_clients(loop: asyncio.AbstractEventLoop | None = None) -> int:
    """Close and drop all pooled clients bound to the running (or given) event loop."""
    target_loop = loop or asyncio.get_running_loop()
    with _POOL_LOCK:
        entries = _POOLS.pop(target_loop, None)
        clients = [c for c in entries.values() if not c.is_closed] if entries else []
    closed = 0
    for client in clients:
        try:
            await client.aclose()
            closed += 1
        except Exception:
            pass
    return closed


async def aclose_all_clients() -> int:
    """Close pooled clients for the current loop and prune dead loops."""
    current = asyncio.get_running_loop()
    to_close: list[httpx.AsyncClient] = []
    with _POOL_LOCK:
        dead_loops = [lp for lp in list(_POOLS.keys()) if lp is current or lp.is_closed()]
        for lp in dead_loops:
            entries = _POOLS.pop(lp, None)
            if lp is current and entries:
                to_close.extend(c for c in entries.values() if not c.is_closed)
    closed = 0
    for client in to_close:
        try:
            await client.aclose()
            closed += 1
        except Exception:
            pass
    return closed
