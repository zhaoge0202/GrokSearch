"""Comprehensive tests for Batch 2 & 3 features: hedged fetch, raw_path, native filters, new backends, HTTP auth, tool groups, deep research."""
import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastmcp import Client, FastMCP

from grok_search import deep_research, fetching, server, verify
from grok_search.providers import grok_cli
from grok_search.providers.external import extract_html_locally
from grok_search.providers.grok import GrokResponse, GrokSearchProvider
from grok_search.sources import SourcesCache
from grok_search.transport import build_http_app, validate_remote_security

REAL_CLIENT = httpx.AsyncClient
API = "https://api.example.test/v1"


# 1. Hedged fetch -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_hedged_fetch_skips_secondary_when_primary_fast_and_races_when_slow(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-hedge-1")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-hedge-1")
    monkeypatch.setenv("GROK_FETCH_PAGE_FIRST", "firecrawl")
    monkeypatch.setenv("GROK_FETCH_HEDGE_DELAY", "0.04")
    monkeypatch.setenv("GROK_FETCH_MIN_CHARS", "50")

    called: list[str] = []

    async def fast_fc(url, ctx=None, page=None):
        called.append("firecrawl")
        return "Fast live Firecrawl markdown " * 10

    async def never_tv(url):
        called.append("tavily")
        return "Tavily markdown " * 10

    monkeypatch.setattr(fetching, "_call_firecrawl_scrape", fast_fc)
    monkeypatch.setattr(fetching, "_call_tavily_extract", never_tv)
    out = await fetching.fetch_page("https://example.test/fast")
    assert out.startswith("[web_fetch] source=firecrawl")
    assert called == ["firecrawl"]

    # Now primary stalls beyond hedge delay -> secondary wins and cancels primary.
    called.clear()
    cancelled = False

    async def slow_fc(url, ctx=None, page=None):
        nonlocal cancelled
        called.append("firecrawl")
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            cancelled = True
            raise
        return "Late response " * 10

    async def quick_tv(url):
        called.append("tavily")
        return "Hedged fast Tavily response " * 10

    monkeypatch.setattr(fetching, "_call_firecrawl_scrape", slow_fc)
    monkeypatch.setattr(fetching, "_call_tavily_extract", quick_tv)
    out2 = await fetching.fetch_page("https://example.test/slow")
    assert out2.startswith("[web_fetch] source=tavily")
    assert "hedged:tavily" in out2.splitlines()[0]
    assert called == ["firecrawl", "tavily"]
    assert cancelled is True


# 2. raw_path + sha256 persistence & local HTML extraction ------------------------------

