"""Regression tests covering Batch 1 merged community and local optimizations."""
import json
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client
from tenacity import wait_none

from grok_search import server
from grok_search.config import Config
from grok_search.providers import grok
from grok_search.providers.grok import GrokSearchProvider, GrokUpstreamError
from grok_search.sources import (
    SourcesCache,
    _extract_sources_from_text,
    sanitize_answer_text,
    split_answer_and_sources,
)
from grok_search.utils import extract_unique_urls

API = "https://api.example.test/v1"
REAL_CLIENT = httpx.AsyncClient


def _mock_grok_client(monkeypatch, handler, seen_kwargs: list[dict] | None = None):
    def factory(**kwargs):
        if seen_kwargs is not None:
            seen_kwargs.append(kwargs)
        kwargs = {k: v for k, v in kwargs.items()}
        return REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(grok.httpx, "AsyncClient", factory)
    monkeypatch.setattr(grok, "_WaitWithRetryAfter", lambda *args: wait_none())


def test_extract_unique_urls_excludes_markdown_delimiters_and_keeps_balanced_parens():
    text = (
        "See [https://example.com/a](https://example.com/a), (https://example.com/b) "
        "and https://en.wikipedia.org/wiki/Python_(programming_language)."
    )
    assert extract_unique_urls(text) == [
        "https://example.com/a",
        "https://example.com/b",
        "https://en.wikipedia.org/wiki/Python_(programming_language)",
    ]


def test_extract_sources_masks_markdown_links_and_drops_url_titles():
    text = (
        "- [Example Docs](https://example.com/docs)\n"
        "- [https://example.com/bare](https://example.com/bare)\n"
        "- https://example.com/raw\n"
    )
    assert _extract_sources_from_text(text) == [
        {"title": "Example Docs", "url": "https://example.com/docs"},
        {"url": "https://example.com/bare"},
        {"url": "https://example.com/raw"},
    ]


def test_sanitize_answer_text_and_bold_sources_heading():
    raw = "<think>\ninternal reasoning\n</think>\n\n\nFinal answer.\n\n**Sources**:\n- [A](https://a.test/1)"
    cleaned = sanitize_answer_text(raw)
    assert cleaned == "Final answer.\n\n**Sources**:\n- [A](https://a.test/1)"
    answer, sources = split_answer_and_sources(cleaned)
    assert answer == "Final answer."
    assert sources == [{"url": "https://a.test/1", "title": "A"}]


@pytest.mark.asyncio
async def test_web_search_strips_think_block_before_relocating_native_citations(monkeypatch):
    monkeypatch.setenv("GROK_API_URL", API)
    monkeypatch.setenv("GROK_API_KEY", "test-key")
    monkeypatch.setenv("GROK_MODEL", "test-model")
    monkeypatch.setattr(server.config, "_cached_model", None)
    monkeypatch.setattr(server, "_SOURCES_CACHE", SourcesCache())

    url = "https://example.test/doc"
    marker = f"[[1]]({url})"
    raw_content = f"<think>hidden chain</think>\n\nFact verified{marker}"

    async def fake_search(*args, **kwargs):
        return grok.GrokResponse(
            content=raw_content,
            annotations=[{"type": "url_citation", "url": url, "title": "1", "start_index": 26, "end_index": 26 + len(marker)}],
        )

    monkeypatch.setattr(GrokSearchProvider, "search_with_sources", fake_search)
    async with Client(server.mcp) as client:
        res = await client.call_tool("web_search", {"query": "test", "verify": False})
    payload = json.loads(res.content[0].text)
    assert "<think>" not in payload["content"]
    assert payload["content"].startswith("Fact verified")
    assert payload["sources_count"] == 1


@pytest.mark.asyncio
async def test_responses_payload_includes_reasoning_effort_when_set(monkeypatch):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        body = (
            'event: response.completed\n'
            'data: {"type": "response.completed", "response": {"object": "response", "status": "completed", '
            '"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}}\n\n'
        )
        return httpx.Response(200, text=body)

    _mock_grok_client(monkeypatch, handler)
    provider = GrokSearchProvider(API, "test-key", "grok-4.7", api_mode="responses")

    monkeypatch.setenv("GROK_REASONING_EFFORT", " Low ")
    await provider.search_with_sources("q")
    assert bodies[-1]["reasoning"] == {"effort": "low"}

    monkeypatch.delenv("GROK_REASONING_EFFORT", raising=False)
    await provider.search_with_sources("q")
    assert "reasoning" not in bodies[-1]


@pytest.mark.asyncio
async def test_auto_mode_falls_back_to_chat_and_remembers_unsupported_gateway(monkeypatch):
    seen_paths = []

    def handler(request):
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/responses"):
            return httpx.Response(404, json={"error": {"message": "unknown path /responses"}})
        return httpx.Response(
            200,
            text='data: {"choices": [{"delta": {"content": "chat ok"}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n',
        )

    _mock_grok_client(monkeypatch, handler)
    monkeypatch.setenv("GROK_API_MODE", "auto")
    cfg = Config()
    assert cfg.api_mode == "auto"

    provider = GrokSearchProvider(API, "test-key", "grok-chat-fast")
    res1 = await provider.search_with_sources("q1")
    res2 = await provider.search_with_sources("q2")

    assert res1.content == "chat ok"
    assert res2.content == "chat ok"
    # First call probed /responses -> 404 -> fell back to /chat/completions; second call skipped /responses.
    assert seen_paths == ["/v1/responses", "/v1/chat/completions", "/v1/chat/completions"]


@pytest.mark.asyncio
async def test_auto_mode_does_not_fallback_on_auth_or_rate_limit(monkeypatch):
    seen_paths = []

    def handler(request):
        seen_paths.append(request.url.path)
        return httpx.Response(401, json={"error": {"message": "Invalid API key", "code": "authentication_error"}})

    _mock_grok_client(monkeypatch, handler)
    provider = GrokSearchProvider(API, "bad-key", "grok-4.3", api_mode="auto")

    with pytest.raises(GrokUpstreamError) as exc:
        await provider.search_with_sources("q")
    assert exc.value.status == 401
    assert seen_paths == ["/v1/responses"]


@pytest.mark.asyncio
async def test_ssl_verify_setting_and_null_content_delta(monkeypatch):
    seen_kwargs = []

    def handler(request):
        stream = (
            'data: {"choices": [{"delta": {"content": null}}]}\n\n'
            'data: {"choices": [{"delta": {"content": "safe ok"}, "finish_reason": "stop"}]}\n\n'
            'data: [DONE]\n\n'
        )
        return httpx.Response(200, text=stream)

    _mock_grok_client(monkeypatch, handler, seen_kwargs=seen_kwargs)
    monkeypatch.setenv("GROK_SSL_VERIFY", "false")
    cfg = Config()
    assert cfg.ssl_verify_enabled is False
    assert cfg.get_config_info()["GROK_SSL_VERIFY"] is False

    provider = GrokSearchProvider(API, "test-key", "grok-4.20", api_mode="chat")
    res = await provider.search_with_sources("q")
    assert res.content == "safe ok"
    assert seen_kwargs[0]["verify"] is False
