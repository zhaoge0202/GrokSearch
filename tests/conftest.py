import os
import tempfile
from pathlib import Path

import pytest

# The logger is initialized at import time. Keep test logs out of user config.
os.environ.setdefault("GROK_LOG_DIR", str(Path(tempfile.gettempdir()) / "grok-search-tests"))
# Network-facing post-verification and the optional planning tools are enabled explicitly by tests.
os.environ["GROK_VERIFY_IDS"] = "false"
os.environ["GROK_VERIFY_URLS"] = "false"
os.environ["GROK_PLANNING_TOOLS"] = "false"
# Keep ambient developer API keys / CLI / transport settings from polluting unit tests.
for _var in (
    "EXA_API_KEY",
    "EXA_API_KEYS",
    "TINYFISH_API_KEY",
    "TINYFISH_API_KEYS",
    "SEARXNG_BASE_URL",
    "GROK_BACKEND",
    "GROK_CLI_ENABLED",
    "GROK_SEARCH_SOURCE_PROVIDERS",
    "GROK_FETCH_SAVE_RAW",
    "GROK_FETCH_LOCAL_FALLBACK",
    "GROK_MCP_DISABLED_TOOL_GROUPS",
    "MCP_TRANSPORT",
):
    os.environ.pop(_var, None)

from grok_search.config import config  # noqa: E402
from grok_search.providers.grok import _UNSUPPORTED_RESPONSES_URLS  # noqa: E402
from grok_search.throttle import breaker  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_breaker():
    breaker.reset()
    _UNSUPPORTED_RESPONSES_URLS.clear()
    config.reset_key_pools()
    yield
    breaker.reset()
    _UNSUPPORTED_RESPONSES_URLS.clear()
    config.reset_key_pools()
