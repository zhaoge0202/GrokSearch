"""Tests for Batch 3 hardening optimizations: pooling, cooldown keys, gateway compat, cleanup, footnotes, planning."""
import asyncio
import json

import httpx
import pytest
from fastmcp import Client, FastMCP
from tenacity import wait_none

from grok_search import fetching, server
from grok_search.config import Config
from grok_search.errors import redact
from grok_search.http_pool import acquire_client, aclose_loop_clients, pool_size
from grok_search.key_pool import KeyPool
from grok_search.planning import PlanningEngine
from grok_search.providers import grok
from grok_search.providers.grok import GrokSearchProvider, GrokUpstreamError
from grok_search.sources import SourcesCache, sanitize_answer_text, split_answer_and_sources

REAL_CLIENT = httpx.AsyncClient
API = "https://api.example.test/v1"


def _mock_grok(monkeypatch, handler):
    monkeypatch.setattr(grok.httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(grok, "_WaitWithRetryAfter", lambda *args: wait_none())


# 1. Tavily /search 400-char query clamp -------------------------------------------------

@pytest.mark.asyncio
async def test_tavily_search_clamps_query_to_400_chars(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-clamp-111111")
    monkeypatch.delenv("TAVILY_API_KEYS", raising=False)
    monkeypatch.delenv("TAVILY_ENABLED", raising=False)
    sent_bodies: list[dict] = []

    async def handler(request):
        sent_bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"results": [{"title": "Hit", "url": "https://example.test/1", "content": "ok"}]})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    long_query = ("python async http client connection pooling best practices " * 12).strip()
    assert len(long_query) > 400
    await server._call_tavily_search(long_query, 3)
    assert len(sent_bodies) == 1
    sent_q = sent_bodies[0]["query"]
    assert len(sent_q) <= 400
    assert sent_q.endswith("pooling") or len(sent_q) <= 400
    assert not sent_q.endswith(" ")

    # Short queries remain byte-identical.
    await server._call_tavily_search("short exact   query", 2)
    assert sent_bodies[1]["query"] == "short exact   query"


# 2. HTTP connection pool + bypass on mock + lifespan cleanup ----------------------------

@pytest.mark.asyncio
async def test_http_pool_reuses_clients_and_respects_env_and_lifespan(monkeypatch):
    await aclose_loop_clients()
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)

    async with acquire_client(httpx.AsyncClient, timeout=30.0, verify=True) as c1:
        async with acquire_client(httpx.AsyncClient, timeout=30.0, verify=True) as c2:
            assert c1 is c2
    assert pool_size(asyncio.get_running_loop()) == 1

    # Distinct verify / proxy settings use separate pool entries.
    async with acquire_client(httpx.AsyncClient, timeout=30.0, verify=False) as c3:
        assert c3 is not c1
    assert pool_size(asyncio.get_running_loop()) == 2

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    async with acquire_client(httpx.AsyncClient, timeout=30.0, verify=True) as c4:
        assert c4 is not c1
    assert pool_size(asyncio.get_running_loop()) == 3

    closed = await aclose_loop_clients()
    assert closed == 3
    assert pool_size(asyncio.get_running_loop()) == 0
    assert c1.is_closed and c3.is_closed and c4.is_closed


@pytest.mark.asyncio
async def test_http_pool_bypasses_when_client_class_monkeypatched(monkeypatch):
    seen_clients: list[httpx.AsyncClient] = []

    def fake_factory(**kw):
        c = REAL_CLIENT(transport=httpx.MockTransport(lambda req: httpx.Response(200)), **kw)
        seen_clients.append(c)
        return c

    monkeypatch.setattr(httpx, "AsyncClient", fake_factory)
    async with acquire_client(httpx.AsyncClient, timeout=12.0, verify=True) as c1:
        assert not c1.is_closed
    assert c1.is_closed
    assert len(seen_clients) == 1


