"""Optional external search, scraping, screenshot, and local HTML extraction backends."""
from __future__ import annotations

from html.parser import HTMLParser
import re
from urllib.parse import urljoin

import httpx

from ..config import config
from ..errors import ProviderError, classify_exception, retry_provider_keys
from ..http_pool import acquire_client
from .. import verify as _verify

_LOCAL_MAX_HTML_BYTES = 2 * 1024 * 1024
_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "footer", "template"})


class _SimpleHtmlToMarkdown(HTMLParser):
    """Lightweight dependency-free HTML-to-Markdown converter used when trafilatura is absent."""

    def __init__(self, base_url: str = ""):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._skip_depth = 0
        self._chunks: list[str] = []
        self._link_href: str | None = None
        self._link_text: list[str] = []
        self.title = ""
        self._in_title = False
        self._in_pre = False

    def handle_starttag(self, tag: str, attrs):
        tag = tag.lower()
        attr = dict(attrs)
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._in_title = True
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(tag[1])
            self._chunks.append(f"\n\n{'#' * level} ")
        elif tag == "p":
            self._chunks.append("\n\n")
        elif tag == "br":
            self._chunks.append("\n")
        elif tag == "li":
            self._chunks.append("\n- ")
        elif tag == "pre":
            self._in_pre = True
            self._chunks.append("\n\n```\n")
        elif tag == "a" and self._link_href is None:
            href = (attr.get("href") or "").strip()
            if href and not href.startswith(("javascript:", "#")):
                self._link_href = urljoin(self.base_url, href) if self.base_url else href
                self._link_text = []

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._in_title = False
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6", "p"):
            self._chunks.append("\n\n")
        elif tag == "pre" and self._in_pre:
            self._in_pre = False
            self._chunks.append("\n```\n\n")
        elif tag == "a" and self._link_href is not None:
            label = " ".join("".join(self._link_text).split())
            if label:
                self._chunks.append(f"[{label}]({self._link_href})")
            self._link_href = None
            self._link_text = []

    def handle_data(self, data: str):
        if self._skip_depth:
            return
        if self._in_title:
            self.title += data
            return
        if self._link_href is not None:
            self._link_text.append(data)
            return
        text = data if self._in_pre else re.sub(r"[ \t\r\n]+", " ", data)
        if text:
            self._chunks.append(text)

    def markdown(self) -> str:
        raw = "".join(self._chunks)
        lines = [line.rstrip() for line in raw.splitlines()]
        collapsed = "\n".join(lines)
        return re.sub(r"\n{3,}", "\n\n", collapsed).strip()


def extract_html_locally(html_text: str, url: str = "") -> str:
    """Extract readable Markdown from HTML using trafilatura when installed, else stdlib HTMLParser."""
    if not (html_text or "").strip():
        return ""
    try:
        from trafilatura import extract as trafilatura_extract  # type: ignore

        extracted = trafilatura_extract(
            html_text,
            url=url or None,
            output_format="markdown",
            include_links=True,
            include_tables=True,
        )
        if isinstance(extracted, str) and extracted.strip():
            return extracted.strip()
    except ImportError:
        pass
    except Exception:
        pass

    parser = _SimpleHtmlToMarkdown(base_url=url)
    parser.feed(html_text)
    parser.close()
    md = parser.markdown()
    title = " ".join(parser.title.split())
    if title and not md.startswith(f"# {title}"):
        md = f"# {title}\n\n{md}" if md else f"# {title}"
    return md.strip()


