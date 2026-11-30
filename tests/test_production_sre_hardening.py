"""Production SRE hardening tests: shared LLM pool, SHA-256 auth cache, Redis Lua RPM, /readyz, prompt versions."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app import main as main_mod
from app.agent import customer_agent as customer_agent_mod
from app.agent import merchant_agent as merchant_agent_mod
from app.agent.customer_prompts import CUSTOMER_PROMPT_VERSION
from app.agent.prompts import MERCHANT_PROMPT_VERSION
from app.api import routes
from app.clients.customer_backend_client import CustomerBackendClient
from app.clients.http_pool import (
    close_shared_llm_client,
    get_shared_llm_client,
    open_shared_llm_client,
)
from app.clients.sky_backend_client import SkyBackendClient
from app.observability.telemetry import record_chat_turn_telemetry
from app.security import auth as auth_mod
from app.security import customer_auth as customer_auth_mod
from app.security.identity_cache import IdentityCache
from app.security.rate_limit import ActorRateLimiter, RateLimitExceededError
from app.storage.redis_store import RedisStateStore
from tools.telemetry_report import summarize_telemetry


def run(coro):
    return asyncio.run(coro)


def test_shared_llm_http_pool_reused_across_agents_and_not_closed_on_session_dispose(monkeypatch):
    monkeypatch.setattr(
        merchant_agent_mod,
        'get_settings',
        lambda: SimpleNamespace(
            dashscope_api_key='synthetic-key',
            dashscope_base_url='https://model.invalid/v1',
            agent_model='test-model',
            agent_session_idle_seconds=1800,
            agent_session_max_entries=500,
            llm_http_timeout_seconds=45.0,
        ),
    )

    async def scenario():
        shared = open_shared_llm_client(timeout_seconds=45.0, max_connections=30, max_keepalive_connections=10)
        try:
            assert get_shared_llm_client() is shared
            svc = merchant_agent_mod.MerchantAgent()
            ag1 = svc._create_agent()
            ag2 = svc._create_agent()
            assert ag1._uses_shared_llm_http is True
            assert ag2._uses_shared_llm_http is True
            assert ag1.model.client._client is shared
            assert ag2.model.client._client is shared

            # Disposing one session must NOT close the process-wide shared LLM pool!
            await svc._dispose_agent(ag1)
            assert not shared.is_closed
        finally:
            await close_shared_llm_client()
        assert shared.is_closed
        assert get_shared_llm_client() is None

    run(scenario())


def test_identity_cache_hashes_tokens_expires_and_shields_java_auth(monkeypatch):
    now = [100.0]
    local_cache = IdentityCache(ttl_seconds=20.0, max_entries=10, clock=lambda: now[0])
    monkeypatch.setattr(auth_mod, 'identity_cache', local_cache)
    monkeypatch.setattr(customer_auth_mod, 'identity_cache', local_cache)

    admin_calls = 0
    customer_calls = 0

    async def fake_admin_get(self, path, params=None):
        nonlocal admin_calls
        admin_calls += 1
        if self.token == 'bad-token':
            httpx.Response(401, request=httpx.Request('GET', 'http://test' + path)).raise_for_status()
        return {'code': 1, 'data': {'operator_id': 7}}

    async def fake_customer_get(self, path, params=None):
        nonlocal customer_calls
        customer_calls += 1
        return {'code': 1, 'data': {'user_id': 12}}

    monkeypatch.setattr(SkyBackendClient, 'get', fake_admin_get)
    monkeypatch.setattr(CustomerBackendClient, 'get', fake_customer_get)

    async def scenario():
        # Plaintext token is NEVER stored as a key in the cache!
        id1 = await auth_mod.require_admin(authorization='Bearer secret-admin-jwt', token=None)
        id2 = await auth_mod.require_admin(authorization='Bearer secret-admin-jwt', token=None)
        assert id1.operator_id == 7 and id2.operator_id == 7
        assert admin_calls == 1
        assert all('secret-admin-jwt' not in k[1] for k in local_cache._entries)

        # Customer namespace is isolated even for identical token text
        c1 = await customer_auth_mod.require_customer(authorization='Bearer secret-admin-jwt', authentication=None)
        c2 = await customer_auth_mod.require_customer(authorization='Bearer secret-admin-jwt', authentication=None)
        assert c1.user_id == 12 and c2.user_id == 12
        assert customer_calls == 1

        # 401 failures are NEVER cached
        for _ in range(2):
            with pytest.raises(HTTPException) as err:
                await auth_mod.require_admin(authorization='Bearer bad-token', token=None)
            assert err.value.status_code == 401
        assert admin_calls == 3

        # After TTL expires (20s), admin lookup refreshes from Java backend
        now[0] = 121.0
        id3 = await auth_mod.require_admin(authorization='Bearer secret-admin-jwt', token=None)
        assert id3.operator_id == 7
        assert admin_calls == 4

    run(scenario())


def test_redis_lua_sliding_window_rpm_enforced_globally_across_two_pods():
    class FakeLuaRpmRedis:
        def __init__(self, *, fail: bool = False):
            self.fail = fail
            self.zsets: dict[str, list[tuple[int, str]]] = {}

        async def get(self, _key: str):
            if self.fail:
                raise OSError('redis down')
            return None

        async def eval(self, _script: str, numkeys: int, *args: str):
            if self.fail:
                raise OSError('redis down')
            assert numkeys == 1
            key, now_ms, window_ms, limit, member = args[0], int(args[1]), int(args[2]), int(args[3]), args[4]
            entries = [pair for pair in self.zsets.get(key, []) if pair[0] > now_ms - window_ms]
            if len(entries) >= limit:
                oldest_ms = min(p[0] for p in entries)
                retry_ms = max(1000, window_ms - (now_ms - oldest_ms))
                self.zsets[key] = entries
                return [0, retry_ms]
            entries.append((now_ms, member))
            self.zsets[key] = entries
            return [1, 0]

    shared_redis = FakeLuaRpmRedis()
    store = RedisStateStore(key_prefix='sre', client=shared_redis)
    pod_a = ActorRateLimiter(max_requests_per_minute=2, daily_token_budget=10000, state_store=store)
    pod_b = ActorRateLimiter(max_requests_per_minute=2, daily_token_budget=10000, state_store=store)

    async def scenario():
        # Pod A + Pod B share global quota of 2 RPM
        await pod_a.check_and_consume_request(role='merchant', operator_id=7)
        await pod_b.check_and_consume_request(role='merchant', operator_id=7)
        with pytest.raises(RateLimitExceededError) as exc:
            await pod_a.check_and_consume_request(role='merchant', operator_id=7)
        assert exc.value.reason == 'rpm'
        assert exc.value.retry_after >= 1

        # Graceful fallback when Redis fails
        broken = RedisStateStore(key_prefix='sre', client=FakeLuaRpmRedis(fail=True))
        fallback_limiter = ActorRateLimiter(max_requests_per_minute=1, daily_token_budget=10000, state_store=broken)
        await fallback_limiter.check_and_consume_request(role='merchant', operator_id=9)
        with pytest.raises(RateLimitExceededError):
            await fallback_limiter.check_and_consume_request(role='merchant', operator_id=9)

    run(scenario())


def test_healthz_and_readyz_probes_reflect_redis_and_draining_state(monkeypatch):
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main_mod.app), base_url='http://in-memory') as client:
            assert (await client.get('/healthz')).status_code == 200

            # Memory mode (no Redis) -> 200 ready
            monkeypatch.setattr(main_mod, '_draining', False)
            monkeypatch.setattr(routes.merchant_agent, 'state_store', None)
            r_mem = await client.get('/readyz')
            assert r_mem.status_code == 200
            assert r_mem.json() == {'status': 'ready', 'checks': {'draining': False, 'redis': 'not_configured'}}

            # Redis healthy -> 200 ready
            healthy_store = SimpleNamespace(ping=lambda: asyncio.sleep(0, result=True))
            monkeypatch.setattr(routes.merchant_agent, 'state_store', healthy_store)
            r_ok = await client.get('/readyz')
            assert r_ok.status_code == 200
            assert r_ok.json()['checks']['redis'] == 'ok'

            # Redis down -> 503 not_ready
            down_store = SimpleNamespace(ping=lambda: asyncio.sleep(0, result=False))
            monkeypatch.setattr(routes.merchant_agent, 'state_store', down_store)
            r_down = await client.get('/readyz')
            assert r_down.status_code == 503
            assert r_down.json()['status'] == 'not_ready'

            # Graceful shutdown draining -> 503 draining
            monkeypatch.setattr(main_mod, '_draining', True)
            r_drain = await client.get('/readyz')
            assert r_drain.status_code == 503
            assert r_drain.json()['status'] == 'draining'
            monkeypatch.setattr(main_mod, '_draining', False)

    run(scenario())


def test_prompt_versions_recorded_in_telemetry_and_summarized(tmp_path):
    assert merchant_agent_mod.MerchantAgent.prompt_version == MERCHANT_PROMPT_VERSION
    assert customer_agent_mod.CustomerAgent.prompt_version == CUSTOMER_PROMPT_VERSION

    t_file = tmp_path / 'telemetry.jsonl'
    record_chat_turn_telemetry(
        agent_role='merchant',
        operator_id=7,
        session_id='s1',
        stream=True,
        succeeded=True,
        ttft_ms=320.0,
        total_ms=1100.0,
        tool_calls=['get_today_sales'],
        prompt_version=MERCHANT_PROMPT_VERSION,
        trace_id='trc_prompt_ver_01',
        log_path=t_file,
    )
    record_chat_turn_telemetry(
        agent_role='customer',
        operator_id=12,
        session_id='c1',
        stream=False,
        succeeded=True,
        ttft_ms=500.0,
        total_ms=500.0,
        tool_calls=['get_customer_menu'],
        prompt_version=CUSTOMER_PROMPT_VERSION,
        trace_id='trc_prompt_ver_02',
        log_path=t_file,
    )
    rows = [json.loads(line) for line in t_file.read_text(encoding='utf-8').splitlines()]
    assert rows[0]['prompt_version'] == MERCHANT_PROMPT_VERSION
    assert rows[1]['prompt_version'] == CUSTOMER_PROMPT_VERSION

    summary = summarize_telemetry(t_file)
    assert summary['prompt_versions'] == {
        MERCHANT_PROMPT_VERSION: 1,
        CUSTOMER_PROMPT_VERSION: 1,
    }