@pytest.mark.asyncio
async def test_fastmcp_lifespan_closes_pooled_clients():
    async with Client(server.mcp):
        async with acquire_client(httpx.AsyncClient, timeout=15.0, verify=True) as c:
            assert not c.is_closed
            assert pool_size(asyncio.get_running_loop()) >= 1
    assert c.is_closed
    assert pool_size(asyncio.get_running_loop()) == 0


# 3. DecodingError retry with Accept-Encoding: identity ----------------------------------

@pytest.mark.asyncio
async def test_decoding_error_retries_with_identity_encoding(monkeypatch):
    monkeypatch.setenv("GROK_RETRY_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("GROK_RETRY_BUDGET_S", "0")
    seen_accept_encodings: list[str | None] = []
    attempt = 0

    def handler(request):
        nonlocal attempt
        attempt += 1
        seen_accept_encodings.append(request.headers.get("accept-encoding"))
        if attempt == 1:
            raise httpx.DecodingError("corrupted gzip frame", request=request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text='data: {"choices":[{"delta":{"content":"decoded ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        )

    _mock_grok(monkeypatch, handler)
    provider = GrokSearchProvider(API, "k", "m", api_mode="chat")
    result = await provider.search_with_sources("q")
    assert result.content == "decoded ok"
    assert attempt == 2
    assert seen_accept_encodings[1] == "identity"


@pytest.mark.asyncio
async def test_decoding_error_does_not_loop_if_identity_also_fails(monkeypatch):
    monkeypatch.setenv("GROK_RETRY_MAX_ATTEMPTS", "5")
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        raise httpx.DecodingError("bad stream", request=request)

    _mock_grok(monkeypatch, handler)
    provider = GrokSearchProvider(API, "k", "m", api_mode="chat")
    with pytest.raises(GrokUpstreamError) as info:
        await provider.search_with_sources("q")
    assert info.value.error_type == "network"
    assert calls == 2  # at most 1 decoding retry


# 4. Multi-key cooldown pool across providers --------------------------------------------

def test_key_pool_cooldown_skips_and_recovers():
    now = 100.0
    pool = KeyPool("test", clock=lambda: now)
    keys = ["k1", "k2", "k3"]
    assert pool.next_key(keys, cooldown_s=1800) == "k1"
    pool.mark_failure("k1", cooldown_s=1800, reason="HTTP 429")
    assert pool.next_key(keys, cooldown_s=1800) == "k2"
    assert pool.next_key(keys, cooldown_s=1800) == "k3"
    assert pool.next_key(keys, cooldown_s=1800) == "k2"
    status = pool.status(keys, lambda k: k)
    assert status == {
        "total": 3,
        "active": 2,
        "cooling_down": 1,
        "cooled_keys": [{"key": "k1", "retry_after_s": 1800.0, "reason": "HTTP 429"}],
    }
    now += 1801.0
    assert pool.next_key(keys, cooldown_s=1800) == "k3"  # cursor wraps cleanly to k1 next
    assert pool.next_key(keys, cooldown_s=1800) == "k1"


@pytest.mark.asyncio
async def test_grok_and_firecrawl_multi_key_failover_and_cooldown(monkeypatch):
    monkeypatch.setenv("GROK_API_URL", API)
    monkeypatch.setenv("GROK_API_KEYS", "sk-grok-first-111111,sk-grok-second-222222")
    monkeypatch.setenv("GROK_MODEL", "test-model")
    monkeypatch.setenv("GROK_API_MODE", "chat")
    monkeypatch.setenv("FIRECRAWL_API_KEYS", "fc-first-111111,fc-second-222222")
    monkeypatch.setenv("FIRECRAWL_API_URL", "https://firecrawl.example.test/v2")
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_API_KEYS", raising=False)
    monkeypatch.setattr(server, "_SOURCES_CACHE", SourcesCache())

    # Redaction checks multi-key envs too.
    scrubbed = redact("err sk-grok-second-222222 and fc-second-222222")
    assert "sk-grok-second-222222" not in scrubbed and "fc-second-222222" not in scrubbed

    grok_auths: list[str] = []
    fc_auths: list[str] = []

    async def handler(request):
        auth = request.headers.get("authorization", "")
        if request.url.host == "api.example.test":
            grok_auths.append(auth)
            if auth.endswith("sk-grok-first-111111"):
                return httpx.Response(401, json={"error": {"message": "invalid key"}})
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text='data: {"choices":[{"delta":{"content":"Grok multi-key ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
            )
        if request.url.host == "firecrawl.example.test":
            fc_auths.append(auth)
            if auth.endswith("fc-first-111111"):
                return httpx.Response(402, json={"error": "payment required"})
            return httpx.Response(200, json={"success": True, "data": {"markdown": "Page content " * 40}})
        return httpx.Response(404)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    async with Client(server.mcp) as client:
        res = await client.call_tool("web_search", {"query": "hello", "verify": False})
    data = json.loads(res.content[0].text)
    assert data["content"] == "Grok multi-key ok"
    assert grok_auths == ["Bearer sk-grok-first-111111", "Bearer sk-grok-second-222222"]
    assert server.config.key_pool_status()["grok"]["cooling_down"] == 1

    # Second search skips cooled first key directly.
    async with Client(server.mcp) as client:
        res2 = await client.call_tool("web_search", {"query": "hello again", "verify": False})
    assert json.loads(res2.content[0].text)["content"] == "Grok multi-key ok"
    assert grok_auths[-1] == "Bearer sk-grok-second-222222"

    # Firecrawl multi-key scrape failover.
    fetched = await fetching.fetch_page("https://example.test/article")
    assert fetched.startswith("[web_fetch] source=firecrawl")
    assert fc_auths == ["Bearer fc-first-111111", "Bearer fc-second-222222"]


# 5. Gateway compatibility flags ---------------------------------------------------------

@pytest.mark.asyncio
async def test_web_search_tool_toggle_and_extra_headers_and_extra_retry_codes(monkeypatch):
    monkeypatch.setenv("GROK_WEB_SEARCH_TOOL", "false")
    monkeypatch.setenv("GROK_EXTRA_HEADERS", '{"HTTP-Referer":"https://app.example","X-Gateway-Secret":"topsecret999"}')
    monkeypatch.setenv("GROK_RETRY_EXTRA_STATUS_CODES", "418")
    monkeypatch.setenv("GROK_RETRY_MAX_ATTEMPTS", "2")

    captured_headers: list[dict] = []
    captured_bodies: list[dict] = []
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        captured_headers.append(dict(request.headers))
        captured_bodies.append(json.loads(request.content))
        if calls == 1:
            return httpx.Response(418, text="teapot hiccup")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        )

    _mock_grok(monkeypatch, handler)
    provider = GrokSearchProvider(API, "my-key", "m", api_mode="chat")
    res = await provider.search_with_sources("q")
    assert res.content == "ok"
    assert calls == 2
    assert "tools" not in captured_bodies[0]
    assert captured_headers[0]["http-referer"] == "https://app.example"
    assert captured_headers[0]["x-gateway-secret"] == "topsecret999"
    assert "topsecret999" not in redact("leaked topsecret999")
    info = Config().get_config_info()
    assert info["GROK_EXTRA_HEADERS"]["X-Gateway-Secret"] == "***"
    assert info["GROK_WEB_SEARCH_TOOL"] is False
    assert info["GROK_RETRY_EXTRA_STATUS_CODES"] == [418]


