"""Shared httpx.AsyncClient connection pools for Sky Take-Out Java backend and LLM API calls.

Security invariant:
- Never attach default authentication headers (`token`, `authentication`, or API keys)
  to shared pools. Every request passes its own per-request headers so admin and
  customer credentials can never cross-contaminate over keep-alive connections.
"""
import asyncio
from dataclasses import dataclass

import httpx


@dataclass
class _PoolEntry:
    client: httpx.AsyncClient
    base_url: str
    loop: asyncio.AbstractEventLoop


_active_pool: _PoolEntry | None = None
_active_llm_pool: _PoolEntry | None = None


def open_shared_backend_client(
    *,
    base_url: str,
    timeout_seconds: float = 10.0,
    max_connections: int = 50,
    max_keepalive_connections: int = 20,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Open (or replace) the process-wide pooled httpx.AsyncClient for Java backend calls."""
    global _active_pool
    normalized = base_url.rstrip('/')
    loop = asyncio.get_running_loop()
    if (
        _active_pool is not None
        and not _active_pool.client.is_closed
        and _active_pool.base_url == normalized
        and _active_pool.loop is loop
        and transport is None
    ):
        return _active_pool.client

    limits = httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        keepalive_expiry=30.0,
    )
    timeout = httpx.Timeout(timeout_seconds, connect=min(3.0, timeout_seconds))
    client = httpx.AsyncClient(
        base_url=normalized,
        timeout=timeout,
        limits=limits,
        trust_env=False,
        transport=transport,
    )
    _active_pool = _PoolEntry(client=client, base_url=normalized, loop=loop)
    return client


def get_shared_backend_client(base_url: str) -> httpx.AsyncClient | None:
    """Return the active pooled backend client if open on the current loop and matching base_url."""
    if _active_pool is None or _active_pool.client.is_closed:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if _active_pool.loop is not loop:
        return None
    if _active_pool.base_url != base_url.rstrip('/'):
        return None
    return _active_pool.client


async def close_shared_backend_client() -> None:
    """Close and clear the shared backend httpx.AsyncClient pool on lifespan shutdown."""
    global _active_pool
    entry = _active_pool
    _active_pool = None
    if entry is not None and not entry.client.is_closed:
        try:
            await entry.client.aclose()
        except Exception:
            pass


def open_shared_llm_client(
    *,
    timeout_seconds: float = 60.0,
    max_connections: int = 50,
    max_keepalive_connections: int = 20,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Open a process-wide pooled httpx.AsyncClient shared across all OpenAIChatModel sessions."""
    global _active_llm_pool
    loop = asyncio.get_running_loop()
    if (
        _active_llm_pool is not None
        and not _active_llm_pool.client.is_closed
        and _active_llm_pool.loop is loop
        and transport is None
    ):
        return _active_llm_pool.client

    limits = httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        keepalive_expiry=60.0,
    )
    timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
    client = httpx.AsyncClient(
        timeout=timeout,
        limits=limits,
        trust_env=False,
        transport=transport,
    )
    _active_llm_pool = _PoolEntry(client=client, base_url='llm', loop=loop)
    return client


def get_shared_llm_client() -> httpx.AsyncClient | None:
    """Return the active shared LLM httpx.AsyncClient if open on the current loop."""
    if _active_llm_pool is None or _active_llm_pool.client.is_closed:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if _active_llm_pool.loop is not loop:
        return None
    return _active_llm_pool.client


async def close_shared_llm_client() -> None:
    """Close and clear the shared LLM httpx.AsyncClient pool on lifespan shutdown."""
    global _active_llm_pool
    entry = _active_llm_pool
    _active_llm_pool = None
    if entry is not None and not entry.client.is_closed:
        try:
            await entry.client.aclose()
        except Exception:
            pass