@pytest.mark.asyncio
async def test_web_fetch_save_raw_and_local_provider(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_FETCH_RAW_DIR", str(tmp_path / "raw"))
    monkeypatch.setenv("GROK_VERIFY_FAKE_IP", "allow")
    monkeypatch.setattr(verify, "resolve_host", AsyncMock(return_value=["93.184.216.34"]))

    html_doc = (
        "<html><head><title>Test Spec</title><script>evil()</script><style>body{}</style></head>"
        "<body><nav>Home | Docs</nav><main><h1>Overview</h1><p>Read <a href='/guide'>the guide</a>.</p>"
        "<ul><li>Fast item</li></ul></main></body></html>"
    )

    async def handler(request):
        resp = httpx.Response(200, text=html_doc, headers={"content-type": "text/html; charset=utf-8"})
        return resp

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    out = await fetching.fetch_page("https://example.test/spec", save_raw=True, provider="local")
    header, body = out.split("\n\n", 1)
    assert header.startswith("[web_fetch] source=local")
    assert "raw_path=" in header and "sha256=" in header
    assert "# Test Spec" in body and "[the guide](https://example.test/guide)" in body
    assert "evil()" not in body and "Home | Docs" not in body

    tokens = dict(part.split("=", 1) for part in header.split() if "=" in part)
    saved = Path(tokens["raw_path"]).read_text(encoding="utf-8")
    assert hashlib.sha256(saved.encode("utf-8")).hexdigest() == tokens["sha256"]
    assert saved == body

    # Rejects local/private addresses even with provider="local".
    blocked = await fetching.fetch_page("http://127.0.0.1/secret", provider="local")
    assert blocked.startswith("[web_fetch] error=invalid_url")


def test_extract_html_locally_handles_headings_and_code():
    md = extract_html_locally("<h1>Title</h1><pre>x = 1</pre><p>Hello <b>world</b>.</p>", "https://e.test/p")
    assert "# Title" in md and "```\nx = 1\n```" in md and "Hello world ." in md or "Hello world." in md


# 3. Exa, TinyFish, SearXNG & Local Grok CLI -------------------------------------------

@pytest.mark.asyncio
async def test_extra_sources_with_exa_tinyfish_and_searxng(monkeypatch):
    monkeypatch.setenv("GROK_API_URL", API)
    monkeypatch.setenv("GROK_API_KEY", "sk-test-main")
    monkeypatch.setenv("GROK_MODEL", "test-model")
    monkeypatch.setenv("EXA_API_KEY", "exa-key-111111")
    monkeypatch.setenv("TINYFISH_API_KEY", "tf-key-111111")
    monkeypatch.setenv("SEARXNG_BASE_URL", "https://searx.example.test")
    monkeypatch.setenv("GROK_SEARCH_SOURCE_PROVIDERS", "exa,tinyfish,searxng")
    monkeypatch.setattr(server, "_SOURCES_CACHE", SourcesCache())
    monkeypatch.setattr(GrokSearchProvider, "search_with_sources", AsyncMock(return_value=GrokResponse("Base answer.")))

    async def handler(request):
        host = request.url.host
        if host == "api.exa.ai":
            assert request.headers.get("x-api-key") == "exa-key-111111"
            return httpx.Response(200, json={"results": [{"url": "https://exa.example.test/1", "title": "Exa Hit", "text": "semantic"}]})
        if host == "api.tinyfish.ai":
            return httpx.Response(200, json={"results": [{"url": "https://tf.example.test/1", "title": "TinyFish Hit", "description": "live"}]})
        if host == "searx.example.test":
            return httpx.Response(200, json={"results": [{"url": "https://sx.example.test/1", "title": "SearXNG Hit", "content": "meta"}]})
        return httpx.Response(404)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    res = await server._execute_web_search("distributed kv", extra_sources=3, verify=False)
    assert res["extra_sources_count"] == 3
    assert "[exa]" in res["content"] and "[tinyfish]" in res["content"] and "[searxng]" in res["content"]
    assert set(res["extra_sources_report"]["engines"]) == {"exa", "tinyfish", "searxng"}


@pytest.mark.asyncio
async def test_searxng_backend_and_cli_backend_with_recursion_guard(monkeypatch):
    monkeypatch.setenv("GROK_BACKEND", "searxng")
    monkeypatch.setenv("SEARXNG_BASE_URL", "https://searx.example.test")
    monkeypatch.setenv("SEARXNG_SUMMARIZE", "false")
    monkeypatch.delenv("GROK_API_URL", raising=False)
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    monkeypatch.setattr(server, "_SOURCES_CACHE", SourcesCache())

    async def sx_handler(request):
        return httpx.Response(200, json={"results": [{"title": "Doc 1", "url": "https://docs.example.test/1", "content": "Details"}]})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(sx_handler), **kw))
    out = await server._execute_web_search("async python", verify=False)
    assert "Doc 1" in out["content"] and out["sources_count"] == 1

    # CLI NDJSON parsing + nested recursion block.
    parsed = grok_cli.parse_cli_ndjson([
        json.dumps({"delta": "Hello "}),
        json.dumps({"tool_call_update": {"rawOutput": {"sources": [{"url": "https://cli.example.test/a", "title": "CLI Src"}]}}}),
        json.dumps({"content": "World"}),
    ])
    assert parsed.content == "Hello World"
    assert parsed.annotations[0]["url"] == "https://cli.example.test/a"

    monkeypatch.setenv("GROK_SEARCH_NESTED", "1")
    assert grok_cli.is_cli_available() is False
    monkeypatch.setenv("GROK_BACKEND", "cli")
    nested = await server._execute_web_search("q", verify=False)
    assert nested["error_type"] == "config" and "recursive" in nested["error"]