def test_invalid_extra_headers_and_retry_codes_record_warnings(monkeypatch):
    monkeypatch.setenv("GROK_EXTRA_HEADERS", "{not json")
    monkeypatch.setenv("GROK_RETRY_EXTRA_STATUS_CODES", "999,abc")
    cfg = Config()
    assert cfg.extra_headers == {}
    assert cfg.retry_extra_status_codes == frozenset()
    warnings = cfg.config_warnings()
    assert any("GROK_EXTRA_HEADERS" in w for w in warnings)
    assert any("GROK_RETRY_EXTRA_STATUS_CODES" in w for w in warnings)


# 6. Output cleanup, reasoning_content fallback, footnotes, and planning -----------------

@pytest.mark.asyncio
async def test_reasoning_content_fallback_when_content_empty():
    provider = GrokSearchProvider(API, "k", "m", api_mode="chat")
    sse = (
        'data: {"choices":[{"delta":{"content":null,"reasoning_content":"Step 1. "},"finish_reason":null}]}\n\n'
        'data: {"choices":[{"delta":{"reasoning_content":"Final answer."},"finish_reason":"stop"}]}\n\n'
        "data: [DONE]\n\n"
    )
    result = await provider._parse_streaming_result(httpx.Response(200, text=sse), api_mode="chat")
    assert result.content == "Step 1. Final answer."


