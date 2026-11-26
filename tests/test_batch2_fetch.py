"""Tests for Batch 2 upgrades: TAVILY_API_KEYS rotation/failover and domain specialists."""
import json

import httpx
import pytest

from grok_search import fetching, server
from grok_search.config import Config
from grok_search.errors import redact
from grok_search.specialists import FALLBACK_SOURCE_TYPES, PRIORITY_SOURCE_TYPES, SourceRouter, SourceType

REAL_CLIENT = httpx.AsyncClient


def test_tavily_api_keys_rotation_masking_and_redaction(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setenv("TAVILY_API_KEYS", "tvly-key-one-aaaaaa, tvly-key-two-bbbbbb;\ntvly-key-three-cccccc")
    cfg = Config()
    assert len(cfg.tavily_api_keys) == 3
    assert cfg.tavily_api_key == "tvly-key-one-aaaaaa"

    sequence = [cfg.next_tavily_api_key() for _ in range(4)]
    assert sequence == [
        "tvly-key-one-aaaaaa",
        "tvly-key-two-bbbbbb",
        "tvly-key-three-cccccc",
        "tvly-key-one-aaaaaa",
    ]
    masked = cfg.get_config_info()["TAVILY_API_KEY"]
    assert "（共 3 个）" in masked
    assert "aaaaaa" not in masked and "bbbbbb" not in masked and "cccccc" not in masked

    monkeypatch.setenv("TAVILY_API_KEYS", "secret-token-alpha,secret-token-beta")
    redacted = redact("Failed with secret-token-alpha and secret-token-beta")
    assert "secret-token-alpha" not in redacted
    assert "secret-token-beta" not in redacted


@pytest.mark.asyncio
async def test_tavily_extract_rotates_and_fails_over_on_quota(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEYS", "tvly-first-111111,tvly-second-222222")
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_ENABLED", raising=False)
    monkeypatch.setattr(fetching.config, "_tavily_key_index", 0)
    used_auths = []

    async def handler(request):
        auth = request.headers.get("authorization", "")
        used_auths.append(auth)
        if auth.endswith("tvly-first-111111"):
            return httpx.Response(432, json={"detail": {"error": "quota exceeded"}})
        return httpx.Response(200, json={"results": [{"raw_content": "Recovered " * 300}]})

    monkeypatch.setattr(fetching.httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    out = await fetching.fetch_page("https://example.test/page")
    assert out.startswith("[web_fetch] source=tavily")
    assert used_auths == ["Bearer tvly-first-111111", "Bearer tvly-second-222222"]


@pytest.mark.asyncio
async def test_tavily_search_rotates_keys_across_calls(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEYS", "tvly-a-111111,tvly-b-222222")
    monkeypatch.delenv("TAVILY_ENABLED", raising=False)
    monkeypatch.setattr(server.config, "_tavily_key_index", 0)
    used_auths = []

    async def handler(request):
        used_auths.append(request.headers.get("authorization", ""))
        return httpx.Response(200, json={"results": [{"title": "Hit", "url": "https://example.test/1", "content": "ok"}]})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    await server._call_tavily_search("q1", 2)
    await server._call_tavily_search("q2", 2)
    assert used_auths == ["Bearer tvly-a-111111", "Bearer tvly-b-222222"]


@pytest.mark.asyncio
async def test_github_issue_and_pr_specialists_fix_3group_regex_and_render(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_API_KEYS", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_token_123456")

    async def handler(request):
        assert request.headers.get("authorization") == "Bearer ghp_secret_token_123456"
        if request.url.path == "/repos/org/repo/issues/42":
            return httpx.Response(200, json={
                "number": 42,
                "title": "Fix crash",
                "state": "open",
                "user": None,
                "created_at": "2026-10-01T00:00:00Z",
                "labels": [{"name": "bug"}],
                "body": "Issue details",
                "comments_url": "https://api.github.com/repos/org/repo/issues/42/comments",
            })
        if request.url.path == "/repos/org/repo/issues/42/comments":
            return httpx.Response(200, json=[
                {"user": {"login": "alice"}, "created_at": "2026-10-02T00:00:00Z", "body": "Confirmed"}
            ])
        if request.url.path == "/repos/org/repo/pulls/7":
            return httpx.Response(200, json={
                "number": 7,
                "title": "Add test",
                "state": "closed",
                "user": {"login": "bob"},
                "created_at": "2026-10-03T00:00:00Z",
                "labels": [],
                "body": "PR body",
                "comments_url": "",
            })
        return httpx.Response(404)

    monkeypatch.setattr(fetching.httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))

    issue_out = await fetching.fetch_page("https://github.com/org/repo/issues/42")
    assert issue_out.startswith("[web_fetch] source=specialist:github_issue")
    assert "# #42 Fix crash" in issue_out
    assert "@alice" in issue_out and "Confirmed" in issue_out

    pr_out = await fetching.fetch_page("https://github.com/org/repo/pull/7?w=1")
    assert pr_out.startswith("[web_fetch] source=specialist:github_pull")
    assert "# #7 Add test" in pr_out and "PR body" in pr_out


@pytest.mark.asyncio
async def test_github_repo_specialist_skips_reserved_paths_and_fetches_repo_readme(monkeypatch):
    router = SourceRouter()
    assert router.resolve("https://github.com/login?return_to=%2Fx") is None
    assert router.resolve("https://github.com/settings/profile") is None
    assert router.resolve("https://github.com/fastapi/fastapi") is not None

    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_API_KEYS", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)

    async def handler(request):
        if request.url.path == "/repos/fastapi/fastapi":
            return httpx.Response(200, json={
                "full_name": "fastapi/fastapi",
                "description": "FastAPI framework",
                "stargazers_count": 90000,
                "language": "Python",
                "license": {"spdx_id": "MIT"},
                "default_branch": "master",
            })
        if request.url.path == "/repos/fastapi/fastapi/readme":
            return httpx.Response(200, text="# FastAPI\n\nModern web framework.")
        return httpx.Response(404)

    monkeypatch.setattr(fetching.httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    out = await fetching.fetch_page("https://github.com/fastapi/fastapi")
    assert out.startswith("[web_fetch] source=specialist:github_readme")
    assert "Stars：** 90000" in out and "Modern web framework." in out


@pytest.mark.asyncio
async def test_fallback_specialist_rescues_pypi_when_no_paid_engines_configured(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_API_KEYS", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)

    async def handler(request):
        if request.url.host == "pypi.org" and request.url.path == "/pypi/httpx/json":
            return httpx.Response(200, json={
                "info": {
                    "name": "httpx",
                    "version": "0.28.1",
                    "summary": "A next generation HTTP client",
                    "license": "BSD-3-Clause",
                    "description": "Full README content",
                    "requires_dist": ["anyio", "certifi"],
                }
            })
        return httpx.Response(404)

    monkeypatch.setattr(fetching.httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    out = await fetching.fetch_page("https://pypi.org/project/httpx/")
    assert out.startswith("[web_fetch] source=specialist:pypi")
    assert "# httpx 0.28.1" in out and "Full README content" in out


@pytest.mark.asyncio
async def test_specialist_mode_toggle_and_scoped_npm_match(monkeypatch):
    monkeypatch.setenv("GROK_FETCH_SPECIALISTS", "off")
    assert Config().fetch_specialists_mode == "off"
    monkeypatch.setenv("GROK_FETCH_SPECIALISTS", "all")
    assert Config().fetch_specialists_mode == "all"
    monkeypatch.setenv("GROK_FETCH_SPECIALISTS", "invalid_val")
    assert Config().fetch_specialists_mode == "auto"

    router = SourceRouter()
    assert router.resolve("https://www.npmjs.com/package/@modelcontextprotocol/sdk", kinds=FALLBACK_SOURCE_TYPES).kind() == SourceType.NPM
    assert router.resolve("https://huggingface.co/meta-llama/Llama-3.1-8B", kinds=PRIORITY_SOURCE_TYPES).kind() == SourceType.HUGGINGFACE
