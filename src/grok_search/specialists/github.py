import re
import httpx
from . import SourceExtractor, SourceType

_ISSUE_PATTERN = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/issues/(\d+)(?:[/?#].*)?$")
_PR_PATTERN = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)(?:[/?#].*)?$")
_RAW_PATTERN = re.compile(r"^https?://raw\.githubusercontent\.com/")
_BLOB_PATTERN = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/blob/(.+)$")
_GIST_PATTERN = re.compile(r"^https?://gist\.github\.com/([^/]+)/([0-9a-fA-F]+)/?$")
_RELEASE_PATTERN = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/releases(?:/tag/([^/?#]+)|/latest)?/?$")
_README_PATTERN = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/?$")

_GITHUB_RESERVED_OWNERS = frozenset({
    "about", "collections", "contact", "customer-stories", "enterprise", "events",
    "explore", "features", "issues", "login", "logout", "marketplace", "new",
    "notifications", "orgs", "pricing", "pulls", "readme", "search", "security",
    "sessions", "settings", "signup", "site", "sponsors", "topics", "trending", "users",
})


class GithubIssueExtractor(SourceExtractor):
    def __init__(self, token: str | None = None):
        self._token = token

    def _headers(self) -> dict:
        h = {"Accept": "application/vnd.github.v3+json"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    def match(self, url: str) -> bool:
        return bool(_ISSUE_PATTERN.match(url))

    def kind(self) -> SourceType:
        return SourceType.GITHUB_ISSUE

    async def fetch_render(self, client: httpx.AsyncClient, url: str) -> str | None:
        m = _ISSUE_PATTERN.match(url)
        if not m:
            return None
        owner, repo, num = m.groups()
        api_url = f"https://api.github.com/repos/{owner}/{repo}/issues/{num}"
        try:
            resp = await client.get(api_url, headers=self._headers())
            if resp.status_code != 200:
                return None
            data = resp.json()
        except Exception:
            return None
        return await _render_github_item(data, client, self._headers())


class GithubPrExtractor(SourceExtractor):
    def __init__(self, token: str | None = None):
        self._token = token

    def _headers(self) -> dict:
        h = {"Accept": "application/vnd.github.v3+json"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    def match(self, url: str) -> bool:
        return bool(_PR_PATTERN.match(url))

    def kind(self) -> SourceType:
        return SourceType.GITHUB_PULL

    async def fetch_render(self, client: httpx.AsyncClient, url: str) -> str | None:
        m = _PR_PATTERN.match(url)
        if not m:
            return None
        owner, repo, num = m.groups()
        api_url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{num}"
        try:
            resp = await client.get(api_url, headers=self._headers())
            if resp.status_code != 200:
                return None
            data = resp.json()
        except Exception:
            return None
        return await _render_github_item(data, client, self._headers())


class GithubRawExtractor(SourceExtractor):
    def __init__(self, token: str | None = None):
        self._token = token

    def match(self, url: str) -> bool:
        return bool(_RAW_PATTERN.match(url))

    def kind(self) -> SourceType:
        return SourceType.GITHUB_RAW

    async def fetch_render(self, client: httpx.AsyncClient, url: str) -> str | None:
        try:
            headers = {}
            if self._token:
                headers["Authorization"] = f"Bearer {self._token}"
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                return None
            ct = resp.headers.get("content-type", "").lower()
            if ct.startswith("text/") or "json" in ct or "javascript" in ct:
                return resp.text
            return None
        except Exception:
            return None


class GithubBlobExtractor(SourceExtractor):
    def __init__(self, token: str | None = None):
        self._token = token

    def match(self, url: str) -> bool:
        return bool(_BLOB_PATTERN.match(url))

    def kind(self) -> SourceType:
        return SourceType.GITHUB_BLOB

    async def fetch_render(self, client: httpx.AsyncClient, url: str) -> str | None:
        m = _BLOB_PATTERN.match(url)
        if not m:
            return None
        owner, repo, ref_path = m.groups()
        raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref_path}"
        try:
            headers = {}
            if self._token:
                headers["Authorization"] = f"Bearer {self._token}"
            resp = await client.get(raw_url, headers=headers)
            if resp.status_code != 200:
                return None
            ct = resp.headers.get("content-type", "").lower()
            if ct.startswith("text/") or "json" in ct:
                return resp.text
            return None
        except Exception:
            return None


class GithubGistExtractor(SourceExtractor):
    def __init__(self, token: str | None = None):
        self._token = token

    def _headers(self) -> dict:
        h = {"Accept": "application/vnd.github.v3+json"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    def match(self, url: str) -> bool:
        return bool(_GIST_PATTERN.match(url))

    def kind(self) -> SourceType:
        return SourceType.GITHUB_GIST

    async def fetch_render(self, client: httpx.AsyncClient, url: str) -> str | None:
        m = _GIST_PATTERN.match(url)
        if not m:
            return None
        _, gist_id = m.groups()
        api_url = f"https://api.github.com/gists/{gist_id}"
        try:
            resp = await client.get(api_url, headers=self._headers())
            if resp.status_code != 200:
                return None
            data = resp.json()
        except Exception:
            return None

        desc = data.get("description", "") or ""
        files = data.get("files") or {}
        if not isinstance(files, dict) or not files:
            return None
        lines = [f"# Gist: {gist_id}"]
        if desc:
            lines.append(f"> {desc}")
        lines.append("")
        for fname, finfo in files.items():
            if not isinstance(finfo, dict):
                continue
            content = finfo.get("content", "")
            lang = finfo.get("language", "")
            lines.append(f"## `{fname}`" + (f" ({lang})" if lang else ""))
            lines.append("")
            if content:
                lines.append(content)
                lines.append("")
        return "\n".join(lines)


class GithubReleaseExtractor(SourceExtractor):
    def __init__(self, token: str | None = None):
        self._token = token

    def _headers(self) -> dict:
        h = {"Accept": "application/vnd.github.v3+json"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    def match(self, url: str) -> bool:
        return bool(_RELEASE_PATTERN.match(url))

    def kind(self) -> SourceType:
        return SourceType.GITHUB_RELEASE

    async def fetch_render(self, client: httpx.AsyncClient, url: str) -> str | None:
        m = _RELEASE_PATTERN.match(url)
        if not m:
            return None
        owner, repo, tag = m.groups()
        if tag:
            api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
        else:
            api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
        try:
            resp = await client.get(api_url, headers=self._headers())
            if resp.status_code != 200:
                return None
            data = resp.json()
        except Exception:
            return None

        tag_name = data.get("tag_name", "")
        name = data.get("name", "") or tag_name
        body = data.get("body", "") or ""
        author = (data.get("author") or {}).get("login", "unknown")
        published = (data.get("published_at") or "")[:10]
        prerelease = data.get("prerelease", False)

        lines = [f"# {name} ({tag_name})"]
        lines.append(f"> **作者：** {author} | **发布：** {published}" + (" ⚠️ **预发布**" if prerelease else ""))
        lines.append("")
        if body:
            lines.append(body)
            lines.append("")
        lines.append("---")
        lines.append(f"*来源：[GitHub Releases]({url})*")
        return "\n".join(lines)


class GithubReadmeExtractor(SourceExtractor):
    def __init__(self, token: str | None = None):
        self._token = token

    def _headers(self, raw: bool = False) -> dict:
        h = {"Accept": "application/vnd.github.v3.raw" if raw else "application/vnd.github.v3+json"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    def match(self, url: str) -> bool:
        m = _README_PATTERN.match(url)
        if not m:
            return False
        owner, _ = m.groups()
        return owner.lower() not in _GITHUB_RESERVED_OWNERS

    def kind(self) -> SourceType:
        return SourceType.GITHUB_README

    async def fetch_render(self, client: httpx.AsyncClient, url: str) -> str | None:
        m = _README_PATTERN.match(url)
        if not m:
            return None
        owner, repo = m.groups()
        if owner.lower() in _GITHUB_RESERVED_OWNERS:
            return None

        repo_meta: dict = {}
        try:
            r = await client.get(f"https://api.github.com/repos/{owner}/{repo}", headers=self._headers(raw=False))
            if r.status_code == 200:
                repo_meta = r.json()
            elif r.status_code == 404:
                return None
        except Exception:
            pass

        readme = ""
        try:
            resp = await client.get(f"https://api.github.com/repos/{owner}/{repo}/readme", headers=self._headers(raw=True))
            if resp.status_code == 200:
                readme = resp.text.strip()
        except Exception:
            pass

        if not readme and not repo_meta:
            return None

        if not repo_meta:
            return readme

        lines = [f"# {repo_meta.get('full_name') or f'{owner}/{repo}'}"]
        meta = []
        if repo_meta.get("description"):
            meta.append(f"**简介：** {repo_meta['description']}")
        if repo_meta.get("stargazers_count") is not None:
            meta.append(f"**Stars：** {repo_meta['stargazers_count']}")
        if repo_meta.get("language"):
            meta.append(f"**语言：** {repo_meta['language']}")
        lic = (repo_meta.get("license") or {}).get("spdx_id")
        if lic and lic != "NOASSERTION":
            meta.append(f"**许可：** {lic}")
        if repo_meta.get("default_branch"):
            meta.append(f"**默认分支：** {repo_meta['default_branch']}")
        if meta:
            lines.append("> " + " | ".join(meta))
        lines.append("")
        if readme:
            lines.append(readme)
        return "\n".join(lines)


async def _render_github_item(data: dict, client: httpx.AsyncClient, headers: dict) -> str | None:
    if not isinstance(data, dict) or "number" not in data:
        return None
    author = (data.get("user") or {}).get("login", "ghost")
    lines = [
        f"# #{data['number']} {data.get('title', '')}",
        f"> **状态：** {data.get('state', '')} | **作者：** {author} | **创建：** {(data.get('created_at') or '')[:10]}",
    ]
    labels = [l.get("name", "") for l in (data.get("labels") or []) if isinstance(l, dict) and l.get("name")]
    if labels:
        lines.append(f"> **标签：** {', '.join(labels)}")
    lines.append("")
    body = data.get("body") or ""
    if body:
        lines.append(body)
        lines.append("")

    comments_url = data.get("comments_url") or ""
    if comments_url:
        try:
            resp = await client.get(comments_url, headers=headers)
            if resp.status_code == 200:
                comments = resp.json()
                if isinstance(comments, list) and comments:
                    lines.append("---\n")
                    lines.append("**评论：**\n")
                    for c in comments[:8]:
                        if not isinstance(c, dict):
                            continue
                        c_author = (c.get("user") or {}).get("login", "ghost")
                        lines.append(f"> **@{c_author}** 于 {(c.get('created_at') or '')[:10]}：")
                        lines.append(f"> {c.get('body') or ''}")
                        lines.append("")
        except Exception:
            pass

    return "\n".join(lines)
