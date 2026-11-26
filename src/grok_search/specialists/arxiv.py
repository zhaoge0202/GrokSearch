import re
import httpx
from . import BROWSER_UA, SourceExtractor, SourceType

_PATTERN = re.compile(r"^https?://arxiv\.org/(?:abs|pdf)/(\d+\.\d+)(?:v\d+)?/?$")


class ArxivExtractor(SourceExtractor):
    def match(self, url: str) -> bool:
        return bool(_PATTERN.match(url))

    def kind(self) -> SourceType:
        return SourceType.ARXIV

    async def fetch_render(self, client: httpx.AsyncClient, url: str) -> str | None:
        m = _PATTERN.match(url)
        if not m:
            return None
        paper_id = m.group(1)
        api_url = f"https://export.arxiv.org/api/query?id_list={paper_id}"
        try:
            resp = await client.get(api_url, headers={"User-Agent": BROWSER_UA})
            if resp.status_code != 200:
                return None
            text = resp.text
        except Exception:
            return None

        entry = _extract_entry(text)
        if not entry:
            return None

        title = _extract_xml(entry, "title")
        if not title:
            return None
        authors = _extract_authors(entry)
        categories = _extract_xml(entry, "categories")
        published = _extract_xml(entry, "published")
        if published:
            published = published[:10]
        doi = _extract_xml(entry, "doi")
        summary = _extract_xml(entry, "summary")
        if summary:
            summary = re.sub(r"\s+", " ", summary).strip()

        lines = [f"# {title}"]
        meta = []
        if authors:
            meta.append(f"**作者：** {', '.join(authors[:8])}" + (" 等" if len(authors) > 8 else ""))
        if published:
            meta.append(f"**发布：** {published}")
        if categories:
            meta.append(f"**分类：** {categories}")
        if doi:
            meta.append(f"**DOI：** {doi}")
        if meta:
            lines.append("> " + " | ".join(meta))
        lines.append("")
        if summary:
            lines.append(summary)
            lines.append("")
        lines.append("---")
        lines.append(f"*来源：[arXiv:{paper_id}](https://arxiv.org/abs/{paper_id}) | [PDF](https://arxiv.org/pdf/{paper_id})*")
        return "\n".join(lines)


def _extract_entry(xml: str) -> str | None:
    m = re.search(r"<entry>(.*?)</entry>", xml, flags=re.DOTALL)
    return m.group(1) if m else None


def _extract_xml(entry: str, tag: str) -> str:
    m = re.search(rf"<(?:\w+:)?{tag}[^>]*>(.*?)</(?:\w+:)?{tag}>", entry, flags=re.DOTALL)
    return m.group(1).strip() if m else ""


def _extract_authors(entry: str) -> list[str]:
    return [m.group(1).strip() for m in re.finditer(r"<author>\s*<name>(.*?)</name>", entry, flags=re.DOTALL)]