# 4. Native X/Web Filters, x_search tool, batch query & get_sources pagination -----------

@pytest.mark.asyncio
async def test_native_x_and_domain_filters_and_x_search_and_pagination(monkeypatch):
    monkeypatch.setenv("GROK_API_URL", API)
    monkeypatch.setenv("GROK_API_KEY", "sk-test")
    monkeypatch.setenv("GROK_API_MODE", "responses")
    monkeypatch.setenv("GROK_MODEL", "grok-4")
    monkeypatch.setattr(server, "_SOURCES_CACHE", SourcesCache())

    payloads: list[dict] = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=(
                'event: response.completed\n'
                'data: {"type":"response.completed","response":{"id":"r1","status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"Posts found.","annotations":[]}]}]}}\n\n'
                'data: [DONE]\n\n'
            ),
        )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))

    # Passing x_handles disables general web_search tool so web hits do not pollute X results.
    async with Client(server.mcp) as client:
        res = json.loads((await client.call_tool("web_search", {
            "query": "updates",
            "x_handles": ["@elonmusk", "xai"],
            "from_date": "2026-01-01",
            "to_date": "2026-11-27",
            "verify": False,
        })).content[0].text)
        assert res["content"] == "Posts found."
        tools_sent = payloads[0]["tools"]
        assert tools_sent == [{
            "type": "x_search",
            "allowed_x_handles": ["elonmusk", "xai"],
            "from_date": "2026-01-01",
            "to_date": "2026-11-27",
        }]

        # Conflicting filters are refused locally.
        bad = json.loads((await client.call_tool("web_search", {
            "query": "x",
            "x_handles": ["a"],
            "exclude_x_handles": ["b"],
        })).content[0].text)
        assert bad["error_type"] == "bad_request"

        # Dedicated x_search tool.
        xr = json.loads((await client.call_tool("x_search", {"query": "launch", "verify": False})).content[0].text)
        assert xr["content"] == "Posts found."
        assert payloads[-1]["tools"] == [{"type": "x_search"}]

        # Batch query JSON array merges sub-queries.
        batch = json.loads((await client.call_tool("web_search", {
            "query": '["alpha query", "beta query"]',
            "verify": False,
        })).content[0].text)
        assert batch["batch_count"] == 2
        assert "### Query: alpha query" in batch["content"] and "### Query: beta query" in batch["content"]

        # get_sources pagination.
        await server._SOURCES_CACHE.set("pg-sess", [
            {"url": "https://e.test/1", "provider": "grok"},
            {"url": "https://e.test/2", "provider": "grok"},
            {"url": "https://e.test/3", "provider": "tavily"},
            {"url": "https://e.test/4", "provider": "firecrawl"},
        ])
        page1 = json.loads((await client.call_tool("get_sources", {"session_id": "pg-sess", "offset": 1, "limit": 2})).content[0].text)
        assert [s["url"] for s in page1["sources"]] == ["https://e.test/2", "https://e.test/3"]
        assert page1["sources_count"] == 4 and page1["returned_count"] == 2
        assert page1["has_more"] is True and page1["next_offset"] == 3


# 5. web_screenshot & Tool Group Disablement ---------------------------------------------

