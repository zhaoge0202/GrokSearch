import sys
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from grok_search.providers.grok import GrokSearchProvider
from grok_search.sources import _extract_sources_from_text
from grok_search.utils import extract_unique_urls


class SearchOptimizationsTest(unittest.IsolatedAsyncioTestCase):
    def test_extract_unique_urls_excludes_markdown_delimiters(self):
        text = "See [https://example.com/a](https://example.com/a) and (https://example.com/b)."
        self.assertEqual(
            extract_unique_urls(text),
            ["https://example.com/a", "https://example.com/b"],
        )

    def test_extract_sources_masks_markdown_links_and_url_titles(self):
        text = (
            "- [Example Docs](https://example.com/docs)\n"
            "- [https://example.com/bare](https://example.com/bare)\n"
            "- https://example.com/raw\n"
        )
        self.assertEqual(
            _extract_sources_from_text(text),
            [
                {"title": "Example Docs", "url": "https://example.com/docs"},
                {"url": "https://example.com/bare"},
                {"url": "https://example.com/raw"},
            ],
        )

    def test_parse_responses_payload_collects_citations_and_cleans_url_titles(self):
        provider = GrokSearchProvider("https://example.com/v1", "test-key", "grok-4.3")
        payload = {
            "output": [
                {
                    "type": "web_search_call",
                    "action": {
                        "type": "search",
                        "sources": [
                            {"title": "Official Spec", "url": "https://example.com/spec"},
                            {"title": "https://example.com/dup", "url": "https://example.com/dup"},
                        ],
                    },
                },
                {
                    "type": "web_search_call",
                    "action": {"type": "open_page", "url": "https://example.com/opened"},
                },
                {
                    "type": "message",
                    "content": [
                        {
                            "text": "Summary answer.",
                            "annotations": [
                                {"type": "url_citation", "url": "https://example.com/cited", "title": "Cited Page"},
                                {"type": "url_citation", "url": "https://example.com/spec", "title": "Official Spec"},
                            ],
                        }
                    ],
                },
            ]
        }
        out = provider._parse_responses_payload(payload)
        self.assertIn("Summary answer.", out)
        self.assertIn("- [Official Spec](https://example.com/spec)", out)
        self.assertIn("- https://example.com/dup", out)
        self.assertNotIn("[https://example.com/dup]", out)
        self.assertIn("- https://example.com/opened", out)
        self.assertIn("- [Cited Page](https://example.com/cited)", out)

    async def test_search_falls_back_to_chat_when_responses_fails(self):
        provider = GrokSearchProvider("https://example.com/v1", "test-key", "grok-chat-fast")
        with (
            patch.object(provider, "_execute_responses_search", AsyncMock(side_effect=RuntimeError("502"))) as resp_mock,
            patch.object(provider, "_execute_stream_with_retry", AsyncMock(return_value="fallback-ok")) as chat_mock,
        ):
            res = await provider.search("test query")
        self.assertEqual(res, "fallback-ok")
        resp_mock.assert_awaited_once()
        chat_mock.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
