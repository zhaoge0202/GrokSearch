"""Domain-specific URL extractors ported and hardened from CironaSIe/GrokSearch."""

from abc import ABC, abstractmethod
from enum import StrEnum
from urllib.parse import urlparse

import httpx

from ..http_pool import acquire_client


class SourceType(StrEnum):
    GITHUB_ISSUE = "github_issue"
    GITHUB_PULL = "github_pull"
    GITHUB_RAW = "github_raw"
    GITHUB_BLOB = "github_blob"
    GITHUB_GIST = "github_gist"
    GITHUB_RELEASE = "github_release"
    GITHUB_README = "github_readme"
    HUGGINGFACE = "huggingface"
    PYPI = "pypi"
    NPM = "npm"
    STACK_OVERFLOW = "stack_overflow"
    CRATES = "crates"
    NUGET = "nuget"
    ARXIV = "arxiv"
    WIKIPEDIA = "wikipedia"
    HACKER_NEWS = "hacker_news"
    MEDIAWIKI = "mediawiki"


# API extractors that consistently provide richer/cleaner output than generic HTML scrapers
# and avoid JS/cookie/bot walls.
PRIORITY_SOURCE_TYPES: frozenset[SourceType] = frozenset({
    SourceType.GITHUB_ISSUE,
    SourceType.GITHUB_PULL,
    SourceType.GITHUB_GIST,
    SourceType.GITHUB_RELEASE,
    SourceType.GITHUB_README,
    SourceType.HUGGINGFACE,
    SourceType.HACKER_NEWS,
    SourceType.STACK_OVERFLOW,
})

# Package registries and encyclopedias: full pages often work well via Firecrawl/Tavily,
# so in "auto" mode these act as zero-cost fallbacks (or primary in "all" mode).
FALLBACK_SOURCE_TYPES: frozenset[SourceType] = frozenset({
    SourceType.PYPI,
    SourceType.NPM,
    SourceType.CRATES,
    SourceType.NUGET,
    SourceType.WIKIPEDIA,
    SourceType.MEDIAWIKI,
})

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


class SourceExtractor(ABC):
    @abstractmethod
    def match(self, url: str) -> bool:
        ...

    @abstractmethod
    def kind(self) -> SourceType:
        ...

    @abstractmethod
    async def fetch_render(self, client: httpx.AsyncClient, url: str) -> str | None:
        ...


class SourceRouter:
    """Routes matched URLs to structured API extractors before/after generic web scrapers."""

    def __init__(
        self,
        github_token: str | None = None,
        hf_token: str | None = None,
        verify_tls: bool = True,
        include_raw_github: bool = False,
        include_arxiv: bool = False,
    ):
        from .arxiv import ArxivExtractor
        from .crates import CratesExtractor
        from .github import (
            GithubBlobExtractor,
            GithubGistExtractor,
            GithubIssueExtractor,
            GithubPrExtractor,
            GithubRawExtractor,
            GithubReadmeExtractor,
            GithubReleaseExtractor,
        )
        from .hackernews import HackerNewsExtractor
        from .huggingface import HuggingFaceExtractor
        from .mediawiki import MediaWikiExtractor
        from .npm import NpmExtractor
        from .nuget import NugetExtractor
        from .pypi import PypiExtractor
        from .stack_overflow import StackOverflowExtractor
        from .wikipedia import WikipediaExtractor

        extractors: list[SourceExtractor] = [
            GithubIssueExtractor(github_token),
            GithubPrExtractor(github_token),
            GithubGistExtractor(github_token),
            GithubReleaseExtractor(github_token),
            GithubReadmeExtractor(github_token),
            HuggingFaceExtractor(hf_token),
            PypiExtractor(),
            NpmExtractor(),
            StackOverflowExtractor(),
            CratesExtractor(),
            NugetExtractor(),
            WikipediaExtractor(),
            MediaWikiExtractor(),
            HackerNewsExtractor(),
        ]
        if include_raw_github:
            extractors.insert(2, GithubBlobExtractor(github_token))
            extractors.insert(2, GithubRawExtractor(github_token))
        if include_arxiv:
            extractors.append(ArxivExtractor())

        self._extractors = extractors
        self._verify_tls = verify_tls

    def _clean_url(self, url: str) -> str | None:
        try:
            parsed = urlparse((url or "").strip())
        except ValueError:
            return None
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return None
        cleaned = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if parsed.query:
            cleaned += f"?{parsed.query}"
        return cleaned

    def resolve(
        self,
        url: str,
        *,
        kinds: frozenset[SourceType] | None = None,
    ) -> SourceExtractor | None:
        cleaned = self._clean_url(url)
        if cleaned is None:
            return None
        for ex in self._extractors:
            if kinds is not None and ex.kind() not in kinds:
                continue
            if ex.match(cleaned):
                return ex
        return None

    async def fetch(
        self,
        url: str,
        timeout: int | float = 15.0,
        *,
        kinds: frozenset[SourceType] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[SourceType, str] | None:
        cleaned = self._clean_url(url)
        if cleaned is None:
            return None
        extractor = self.resolve(cleaned, kinds=kinds)
        if extractor is None:
            return None
        try:
            if client is not None:
                content = await extractor.fetch_render(client, cleaned)
            else:
                async with acquire_client(
                    httpx.AsyncClient,
                    timeout=timeout,
                    verify=self._verify_tls,
                    follow_redirects=True,
                ) as own_client:
                    content = await extractor.fetch_render(own_client, cleaned)
            if content and content.strip():
                return extractor.kind(), content
        except Exception:
            return None
        return None