@pytest.mark.asyncio
async def test_web_screenshot_and_disabled_tool_groups(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEYS", "fc-bad-111111,fc-ok-222222")
    monkeypatch.setenv("FIRECRAWL_API_URL", "https://firecrawl.example.test/v2")
    auths: list[str] = []

    async def handler(request):
        auth = request.headers.get("authorization", "")
        auths.append(auth)
        if auth.endswith("fc-bad-111111"):
            return httpx.Response(402, json={"error": "quota exceeded"})
        return httpx.Response(200, json={
            "success": True,
            "data": {"screenshot": "https://cdn.firecrawl.dev/shot.png", "metadata": {"title": "Home", "url": "https://example.test/"}},
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    async with Client(server.mcp) as client:
        ok = json.loads((await client.call_tool("web_screenshot", {"url": "https://example.test", "full_page": True})).content[0].text)
        assert ok["screenshot"] == "https://cdn.firecrawl.dev/shot.png" and ok["full_page"] is True
        assert auths == ["Bearer fc-bad-111111", "Bearer fc-ok-222222"]

        local_blocked = json.loads((await client.call_tool("web_screenshot", {"url": "http://127.0.0.1:8080"})).content[0].text)
        assert local_blocked["error_type"] == "invalid_url"

    # Disabled groups & remote admin guard on a fresh FastMCP instance.
    app = FastMCP("groups-test")
    server.register_extended_tools(app, disabled_groups=frozenset({"screenshot"}))
    @app.tool(name="switch_model")
    async def _sm() -> str:
        return "ok"
    @app.tool(name="toggle_builtin_tools")
    async def _tb() -> str:
        return "ok"
    server.apply_tool_groups(app, disabled_groups=frozenset({"deep_research"}), enable_admin=False)
    async with Client(app) as client:
        names = {t.name for t in await client.list_tools()}
    assert "x_search" in names
    assert "web_screenshot" not in names
    assert "deep_research_start" not in names
    assert "switch_model" not in names and "toggle_builtin_tools" not in names


# 6. HTTP Transport Security & Bearer Auth Middleware ------------------------------------

def test_remote_security_and_bearer_auth_middleware():
    from starlette.testclient import TestClient

    with pytest.raises(ValueError, match="MCP_AUTH_TOKEN"):
        validate_remote_security("streamable-http", "0.0.0.0", "")
    # Loopback or explicit opt-out is permitted.
    validate_remote_security("streamable-http", "127.0.0.1", "")
    validate_remote_security("streamable-http", "0.0.0.0", "secret-token")

    app = build_http_app(server.mcp, "streamable-http", auth_token="secret-token")
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200 and health.json()["status"] == "ok"

        no_auth = client.post("/mcp", json={})
        assert no_auth.status_code == 401 and no_auth.headers.get("www-authenticate") == "Bearer"

        wrong = client.post("/mcp", headers={"Authorization": "Bearer wrong"}, json={})
        assert wrong.status_code == 401

        authed = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer secret-token",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert authed.status_code == 200


# 7. Deep Research SQLite Job Engine & MCP Tools -----------------------------------------

@pytest.mark.asyncio
async def test_deep_research_lifecycle_persistence_and_cancel(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_RESEARCH_DB", str(tmp_path / "research.db"))
    engine = deep_research.DeepResearchEngine()

    calls = 0

    async def fake_search(query: str, instructions: str = "", verify: bool = True) -> dict:
        nonlocal calls
        calls += 1
        return {
            "content": f"Findings round {calls} for {query}",
            "sources_list": [{"url": f"https://source{calls}.example.test/doc", "title": f"Src {calls}", "provider": "grok"}],
        }

    job = await engine.start_job("Transformer quantization", fake_search, max_rounds=2, budget_s=30.0, verify=False)
    task = engine._tasks[job["job_id"]]
    await task

    done = engine.get_status(job["job_id"])
    assert done["status"] == "completed" and done["rounds_completed"] == 2
    assert len(done["evidence"]) == 2
    assert "# Deep Research Report: Transformer quantization" in done["report"]

    # Persistence survives reopening a new store instance.
    reopened = deep_research.ResearchStore(tmp_path / "research.db")
    assert len(reopened.get_job(job["job_id"])["evidence"]) == 2

    # Cancellation works cleanly on an in-flight job.
    async def slow_search(query: str, instructions: str = "", verify: bool = True) -> dict:
        await asyncio.sleep(10.0)
        return {"content": "late", "sources_list": []}

    cancelled_job = await engine.start_job("Slow topic", slow_search, max_rounds=3)
    await asyncio.sleep(0.02)
    res_cancel = engine.cancel_job(cancelled_job["job_id"])
    assert res_cancel["status"] == "cancelled"
    engine.reset()