async def fetch_local_html_page(url: str) -> tuple[str, dict]:
    """Download an HTML/text page safely through destination guard and extract Markdown locally."""
    doh_url = config.verify_doh_url
    fake_ip = config.verify_fake_ip
    timeout = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)
    headers = {
        "User-Agent": "grok-search-fetch/1.13",
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
    }
    try:
        async with acquire_client(
            httpx.AsyncClient, timeout=httpx.Timeout(_verify.DOH_TIMEOUT_S), verify=config.ssl_verify_enabled,
        ) as doh_client:
            doh = _verify.DohResolver(doh_url, doh_client) if fake_ip == "doh" else None
            async with acquire_client(
                httpx.AsyncClient,
                timeout=timeout,
                verify=config.ssl_verify_enabled,
                follow_redirects=False,
                headers=headers,
                isolate=True,
            ) as client:
                guard = _verify._destination_guard(fake_ip, doh)
                client.event_hooks = {"request": [guard]}
                current = url
                response = None
                for _ in range(5):
                    response = await client.get(current)
                    if 300 <= response.status_code < 400 and response.headers.get("location"):
                        current = urljoin(str(response.url), response.headers["location"])
                        continue
                    break
                assert response is not None
                if response.status_code >= 400:
                    raise httpx.HTTPStatusError(
                        f"HTTP {response.status_code}", request=response.request, response=response,
                    )
                raw_bytes = response.content[:_LOCAL_MAX_HTML_BYTES]
                text = raw_bytes.decode(response.encoding or "utf-8", errors="replace")
                final_url = str(response.url)
                ctype = (response.headers.get("content-type") or "").split(";", 1)[0].strip()
    except ProviderError:
        raise
    except _verify.BlockedAddress as e:
        raise ProviderError("local", "blocked", str(e)) from e
    except _verify.ResolveFailed as e:
        raise ProviderError("local", "network", f"dns lookup failed: {e}") from e
    except Exception as e:
        raise classify_exception("local", e) from e

    if "html" in ctype.lower() or "<html" in text[:1000].lower() or "<body" in text[:1500].lower():
        extracted = extract_html_locally(text, final_url)
    else:
        extracted = text.strip()
    if not extracted:
        raise ProviderError("local", "empty_content", "local extractor returned empty content")
    info: dict = {}
    if ctype:
        info["content_type"] = ctype[:80]
    if final_url and final_url != url:
        info["final_url"] = final_url
    return extracted, info


async def exa_search(query: str, max_results: int = 6, include_domains: list[str] | None = None) -> list[dict]:
    """Search via Exa neural/keyword API (`POST /search`)."""
    if not config.exa_enabled:
        raise ProviderError("exa", "disabled", "EXA_ENABLED=false")
    keys = config.exa_api_keys
    if not keys:
        raise ProviderError("exa", "not_configured", "EXA_API_KEY is not set")
    endpoint = f"{config.exa_api_url.rstrip('/')}/search"
    body: dict = {
        "query": query,
        "numResults": max(1, min(int(max_results), 20)),
        "contents": {"text": {"maxCharacters": 1000}},
    }
    if include_domains:
        body["includeDomains"] = list(include_domains)

    async def _send(api_key: str):
        headers = {"x-api-key": api_key, "Content-Type": "application/json"}
        async with acquire_client(httpx.AsyncClient, timeout=45.0, verify=config.ssl_verify_enabled) as client:
            resp = await client.post(endpoint, headers=headers, json=body)
            resp.raise_for_status()
            return resp.json()

    try:
        data = await retry_provider_keys(
            "exa", keys, config.next_exa_api_key, _send,
            pool=config.key_pool("exa"), cooldown_s=config.key_cooldown_s,
        )
    except Exception as e:
        raise classify_exception("exa", e) from e
    results = data.get("results") if isinstance(data, dict) else None
    out: list[dict] = []
    for item in results or []:
        if not isinstance(item, dict):
            continue
        desc = item.get("text") or " ".join(item.get("highlights") or [])
        out.append({
            "title": item.get("title") or "",
            "url": item.get("url") or "",
            "description": desc,
        })
    return out