def test_sanitize_answer_text_strips_refusal_prefix_and_preserves_bare_text():
    raw = "I'm sorry, I cannot verify private internal claims directly.\n\nHere is the public release history for Python 3.13."
    assert sanitize_answer_text(raw) == "Here is the public release history for Python 3.13."

    zh = "抱歉，我无法访问内部未公开系统。\n\n以下是公开版本说明与发布记录。"
    assert sanitize_answer_text(zh) == "以下是公开版本说明与发布记录。"

    # A standalone refusal with no substantive continuation is kept intact.
    refusal_only = "I'm sorry, I cannot fulfill that request."
    assert sanitize_answer_text(refusal_only) == refusal_only

    # Text without <think> or refusal prefix stays verbatim (preserving offsets).
    untouched = "  padded answer  \n"
    assert sanitize_answer_text(untouched) == untouched


def test_footnote_sources_are_parsed_cleanly():
    doc = (
        "Python 3.13 added experimental free-threading[^1] and JIT support[^jit].\n\n"
        "[^1]: https://docs.python.org/3.13/\n"
        "[^jit]: [PEP 744](https://peps.python.org/pep-0744/)"
    )
    answer, sources = split_answer_and_sources(doc)
    assert answer == "Python 3.13 added experimental free-threading[^1] and JIT support[^jit]."
    assert [s["url"] for s in sources] == [
        "https://docs.python.org/3.13/",
        "https://peps.python.org/pep-0744/",
    ]
    assert sources[1]["title"] == "PEP 744"


@pytest.mark.asyncio
async def test_planning_order_reset_and_premise_valid_schema(monkeypatch):
    eng = PlanningEngine()
    monkeypatch.setattr(server, "planning_engine", eng)
    app = FastMCP("plan-hardening")
    server.register_planning_tools(app)

    async with Client(app) as client:
        tools = {t.name: t for t in await client.list_tools()}
        prop = tools["plan_intent"].input_schema["properties"]["premise_valid"]
        assert prop.get("type") == "boolean"
        assert prop.get("default") is True

        # Out-of-order phase before intent_analysis is rejected.
        skip_res = json.loads((await client.call_tool("plan_intent", {
            "thought": "t",
            "core_question": "Why did tests fail?",
            "query_type": "analytical",
            "time_sensitivity": "recent",
        })).content[0].text)
        sid = skip_res["session_id"]

        bad_order = json.loads((await client.call_tool("plan_sub_query", {
            "session_id": sid,
            "thought": "t",
            "id": "sq1",
            "goal": "g",
            "expected_output": "e",
            "boundary": "b",
        })).content[0].text)
        assert "error" in bad_order
        assert bad_order["missing_phases"] == ["complexity_assessment"]

    eng.reset()
    assert eng.get_session(sid) is None
