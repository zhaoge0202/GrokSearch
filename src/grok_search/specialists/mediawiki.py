import html as html_mod
import re
from urllib.parse import quote, unquote
import httpx
from . import BROWSER_UA, SourceExtractor, SourceType

_WIKI_PATH_PATTERN = re.compile(r"^(https?)://([^/]+)/(?:wiki|title)/(.+)$")
_INDEX_PHP_PATH_PATTERN = re.compile(r"^(https?)://([^/]+)/index\.php/(.+)$")
_INDEX_PHP_QUERY_PATTERN = re.compile(r"^(https?)://([^/]+)/index\.php\?title=(.+?)(?:&.*)?$")
WIKI_HOST_BLOCKLIST = re.compile(r"(^|\.)wikipedia\.org$|(^|\.)wikimedia\.org$")


def _is_wikipedia_family(host: str) -> bool:
    return bool(WIKI_HOST_BLOCKLIST.search(host) or host == "wikipedia.org")


def _extract_title(url: str) -> tuple[str, str] | None:
    """Return (origin, title)."""
    m = _WIKI_PATH_PATTERN.match(url)
    if m:
        scheme, host, title = m.groups()
        return f"{scheme}://{host}", title
    m = _INDEX_PHP_PATH_PATTERN.match(url)
    if m:
        scheme, host, title = m.groups()
        return f"{scheme}://{host}", title.replace("_", " ")
    m = _INDEX_PHP_QUERY_PATTERN.match(url)
    if m:
        scheme, host, title = m.groups()
        return f"{scheme}://{host}", unquote(title.replace("_", " "))
    return None


class MediaWikiExtractor(SourceExtractor):
    def match(self, url: str) -> bool:
        entry = _extract_title(url)
        if entry is None:
            return False
        host = entry[0].split("://", 1)[1]
        return not _is_wikipedia_family(host)

    def kind(self) -> SourceType:
        return SourceType.MEDIAWIKI

    async def fetch_render(self, client: httpx.AsyncClient, url: str) -> str | None:
        entry = _extract_title(url)
        if entry is None:
            return None
        origin, title = entry
        headers = {"User-Agent": BROWSER_UA}

        api_url = await _find_api_url(client, origin, headers)
        if api_url is None:
            return None

        params = {
            "action": "parse",
            "page": title,
            "prop": "text",
            "format": "json",
            "formatversion": "2",
            "redirects": "1",
        }
        try:
            resp = await client.get(api_url, params=params, headers=headers)
            if resp.status_code != 200:
                return None
            raw_html = resp.json().get("parse", {}).get("text", "")
        except Exception:
            return None
        if not raw_html:
            return None

        md = None
        try:
            from trafilatura import extract
            md = extract(raw_html, output_format="markdown", include_comments=False, fast=True)
        except Exception:
            md = None
        content = md.strip() if md and md.strip() else _strip_html(raw_html)
        if not content:
            return None

        page_title = title.replace("_", " ")
        lines = [
            f"# {page_title}",
            "",
            content[:8000],
            "",
            "---",
            f"*来源：[{origin.split('//')[-1]}]({origin}/wiki/{quote(title.replace(' ', '_'), safe='')})*",
        ]
        return "\n".join(lines)


async def _find_api_url(client: httpx.AsyncClient, origin: str, headers: dict) -> str | None:
    for api in (f"{origin}/api.php", f"{origin}/w/api.php"):
        try:
            r = await client.get(
                api,
                params={"action": "query", "meta": "siteinfo", "format": "json", "formatversion": "2"},
                headers=headers,
                timeout=6.0,
            )
            if r.status_code == 200:
                gen = r.json().get("query", {}).get("general", {}).get("generator", "").lower()
                if gen.startswith("mediawiki"):
                    return api
        except Exception:
            continue
    return None


def _strip_html(text: str) -> str:
    text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.DOTALL)
    text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", "", text)
    return html_mod.unescape(text).strip()