async def exa_extract(url: str) -> str:
    """Fetch page contents via Exa `/contents`."""
    if not config.exa_enabled:
        raise ProviderError("exa", "disabled", "EXA_ENABLED=false")
    keys = config.exa_api_keys
    if not keys:
        raise ProviderError("exa", "not_configured", "EXA_API_KEY is not set")
    endpoint = f"{config.exa_api_url.rstrip('/')}/contents"
    body = {"urls": [url], "text": True}

    async def _send(api_key: str):
        headers = {"x-api-key": api_key, "Content-Type": "application/json"}
        async with acquire_client(httpx.AsyncClient, timeout=45.0, verify=config.ssl_verify_enabled) as client:
            resp = await client.post(endpoint, headers=headers, json=body)
            resp.raise_for_status()
            return resp.json()

    try:
        data = await retry_provider_keys(
            "exa", keys, config.next_exa_api_key, _send,
            pool=config.key_pool("exa"), cooldown_s=config.key_cooldown_s,
        )
    except Exception as e:
        raise classify_exception("exa", e) from e
    results = data.get("results") if isinstance(data, dict) else None
    if results and isinstance(results[0], dict):
        text = (results[0].get("text") or "").strip()
        if text:
            return text
    raise ProviderError("exa", "empty_content", "Exa /contents returned empty text")


async def tinyfish_search(query: str, max_results: int = 6, include_domains: list[str] | None = None) -> list[dict]:
    """Search via TinyFish web search API (`POST /v1/search`)."""
    if not config.tinyfish_enabled:
        raise ProviderError("tinyfish", "disabled", "TINYFISH_ENABLED=false")
    keys = config.tinyfish_api_keys
    if not keys:
        raise ProviderError("tinyfish", "not_configured", "TINYFISH_API_KEY is not set")
    endpoint = f"{config.tinyfish_api_url.rstrip('/')}/v1/search"
    q = f"{query} " + " OR ".join(f"site:{d}" for d in include_domains) if include_domains else query
    body = {"query": q, "limit": max(1, min(int(max_results), 20))}

    async def _send(api_key: str):
        headers = {"Authorization": f"Bearer {api_key}", "X-API-Key": api_key, "Content-Type": "application/json"}
        async with acquire_client(httpx.AsyncClient, timeout=45.0, verify=config.ssl_verify_enabled) as client:
            resp = await client.post(endpoint, headers=headers, json=body)
            resp.raise_for_status()
            return resp.json()

    try:
        data = await retry_provider_keys(
            "tinyfish", keys, config.next_tinyfish_api_key, _send,
            pool=config.key_pool("tinyfish"), cooldown_s=config.key_cooldown_s,
        )
    except Exception as e:
        raise classify_exception("tinyfish", e) from e
    items = data.get("results") or data.get("data") if isinstance(data, dict) else None
    return [
        {
            "title": item.get("title") or "",
            "url": item.get("url") or "",
            "description": item.get("description") or item.get("snippet") or item.get("content") or "",
        }
        for item in items or [] if isinstance(item, dict)
    ]


async def tinyfish_extract(url: str) -> str:
    """Fetch page contents via TinyFish scrape API (`POST /v1/scrape`)."""
    if not config.tinyfish_enabled:
        raise ProviderError("tinyfish", "disabled", "TINYFISH_ENABLED=false")
    keys = config.tinyfish_api_keys
    if not keys:
        raise ProviderError("tinyfish", "not_configured", "TINYFISH_API_KEY is not set")
    endpoint = f"{config.tinyfish_api_url.rstrip('/')}/v1/scrape"
    body = {"url": url, "format": "markdown"}

    async def _send(api_key: str):
        headers = {"Authorization": f"Bearer {api_key}", "X-API-Key": api_key, "Content-Type": "application/json"}
        async with acquire_client(httpx.AsyncClient, timeout=60.0, verify=config.ssl_verify_enabled) as client:
            resp = await client.post(endpoint, headers=headers, json=body)
            resp.raise_for_status()
            return resp.json()

    try:
        data = await retry_provider_keys(
            "tinyfish", keys, config.next_tinyfish_api_key, _send,
            pool=config.key_pool("tinyfish"), cooldown_s=config.key_cooldown_s,
        )
    except Exception as e:
        raise classify_exception("tinyfish", e) from e
    if isinstance(data, dict):
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        content = payload.get("markdown") or payload.get("content") or payload.get("text") or ""
        if isinstance(content, str) and content.strip():
            return content.strip()
    raise ProviderError("tinyfish", "empty_content", "TinyFish returned empty content")


async def searxng_search(query: str, max_results: int = 8, include_domains: list[str] | None = None) -> list[dict]:
    """Query a self-hosted SearXNG JSON endpoint (`GET /search?format=json`)."""
    base_url = config.searxng_base_url
    if not base_url:
        raise ProviderError("searxng", "not_configured", "SEARXNG_BASE_URL is not set")
    q = query.strip()
    if include_domains:
        q = f"{q} (" + " OR ".join(f"site:{d}" for d in include_domains) + ")"
    params: dict = {"q": q, "format": "json"}
    if config.searxng_engines:
        params["engines"] = config.searxng_engines
    try:
        async with acquire_client(httpx.AsyncClient, timeout=30.0, verify=config.ssl_verify_enabled) as client:
            resp = await client.get(f"{base_url}/search", params=params, headers={"Accept": "application/json"})
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:
        raise classify_exception("searxng", e) from e
    results = data.get("results") if isinstance(data, dict) else None
    out: list[dict] = []
    for item in (results or [])[: max(1, int(max_results))]:
        if not isinstance(item, dict):
            continue
        url = (item.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        out.append({
            "title": item.get("title") or "",
            "url": url,
            "description": item.get("content") or item.get("snippet") or "",
        })
    return out


def format_searxng_markdown(query: str, results: list[dict]) -> str:
    """Format raw SearXNG hits as clean cited Markdown when Grok summarization is skipped."""
    if not results:
        return f"No SearXNG results found for: {query}"
    lines = [f"Search results from SearXNG for **{query}**:\n"]
    for idx, item in enumerate(results, 1):
        title = " ".join((item.get("title") or item["url"]).split())
        url = item["url"]
        desc = " ".join((item.get("description") or "").split())
        lines.append(f"{idx}. [{title}]({url}) [[{idx}]]({url})")
        if desc:
            lines.append(f"   {desc}")
    return "\n".join(lines)


async def firecrawl_screenshot(url: str, *, full_page: bool = False, wait_for_ms: int = 1500) -> dict:
    """Capture a webpage screenshot via Firecrawl `/scrape` reusing the FIRECRAWL_API_KEYS pool."""
    keys = config.firecrawl_api_keys
    if not keys:
        raise ProviderError("firecrawl", "not_configured", "FIRECRAWL_API_KEY is not set")
    endpoint = f"{config.firecrawl_api_url.rstrip('/')}/scrape"
    fmt = "screenshot@fullPage" if full_page else "screenshot"
    body = {"url": url, "formats": [fmt], "waitFor": max(0, int(wait_for_ms)), "timeout": 60000}

    async def _send(api_key: str):
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        async with acquire_client(httpx.AsyncClient, timeout=90.0, verify=config.ssl_verify_enabled) as client:
            resp = await client.post(endpoint, headers=headers, json=body)
            resp.raise_for_status()
            return resp.json()

    try:
        data = await retry_provider_keys(
            "firecrawl", keys, config.next_firecrawl_api_key, _send,
            pool=config.key_pool("firecrawl"), cooldown_s=config.key_cooldown_s,
        )
    except Exception as e:
        raise classify_exception("firecrawl", e) from e

    payload = data.get("data") if isinstance(data, dict) else None
    if isinstance(data, dict) and data.get("success") is False:
        raise ProviderError("firecrawl", "extract_failed", str(data.get("error") or "success=false"))
    screenshot = (payload or {}).get("screenshot") if isinstance(payload, dict) else None
    if not screenshot and isinstance(payload, dict):
        actions = payload.get("actions") or {}
        shots = actions.get("screenshots") if isinstance(actions, dict) else None
        if isinstance(shots, list) and shots:
            screenshot = shots[0]
    if not screenshot:
        raise ProviderError("firecrawl", "empty_content", "Firecrawl returned no screenshot")
    metadata = payload.get("metadata") if isinstance(payload, dict) and isinstance(payload.get("metadata"), dict) else {}
    return {
        "provider": "firecrawl",
        "url": url,
        "final_url": metadata.get("url") or url,
        "title": metadata.get("title") or "",
        "full_page": bool(full_page),
        "screenshot": screenshot,
    }
