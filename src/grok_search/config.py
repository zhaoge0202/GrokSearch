import os
import json
import logging
import re
import tempfile
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

from .key_pool import KeyPool

_log = logging.getLogger("grok_search")
_SENSITIVE_HEADER_MARKERS = ("auth", "key", "token", "secret", "password", "cookie")

_TRUE_VALUES = ("true", "1", "yes", "on")
_FALSE_VALUES = ("false", "0", "no", "off")
# Variables whose value could not be parsed, mapped to the warning shown by get_config_info.
_ENV_WARNINGS: dict[str, str] = {}


def _env_value(name: str) -> Optional[str]:
    """Stripped value of an environment variable; None when it is unset or blank."""
    value = os.getenv(name)
    if value is None or not value.strip():
        _ENV_WARNINGS.pop(name, None)
        return None
    return value.strip()


def _env_fallback(name: str, value: str, default):
    """Record (and log once) that a value was not understood, and return the default instead."""
    message = f"{name}={value!r} 无法识别，已使用默认值 {default!r}"
    if _ENV_WARNINGS.get(name) != message:
        _ENV_WARNINGS[name] = message
        _log.warning(message)
    return default


def _env_int(name: str, default: int) -> int:
    value = _env_value(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return _env_fallback(name, value, default)
    _ENV_WARNINGS.pop(name, None)
    return parsed


def _env_float(name: str, default: float) -> float:
    value = _env_value(name)
    if value is None:
        return default
    try:
        parsed = float(value)
    except ValueError:
        return _env_fallback(name, value, default)
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return _env_fallback(name, value, default)
    _ENV_WARNINGS.pop(name, None)
    return parsed


def _env_bool(name: str, default: bool) -> bool:
    """true/1/yes/on and false/0/no/off (any case); unset, blank or anything else keeps the default."""
    value = _env_value(name)
    if value is None:
        return default
    lowered = value.lower()
    if lowered in _TRUE_VALUES or lowered in _FALSE_VALUES:
        _ENV_WARNINGS.pop(name, None)
        return lowered in _TRUE_VALUES
    return _env_fallback(name, value, default)


def uses_online_suffix(api_url: str) -> bool:
    """OpenRouter needs the ':online' variant of a model for live web search."""
    return "openrouter" in (api_url or "").lower()


def apply_online_suffix(model: str, api_url: str) -> str:
    """The name to send: ':online' appended on OpenRouter, unchanged for other gateways."""
    if model and uses_online_suffix(api_url) and not model.endswith(":online"):
        return f"{model}:online"
    return model


def mask_url(url: str) -> str:
    """A URL for display: credentials in userinfo, query values and the fragment are replaced by ***."""
    if not url:
        return url
    try:
        parts = urlsplit(url.strip())
        netloc = parts.netloc
        if "@" in netloc:
            netloc = "***@" + netloc.rsplit("@", 1)[1]
        query = "&".join(
            (item.split("=", 1)[0] + "=***") if "=" in item else "***"
            for item in parts.query.split("&") if item
        )
        return urlunsplit((parts.scheme, netloc, parts.path, query, "***" if parts.fragment else ""))
    except ValueError:
        return "***"


# Used when neither GROK_MODEL nor the config file names a model. The "(high)" thinking suffix is CPA's
# (CLIProxyAPI turns it into reasoning effort high); on a gateway that does not take thinking suffixes set
# GROK_MODEL. A multi-agent search bills 0.5-1.6M prompt tokens (about $0.5-0.9 in 2026-10 tests).
DEFAULT_MODEL = "grok-4.20-multi-agent-0309(high)"


class Config:
    _instance = None
    _SETUP_COMMAND = (
        'claude mcp add-json grok-search --scope user '
        '\'{"type":"stdio","command":"uvx","args":["--from",'
        '"git+https://github.com/zhaoge0202/GrokSearch@main","grok-search"],'
        '"env":{"GROK_API_URL":"your-api-url","GROK_API_KEY":"your-api-key"}}\''
    )
    _DEFAULT_MODEL = DEFAULT_MODEL

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._config_file = None
            cls._instance._cached_model = None
            cls._instance._model_source = None  # where _cached_model came from: env | config | default | switch_model
            cls._instance._model_persisted = False
            cls._instance._private_dir = None
            cls._instance._log_dir = None  # (GROK_LOG_DIR value, resolved directory or None)
            cls._instance._notes = {}  # topic -> problem with the config file or log directory
            cls._instance._key_pools = {
                "grok": KeyPool("grok"),
                "tavily": KeyPool("tavily"),
                "firecrawl": KeyPool("firecrawl"),
                "exa": KeyPool("exa"),
                "tinyfish": KeyPool("tinyfish"),
            }
        return cls._instance

    @property
    def _tavily_key_index(self) -> int:
        return self._key_pools["tavily"].index

    @_tavily_key_index.setter
    def _tavily_key_index(self, value: int) -> None:
        self._key_pools["tavily"].index = value

    def key_pool(self, provider: str) -> KeyPool:
        return self._key_pools[provider]

    def reset_key_pools(self) -> None:
        for pool in self._key_pools.values():
            pool.reset()

    def key_pool_status(self) -> dict:
        return {
            provider: self._key_pools[provider].status(keys, self._mask_api_key)
            for provider, keys in (
                ("grok", self.grok_api_keys),
                ("tavily", self.tavily_api_keys),
                ("firecrawl", self.firecrawl_api_keys),
                ("exa", self.exa_api_keys),
                ("tinyfish", self.tinyfish_api_keys),
            )
            if keys
        }

    # ------------------------------------------------------------ local files
    @staticmethod
    def _home_config_dir() -> Optional[Path]:
        try:
            return Path.home() / ".config" / "grok-search"
        except (RuntimeError, KeyError, OSError):  # no HOME and no passwd entry
            return None

    def _fallback_dir(self) -> Optional[Path]:
        """A private (0700) temp directory, created once per process, used when ~/.config/grok-search
        cannot be written. The working directory is never used: under Claude Code it is the project."""
        if self._private_dir is None:
            try:
                self._private_dir = Path(tempfile.mkdtemp(prefix="grok-search-"))
            except OSError:
                return None
        return self._private_dir

    def _note(self, topic: str, message: Optional[str]) -> None:
        """Remember (and log once) a local-file problem for get_config_info; None clears it."""
        if message is None:
            self._notes.pop(topic, None)
        elif self._notes.get(topic) != message:
            self._notes[topic] = message
            _log.warning(message)

    @property
    def config_file(self) -> Optional[Path]:
        """~/.config/grok-search/config.json, or the private temp directory once that could not be
        written. Reading never creates directories; None when no location can be determined."""
        if self._config_file is None:
            home_dir = self._home_config_dir()
            if home_dir is not None:
                self._config_file = home_dir / "config.json"
            else:
                fallback = self._fallback_dir()
                if fallback is None:
                    return None
                self._config_file = fallback / "config.json"
                self._note("config_file_fallback", f"无法确定用户主目录，配置保存在临时目录 {self._config_file}，服务器重启后不会保留")
        return self._config_file

    def _load_config_file(self) -> dict:
        """The config file as a dict. A missing, unreadable or non-object file counts as empty."""
        path = self.config_file
        if path is None:
            return {}
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            self._note("config_file", None)
            return {}
        except (OSError, ValueError) as e:
            self._note("config_file", f"无法读取配置文件 {path}（{type(e).__name__}: {e}），已忽略")
            return {}
        if not isinstance(data, dict):
            self._note("config_file", f"配置文件 {path} 的顶层不是 JSON 对象（{type(data).__name__}），已忽略")
            return {}
        self._note("config_file", None)
        return data

    @staticmethod
    def _write_json(path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def _save_config_file(self, config_data: dict) -> None:
        """Write config.json; when its directory is not writable, use the private temp directory instead."""
        path = self.config_file
        error: Optional[Exception] = None
        if path is not None:
            try:
                self._write_json(path, config_data)
                return
            except OSError as e:
                error = e
        fallback = self._fallback_dir()
        if fallback is None or (path is not None and path.parent == fallback):
            raise ValueError(f"无法保存配置文件: {error or '无法确定配置目录'}")
        target = fallback / "config.json"
        try:
            self._write_json(target, config_data)
        except OSError as e:
            raise ValueError(f"无法保存配置文件: {e}")
        self._config_file = target
        self._note(
            "config_file_fallback",
            f"{path or '~/.config/grok-search/config.json'} 不可写（{error or '无法确定用户主目录'}），"
            f"配置改存到临时目录 {target}，服务器重启后不会保留",
        )

    @property
    def config_file_is_temporary(self) -> bool:
        return self._private_dir is not None and self._config_file is not None and self._config_file.parent == self._private_dir

    # ------------------------------------------------------------------ basics
    @property
    def debug_enabled(self) -> bool:
        return _env_bool("GROK_DEBUG", False)

    @property
    def retry_max_attempts(self) -> int:
        return max(0, _env_int("GROK_RETRY_MAX_ATTEMPTS", 3))

    @property
    def retry_multiplier(self) -> float:
        return _env_float("GROK_RETRY_MULTIPLIER", 1.0)

    @property
    def retry_max_wait(self) -> int:
        return _env_int("GROK_RETRY_MAX_WAIT", 10)

    @property
    def retry_budget_s(self) -> float:
        """Total seconds one call may spend waiting between retries. 0 disables the budget."""
        return max(0.0, _env_float("GROK_RETRY_BUDGET_S", 45.0))

    @property
    def read_timeout_s(self) -> float:
        """Longest silence allowed while waiting for Grok's answer (per read, not per call).

        Buffering gateways send nothing until the answer is complete, so this also caps how
        long one attempt may think before it fails with error_type "timeout".
        """
        return max(5.0, _env_float("GROK_READ_TIMEOUT_S", 180.0))

    @property
    def search_timeout_s(self) -> float:
        """Wall-clock bound of one web_search Grok call: queueing, every attempt and every retry wait. 0 disables it."""
        return max(0.0, _env_float("GROK_SEARCH_TIMEOUT_S", 300.0))

    @property
    def api_mode(self) -> str:
        """chat (default): POST /chat/completions; responses: POST /responses (the Responses API, which
        xAI and CLIProxyAPI stream event by event instead of sending the answer only when it is complete);
        auto: try /responses first and fall back to /chat/completions when the endpoint is unsupported."""
        value = _env_value("GROK_API_MODE")
        if value is None:
            return "chat"
        if value.lower() in ("chat", "responses", "auto"):
            _ENV_WARNINGS.pop("GROK_API_MODE", None)
            return value.lower()
        return _env_fallback("GROK_API_MODE", value, "chat")

    @property
    def reasoning_effort(self) -> Optional[str]:
        """Optional reasoning.effort (e.g. 'low', 'medium', 'high') sent in Responses API search payloads."""
        value = _env_value("GROK_REASONING_EFFORT")
        return value.lower() if value else None

    @property
    def ssl_verify_enabled(self) -> bool:
        """Verify TLS certificates for outbound HTTP requests (GROK_SSL_VERIFY, default true)."""
        return _env_bool("GROK_SSL_VERIFY", True)

    @property
    def key_cooldown_s(self) -> float:
        """Cooldown seconds after a pooled key fails with auth/quota/rate_limit (GROK_KEY_COOLDOWN_S, default 1800)."""
        return max(0.0, _env_float("GROK_KEY_COOLDOWN_S", 1800.0))

    @property
    def web_search_tool_enabled(self) -> bool:
        """Include built-in web_search/x_search tools in upstream payloads (GROK_WEB_SEARCH_TOOL, default true)."""
        return _env_bool("GROK_WEB_SEARCH_TOOL", True)

    @property
    def extra_headers(self) -> dict[str, str]:
        """Optional custom headers JSON object injected on Grok upstream requests (GROK_EXTRA_HEADERS)."""
        raw = _env_value("GROK_EXTRA_HEADERS")
        if raw is None:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return _env_fallback("GROK_EXTRA_HEADERS", raw, {})
        if not isinstance(parsed, dict):
            return _env_fallback("GROK_EXTRA_HEADERS", raw, {})
        headers: dict[str, str] = {}
        for k, v in parsed.items():
            if not isinstance(k, str) or isinstance(v, (dict, list)) or v is None:
                return _env_fallback("GROK_EXTRA_HEADERS", raw, {})
            name = k.strip()
            val = str(v).strip()
            if not name or any(c in name + val for c in ("\r", "\n", "\x00")):
                return _env_fallback("GROK_EXTRA_HEADERS", raw, {})
            headers[name] = val
        _ENV_WARNINGS.pop("GROK_EXTRA_HEADERS", None)
        return headers

    def _masked_extra_headers(self) -> dict[str, str] | str:
        headers = self.extra_headers
        if not headers:
            return "未设置"
        return {
            k: ("***" if any(m in k.lower() for m in _SENSITIVE_HEADER_MARKERS) else v)
            for k, v in headers.items()
        }

    @property
    def retry_extra_status_codes(self) -> frozenset[int]:
        """Additional HTTP status codes treated as retryable on Grok upstream (GROK_RETRY_EXTRA_STATUS_CODES)."""
        raw = _env_value("GROK_RETRY_EXTRA_STATUS_CODES")
        if raw is None:
            return frozenset()
        codes: list[int] = []
        for token in re.split(r"[,\s]+", raw):
            if not token:
                continue
            try:
                code = int(token)
            except ValueError:
                return _env_fallback("GROK_RETRY_EXTRA_STATUS_CODES", raw, frozenset())
            if not (100 <= code <= 599):
                return _env_fallback("GROK_RETRY_EXTRA_STATUS_CODES", raw, frozenset())
            codes.append(code)
        _ENV_WARNINGS.pop("GROK_RETRY_EXTRA_STATUS_CODES", None)
        return frozenset(codes)

    @property
    def output_cleanup_enabled(self) -> bool:
        """Sanitize <think> tags and boilerplate refusal headers from answers (GROK_OUTPUT_CLEANUP, default true)."""
        if _env_value("GROK_OUTPUT_CLEANUP") is not None:
            return _env_bool("GROK_OUTPUT_CLEANUP", True)
        return _env_bool("GROK_FILTER_THINK_TAGS", True)

    # -------------------------------------------------------- throttling / breaker
    @property
    def max_concurrency(self) -> int:
        return max(1, _env_int("GROK_MAX_CONCURRENCY", 16))

    @property
    def breaker_threshold(self) -> int:
        return max(1, _env_int("GROK_BREAKER_THRESHOLD", 3))

    @property
    def breaker_window_s(self) -> float:
        return max(1.0, _env_float("GROK_BREAKER_WINDOW_S", 60.0))

    @property
    def breaker_cooldown_s(self) -> float:
        return max(1.0, _env_float("GROK_BREAKER_COOLDOWN_S", 60.0))

    @property
    def breaker_max_cooldown_s(self) -> float:
        return max(self.breaker_cooldown_s, _env_float("GROK_BREAKER_MAX_COOLDOWN_S", 300.0))

    # ---------------------------------------------------------------- search
    @property
    def search_style(self) -> str:
        """concise (default) or explanatory; unknown values fall back to concise."""
        value = _env_value("GROK_SEARCH_STYLE")
        if value is None:
            return "concise"
        if value.lower() in ("explanatory", "concise"):
            return value.lower()
        return _env_fallback("GROK_SEARCH_STYLE", value, "concise")

    @property
    def models_cache_ttl_s(self) -> float:
        """How long a successful /models list is trusted; 0 refetches on every check."""
        return max(0.0, _env_float("GROK_MODELS_CACHE_TTL_S", 600.0))

    @property
    def verify_ids(self) -> bool:
        return _env_bool("GROK_VERIFY_IDS", True)

    @property
    def verify_urls(self) -> bool:
        return _env_bool("GROK_VERIFY_URLS", True)

    @property
    def verify_timeout_s(self) -> float:
        return max(1.0, _env_float("GROK_VERIFY_TIMEOUT_S", 30.0))

    @property
    def verify_mailto(self) -> str:
        return os.getenv("GROK_VERIFY_MAILTO", "").strip()

    @property
    def verify_fake_ip(self) -> str:
        """doh (default), skip or allow: URL checks for hosts the local resolver maps to fake-ip (198.18.0.0/15)."""
        value = _env_value("GROK_VERIFY_FAKE_IP")
        if value is None:
            return "doh"
        if value.lower() in ("doh", "skip", "allow"):
            return value.lower()
        return _env_fallback("GROK_VERIFY_FAKE_IP", value, "doh")

    @property
    def verify_doh_url(self) -> str:
        """DNS-over-HTTPS JSON endpoint used by GROK_VERIFY_FAKE_IP=doh (sent through the configured proxy)."""
        return os.getenv("GROK_VERIFY_DOH_URL", "").strip() or "https://cloudflare-dns.com/dns-query"

    @property
    def verify_detail(self) -> str:
        """compact (default): web_search's verification lists only problems, with all counts in summary;
        full: also every resolved identifier record, reachable URL and matching title check."""
        value = _env_value("GROK_VERIFY_DETAIL")
        if value is None:
            return "compact"
        if value.lower() in ("compact", "full"):
            _ENV_WARNINGS.pop("GROK_VERIFY_DETAIL", None)
            return value.lower()
        return _env_fallback("GROK_VERIFY_DETAIL", value, "compact")

    @property
    def planning_tools_enabled(self) -> bool:
        return _env_bool("GROK_PLANNING_TOOLS", False)

    @property
    def tool_prefix(self) -> str:
        """GROK_TOOL_PREFIX, put before every tool name (read at start): for clients that do not namespace MCP
        tools and drop one of two tools with the same name (AstrBot replaces its own web_search with this
        server's, or the other way round). Letters, digits, "_" and "-", at most 20 characters; empty by default."""
        value = _env_value("GROK_TOOL_PREFIX")
        if value is None:
            return ""
        if re.fullmatch(r"[A-Za-z0-9_-]{1,20}", value):
            _ENV_WARNINGS.pop("GROK_TOOL_PREFIX", None)
            return value
        return _env_fallback("GROK_TOOL_PREFIX", value, "")

    # ----------------------------------------------------------------- fetch
    @property
    def fetch_min_chars(self) -> int:
        return max(0, _env_int("GROK_FETCH_MIN_CHARS", 2000))

    @property
    def fetch_max_chars(self) -> int:
        return max(1000, _env_int("GROK_FETCH_MAX_CHARS", 40000))

    @property
    def fetch_max_chars_cjk(self) -> int:
        """Default page size when CJK text dominates: CJK costs about one token per character, so a
        40,000-character page can exceed the ~25k-token MCP result limit of Claude Code."""
        return max(1000, _env_int("GROK_FETCH_MAX_CHARS_CJK", 20000))

    @property
    def fetch_arxiv_budget_s(self) -> float:
        """Wall-clock budget of the arXiv API fast path in web_fetch (spacing gate, retry and request included)."""
        return max(1.0, _env_float("GROK_FETCH_ARXIV_BUDGET_S", 8.0))

    @property
    def fetch_max_age_s(self) -> float:
        """Oldest Firecrawl cache entry web_fetch accepts (sent as maxAge). 0 always scrapes fresh;
        Firecrawl's own default would serve copies up to 2 days old."""
        return max(0.0, _env_float("GROK_FETCH_MAX_AGE_S", 0.0))

    @property
    def fetch_page_first(self) -> str:
        """Which extractor reads an ordinary web page first. firecrawl (default): a live scrape (maxAge
        GROK_FETCH_MAX_AGE_S), Tavily only when it fails; tavily: Tavily's cached copy first (cheaper and
        faster, but Tavily has no freshness control and served a python.org copy over a week old)."""
        value = _env_value("GROK_FETCH_PAGE_FIRST")
        if value is None:
            return "firecrawl"
        if value.lower() in ("firecrawl", "tavily"):
            _ENV_WARNINGS.pop("GROK_FETCH_PAGE_FIRST", None)
            return value.lower()
        return _env_fallback("GROK_FETCH_PAGE_FIRST", value, "firecrawl")

    @property
    def fetch_strip_images(self) -> bool:
        """Drop Markdown image markup from extracted web pages (badges, icons, logos; the alt text stays).
        Verbatim files are never changed."""
        return _env_bool("GROK_FETCH_STRIP_IMAGES", True)

    @property
    def fetch_direct_enabled(self) -> bool:
        """Download text resources (raw code/config/text URLs) directly instead of through the extractors.

        Through a proxy or a fake-ip TUN only the well-known code hosts (direct.TRUSTED_HOSTS) are
        downloaded directly; the proxy, not this process, decides where other names lead."""
        return _env_bool("GROK_FETCH_DIRECT", True)

    @property
    def fetch_specialists_mode(self) -> str:
        """Domain specialists in web_fetch:
        - auto (default; also true/1/yes/on): API-superior targets (GitHub issues/PRs/gists/releases/repos,
          HuggingFace, Hacker News, Stack Overflow) before extractors; wiki/package extractors as fallback.
        - all: try every specialist (including PyPI/npm/Crates/NuGet/Wikipedia/MediaWiki) before extractors.
        - fallback: try specialists only after extractors fail or when no extractor is configured.
        - off (also false/0/no): disable domain specialists."""
        value = _env_value("GROK_FETCH_SPECIALISTS")
        if value is None:
            return "auto"
        lowered = value.lower()
        if lowered in _TRUE_VALUES or lowered == "auto":
            _ENV_WARNINGS.pop("GROK_FETCH_SPECIALISTS", None)
            return "auto"
        if lowered in _FALSE_VALUES or lowered == "off":
            _ENV_WARNINGS.pop("GROK_FETCH_SPECIALISTS", None)
            return "off"
        if lowered in ("all", "fallback"):
            _ENV_WARNINGS.pop("GROK_FETCH_SPECIALISTS", None)
            return lowered
        return _env_fallback("GROK_FETCH_SPECIALISTS", value, "auto")

    @property
    def fetch_specialist_timeout_s(self) -> float:
        return max(3.0, _env_float("GROK_FETCH_SPECIALIST_TIMEOUT_S", 15.0))

    @property
    def github_token(self) -> str | None:
        return _env_value("GITHUB_TOKEN")

    @property
    def hf_token(self) -> str | None:
        return _env_value("HF_TOKEN")

    @property
    def tavily_extract_timeout_s(self) -> float:
        return max(5.0, _env_float("TAVILY_EXTRACT_TIMEOUT_S", 30.0))

    @property
    def fetch_snapshot_ttl_s(self) -> float:
        """Idle lifetime of a web_fetch page snapshot used for paging."""
        return max(30.0, _env_float("GROK_FETCH_SNAPSHOT_TTL_S", 900.0))

    @property
    def fetch_hedge_delay_s(self) -> float:
        """Delay in seconds before launching a hedged secondary extractor (GROK_FETCH_HEDGE_DELAY; 0 disables)."""
        return max(0.0, _env_float("GROK_FETCH_HEDGE_DELAY", 4.0))

    @property
    def fetch_save_raw(self) -> bool:
        """Persist full fetched markdown/text onto disk by default when true (GROK_FETCH_SAVE_RAW, default false)."""
        return _env_bool("GROK_FETCH_SAVE_RAW", False)

    @property
    def fetch_raw_dir(self) -> Optional[Path]:
        """Directory used by web_fetch when saving raw fetched payloads (GROK_FETCH_RAW_DIR)."""
        custom = _env_value("GROK_FETCH_RAW_DIR")
        if custom:
            return Path(custom).expanduser()
        base = self._home_config_dir()
        if base is not None:
            return base / "raw"
        fb = self._fallback_dir()
        return (fb / "raw") if fb else None

    @property
    def fetch_local_fallback(self) -> bool:
        """Allow local trafilatura/HTML extraction automatically when no cloud extractor is configured."""
        return _env_bool("GROK_FETCH_LOCAL_FALLBACK", False)

    @property
    def grok_backend(self) -> str:
        """Search backend selection: auto | api | cli | searxng (GROK_BACKEND, default auto)."""
        value = _env_value("GROK_BACKEND")
        if value is None:
            return "auto"
        lowered = value.lower()
        if lowered in ("auto", "api", "cli", "searxng"):
            _ENV_WARNINGS.pop("GROK_BACKEND", None)
            return lowered
        return _env_fallback("GROK_BACKEND", value, "auto")

    @property
    def grok_cli_enabled(self) -> bool:
        """Allow GROK_BACKEND=auto to fall back to local `grok` CLI when API/SearXNG are unconfigured."""
        return _env_bool("GROK_CLI_ENABLED", False)

    @property
    def grok_cli_path(self) -> str:
        return _env_value("GROK_CLI_PATH") or "grok"

    @property
    def grok_cli_timeout_s(self) -> float:
        return max(5.0, _env_float("GROK_CLI_TIMEOUT_S", 120.0))

    @property
    def search_source_providers(self) -> tuple[str, ...]:
        """Ordered extra-source engines (GROK_SEARCH_SOURCE_PROVIDERS, default tavily,firecrawl)."""
        allowed = ("tavily", "firecrawl", "exa", "tinyfish", "searxng")
        default = ("tavily", "firecrawl")
        raw = _env_value("GROK_SEARCH_SOURCE_PROVIDERS")
        if raw is None:
            return default
        picked: list[str] = []
        for token in re.split(r"[,\s]+", raw.lower()):
            if not token:
                continue
            if token not in allowed:
                return _env_fallback("GROK_SEARCH_SOURCE_PROVIDERS", raw, default)
            if token not in picked:
                picked.append(token)
        _ENV_WARNINGS.pop("GROK_SEARCH_SOURCE_PROVIDERS", None)
        return tuple(picked) if picked else default

    @property
    def mcp_transport(self) -> str:
        """MCP server transport: stdio | http | streamable-http | sse (MCP_TRANSPORT, default stdio)."""
        value = _env_value("MCP_TRANSPORT")
        if value is None:
            return "stdio"
        lowered = value.lower()
        if lowered in ("stdio", "http", "streamable-http", "sse"):
            _ENV_WARNINGS.pop("MCP_TRANSPORT", None)
            return lowered
        return _env_fallback("MCP_TRANSPORT", value, "stdio")

    @property
    def mcp_host(self) -> str:
        return _env_value("MCP_HOST") or "127.0.0.1"

    @property
    def mcp_port(self) -> int:
        return min(65535, max(1, _env_int("MCP_PORT", 8000)))

    @property
    def mcp_auth_token(self) -> str:
        return (os.getenv("MCP_AUTH_TOKEN") or "").strip()

    @property
    def allow_unauthenticated_remote(self) -> bool:
        return _env_bool("GROK_ALLOW_UNAUTHENTICATED_REMOTE", False)

    @property
    def enable_admin_tools(self) -> bool:
        """Expose switch_model / toggle_builtin_tools (default true on stdio, false on remote HTTP/SSE)."""
        if _env_value("GROK_ENABLE_ADMIN_TOOLS") is not None:
            return _env_bool("GROK_ENABLE_ADMIN_TOOLS", True)
        return self.mcp_transport == "stdio"

    @property
    def disabled_tool_groups(self) -> frozenset[str]:
        """Tool groups excluded from registration (GROK_MCP_DISABLED_TOOL_GROUPS)."""
        raw = _env_value("GROK_MCP_DISABLED_TOOL_GROUPS")
        if not raw:
            return frozenset()
        return frozenset(tok.strip().lower() for tok in re.split(r"[,\s]+", raw) if tok.strip())

    @property
    def research_db_path(self) -> Path:
        custom = _env_value("GROK_RESEARCH_DB")
        if custom:
            return Path(custom).expanduser()
        home_dir = self._home_config_dir()
        if home_dir is not None:
            return home_dir / "research.db"
        fb = self._fallback_dir()
        return (fb / "research.db") if fb else Path(tempfile.gettempdir()) / "grok-search-research.db"

    @property
    def research_budget_s(self) -> float:
        return max(10.0, _env_float("GROK_RESEARCH_BUDGET_S", 240.0))

    @property
    def research_hard_timeout_s(self) -> float:
        return max(self.research_budget_s, _env_float("GROK_RESEARCH_HARD_TIMEOUT_S", 600.0))

    # ------------------------------------------------------------------- map
    @property
    def map_regex_timeout_s(self) -> float:
        """Wall-clock limit of web_map's local select_domains matching, which runs in a child process
        that is killed when it is exceeded (the results then come back unfiltered)."""
        return min(60.0, max(0.5, _env_float("GROK_MAP_REGEX_TIMEOUT_S", 2.0)))

    # ------------------------------------------------------------- endpoints
    @property
    def grok_api_url(self) -> str:
        # Normalised once so /chat/completions and /models are joined the same way:
        # "https://host/v1/" must not turn into "https://host/v1//chat/completions".
        url = (os.getenv("GROK_API_URL") or "").strip().rstrip("/")
        if not url:
            raise ValueError(
                f"Grok API URL 未配置！\n"
                f"请使用以下命令配置 MCP 服务器：\n{self._SETUP_COMMAND}"
            )
        return url

    @property
    def grok_api_keys(self) -> list[str]:
        """Configured Grok API keys from GROK_API_KEYS (or fallback GROK_API_KEY), preserving order."""
        return self._multi_env_keys("GROK_API_KEYS", "GROK_API_KEY")

    @property
    def grok_api_key(self) -> str:
        keys = self.grok_api_keys
        if not keys:
            raise ValueError(
                f"Grok API Key 未配置！\n"
                f"请使用以下命令配置 MCP 服务器：\n{self._SETUP_COMMAND}"
            )
        return keys[0]

    def next_grok_api_key(self, *, exclude: set[str] | frozenset[str] = frozenset()) -> str | None:
        return self._key_pools["grok"].next_key(
            self.grok_api_keys, cooldown_s=self.key_cooldown_s, exclude=exclude,
        )

    @property
    def tavily_enabled(self) -> bool:
        return _env_bool("TAVILY_ENABLED", True)

    @property
    def tavily_api_url(self) -> str:
        return os.getenv("TAVILY_API_URL", "https://api.tavily.com")

    @staticmethod
    def _split_api_keys(value: str | None) -> list[str]:
        if not value:
            return []
        return [key.strip() for key in re.split(r"[,;\r\n]+", value) if key.strip()]

    @property
    def tavily_api_keys(self) -> list[str]:
        """Configured Tavily API keys from TAVILY_API_KEYS (or fallback TAVILY_API_KEY), preserving order."""
        return self._multi_env_keys("TAVILY_API_KEYS", "TAVILY_API_KEY", split_single=True)

    @property
    def tavily_api_key(self) -> str | None:
        keys = self.tavily_api_keys
        return keys[0] if keys else None

    def next_tavily_api_key(self, *, exclude: set[str] | frozenset[str] = frozenset()) -> str | None:
        """Thread-safe round-robin selection across healthy configured Tavily API keys."""
        return self._key_pools["tavily"].next_key(
            self.tavily_api_keys, cooldown_s=self.key_cooldown_s, exclude=exclude,
        )

    @property
    def tavily_active(self) -> bool:
        """Tavily is used only when it is enabled *and* has a key."""
        return self.tavily_enabled and bool(self.tavily_api_keys)

    @property
    def firecrawl_api_url(self) -> str:
        return os.getenv("FIRECRAWL_API_URL", "https://api.firecrawl.dev/v2")

    @property
    def firecrawl_api_keys(self) -> list[str]:
        """Configured Firecrawl API keys from FIRECRAWL_API_KEYS (or fallback FIRECRAWL_API_KEY)."""
        return self._multi_env_keys("FIRECRAWL_API_KEYS", "FIRECRAWL_API_KEY")

    def _multi_env_keys(self, plural_env: str, single_env: str, *, split_single: bool = False) -> list[str]:
        keys = self._split_api_keys(os.getenv(plural_env))
        if keys:
            return keys
        raw = os.getenv(single_env)
        if split_single:
            return self._split_api_keys(raw)
        single = (raw or "").strip()
        return [single] if single else []

    @property
    def firecrawl_api_key(self) -> str | None:
        keys = self.firecrawl_api_keys
        return keys[0] if keys else None

    def next_firecrawl_api_key(self, *, exclude: set[str] | frozenset[str] = frozenset()) -> str | None:
        return self._key_pools["firecrawl"].next_key(
            self.firecrawl_api_keys, cooldown_s=self.key_cooldown_s, exclude=exclude,
        )

    def mark_key_failure(self, provider: str, key: str, reason: str = "") -> None:
        self._key_pools[provider].mark_failure(key, cooldown_s=self.key_cooldown_s, reason=reason)

    def mark_key_success(self, provider: str, key: str) -> None:
        self._key_pools[provider].mark_success(key)

    @property
    def firecrawl_active(self) -> bool:
        return bool(self.firecrawl_api_keys)

    @property
    def exa_enabled(self) -> bool:
        return _env_bool("EXA_ENABLED", True)

    @property
    def exa_api_url(self) -> str:
        return os.getenv("EXA_API_URL", "https://api.exa.ai")

    @property
    def exa_api_keys(self) -> list[str]:
        return self._multi_env_keys("EXA_API_KEYS", "EXA_API_KEY")

    @property
    def exa_api_key(self) -> str | None:
        keys = self.exa_api_keys
        return keys[0] if keys else None

    def next_exa_api_key(self, *, exclude: set[str] | frozenset[str] = frozenset()) -> str | None:
        return self._key_pools["exa"].next_key(self.exa_api_keys, cooldown_s=self.key_cooldown_s, exclude=exclude)

    @property
    def exa_active(self) -> bool:
        return self.exa_enabled and bool(self.exa_api_keys)

    @property
    def tinyfish_enabled(self) -> bool:
        return _env_bool("TINYFISH_ENABLED", True)

    @property
    def tinyfish_api_url(self) -> str:
        return os.getenv("TINYFISH_API_URL", "https://api.tinyfish.ai")

    @property
    def tinyfish_api_keys(self) -> list[str]:
        return self._multi_env_keys("TINYFISH_API_KEYS", "TINYFISH_API_KEY")

    @property
    def tinyfish_api_key(self) -> str | None:
        keys = self.tinyfish_api_keys
        return keys[0] if keys else None

    def next_tinyfish_api_key(self, *, exclude: set[str] | frozenset[str] = frozenset()) -> str | None:
        return self._key_pools["tinyfish"].next_key(
            self.tinyfish_api_keys, cooldown_s=self.key_cooldown_s, exclude=exclude,
        )

    @property
    def tinyfish_active(self) -> bool:
        return self.tinyfish_enabled and bool(self.tinyfish_api_keys)

    @property
    def searxng_base_url(self) -> str:
        return (os.getenv("SEARXNG_BASE_URL") or "").strip().rstrip("/")

    @property
    def searxng_engines(self) -> str:
        return _env_value("SEARXNG_ENGINES") or ""

    @property
    def searxng_summarize(self) -> bool:
        return _env_bool("SEARXNG_SUMMARIZE", True)

    @property
    def searxng_active(self) -> bool:
        return bool(self.searxng_base_url)

    def provider_status(self) -> dict:
        """Effective state of the optional engines, as used by web_fetch, web_map and extra_sources."""
        if not self.tavily_enabled:
            tavily = "disabled (TAVILY_ENABLED=false)"
        elif not self.tavily_api_keys:
            tavily = "not configured (TAVILY_API_KEY)"
        else:
            tavily = "active"
        firecrawl = "active" if self.firecrawl_active else "not configured (FIRECRAWL_API_KEY)"
        status = {"tavily": tavily, "firecrawl": firecrawl}
        selected = set(self.search_source_providers)
        if "exa" in selected or self.exa_api_keys or not self.exa_enabled:
            status["exa"] = "disabled (EXA_ENABLED=false)" if not self.exa_enabled else (
                "active" if self.exa_api_keys else "not configured (EXA_API_KEY)"
            )
        if "tinyfish" in selected or self.tinyfish_api_keys or not self.tinyfish_enabled:
            status["tinyfish"] = "disabled (TINYFISH_ENABLED=false)" if not self.tinyfish_enabled else (
                "active" if self.tinyfish_api_keys else "not configured (TINYFISH_API_KEY)"
            )
        if "searxng" in selected or self.searxng_active:
            status["searxng"] = "active" if self.searxng_active else "not configured (SEARXNG_BASE_URL)"
        return status

    @property
    def log_level(self) -> str:
        value = _env_value("GROK_LOG_LEVEL")
        if value is None:
            return "INFO"
        level = value.upper()
        if level == "WARN":
            level = "WARNING"
        if level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            return level
        return _env_fallback("GROK_LOG_LEVEL", value, "INFO")

    @property
    def log_retention_days(self) -> int:
        """How many daily log files are kept; older ones are deleted."""
        return max(1, _env_int("GROK_LOG_RETENTION_DAYS", 7))

    @property
    def log_dir(self) -> Optional[Path]:
        """Directory of the daily log files, created on first use.

        An absolute GROK_LOG_DIR is used as given; a relative one lives under ~/.config/grok-search.
        When it cannot be created or written the logs go to the private temp directory (never the
        working directory); None means file logging is unavailable.
        """
        raw = _env_value("GROK_LOG_DIR") or "logs"
        if self._log_dir is not None and self._log_dir[0] == raw:
            return self._log_dir[1]
        try:
            wanted: Optional[Path] = Path(raw).expanduser()
        except RuntimeError:
            wanted = Path(raw)
        if not wanted.is_absolute():
            home_dir = self._home_config_dir()
            wanted = home_dir / wanted if home_dir is not None else None
        resolved: Optional[Path] = None
        error = "无法确定用户主目录"
        if wanted is not None:
            try:
                wanted.mkdir(parents=True, exist_ok=True)
                if not os.access(wanted, os.W_OK | os.X_OK):
                    raise PermissionError(f"没有写权限: {wanted}")
                resolved = wanted
            except OSError as e:
                error = str(e) or type(e).__name__
        if resolved is None:
            fallback = self._fallback_dir()
            if fallback is not None:
                try:
                    (fallback / "logs").mkdir(exist_ok=True)
                    resolved = fallback / "logs"
                except OSError:
                    pass
            self._note("log_dir", f"日志目录 {wanted or raw} 不可用（{error}），" + (
                f"日志改写到临时目录 {resolved}" if resolved else "已停用文件日志"))
        else:
            self._note("log_dir", None)
        self._log_dir = (raw, resolved)
        return resolved

    # ------------------------------------------------------------------ model
    def _apply_model_suffix(self, model: str) -> str:
        try:
            url = self.grok_api_url
        except ValueError:
            return model
        return apply_online_suffix(model, url)

    def _resolve_model(self) -> tuple[str, str]:
        """(model, source) from the environment, then the config file, then the built-in default."""
        env_model = _env_value("GROK_MODEL")
        if env_model:
            return env_model, "env"
        file_model = self._load_config_file().get("model")
        if isinstance(file_model, str) and file_model.strip():
            return file_model.strip(), "config"
        return self._DEFAULT_MODEL, "default"

    @property
    def grok_model_source(self) -> str:
        """Where the model in use comes from: env, switch_model (this process), config (file) or default."""
        self.grok_model
        return self._model_source or "default"

    @property
    def grok_model_note(self) -> Optional[str]:
        """How long a model chosen with switch_model lasts; None for any other source."""
        if self.grok_model_source != "switch_model":
            return None
        env_model = _env_value("GROK_MODEL")
        if env_model:
            return (f"由 switch_model 设置，只在当前进程有效：环境变量 GROK_MODEL={env_model} 优先于配置文件，"
                    f"服务器重启后会恢复为 {env_model}")
        if not self._model_persisted:
            return "由 switch_model 设置，但未能保存到配置文件，只在当前进程有效"
        if self.config_file_is_temporary:
            return f"由 switch_model 设置并保存到临时目录 {self.config_file}，服务器重启后不会保留"
        return f"由 switch_model 设置并保存到 {self.config_file}，服务器重启后仍然生效"

    @property
    def grok_model(self) -> str:
        if self._cached_model is not None:
            return self._cached_model
        model, source = self._resolve_model()
        self._cached_model = self._apply_model_suffix(model)
        self._model_source = source
        return self._cached_model

    def set_model(self, model: str) -> Optional[str]:
        """Make model the default for the rest of this process and save it to the config file.

        The in-process switch always applies; returns a warning when the file could not be written.
        """
        model = (model or "").strip()
        if not model:
            raise ValueError("模型名不能为空")
        config_data = self._load_config_file()
        config_data["model"] = model
        warning = None
        try:
            self._save_config_file(config_data)
            self._model_persisted = True
        except ValueError as e:
            self._model_persisted = False
            warning = f"{e}；本次切换只在当前进程有效"
        self._cached_model = self._apply_model_suffix(model)
        env_model = _env_value("GROK_MODEL")
        # Switching back to the GROK_MODEL value is what a restart would give too: the source is env again.
        self._model_source = "env" if env_model and self._apply_model_suffix(env_model) == self._cached_model else "switch_model"
        return warning

    @staticmethod
    def _mask_api_key(key: str) -> str:
        """脱敏显示 API Key：最多显示四分之一；短于 24 个字符时最多显示末尾 4 个字符，32 个字符起首尾各 4 个。"""
        key = key or ""
        visible = min(8, len(key) // 4)
        if len(key) < 24:
            visible = min(visible, 4)
        if visible < 2:
            return "***"
        head = visible // 2 if len(key) >= 24 else 0
        tail = visible - head
        return f"{key[:head]}***{key[-tail:]}"

    def _mask_api_keys(self, keys: list[str]) -> str:
        if not keys:
            return "未配置"
        masked = ", ".join(self._mask_api_key(key) for key in keys)
        if len(keys) == 1:
            return masked
        return f"{masked}（共 {len(keys)} 个）"

    def config_warnings(self) -> list[str]:
        """Unparseable environment values and config-file / log-directory problems seen so far."""
        return list(_ENV_WARNINGS.values()) + list(self._notes.values())

    def get_config_info(self) -> dict:
        """获取配置信息（API Key 和 URL 中的凭据已脱敏）"""
        try:
            api_url = mask_url(self.grok_api_url)
            _ = self.grok_api_key
            api_key_masked = self._mask_api_keys(self.grok_api_keys)
            config_status = "✅ 配置完整"
        except ValueError as e:
            api_url = "未配置"
            api_key_masked = "未配置"
            config_status = f"❌ 配置错误: {str(e)}"

        log_dir = self.log_dir
        info = {
            "GROK_API_URL": api_url,
            "GROK_API_KEY": api_key_masked,
            "GROK_MODEL": self.grok_model,
            "GROK_MODEL_SOURCE": self.grok_model_source,
        }
        if self.grok_model_note:
            info["GROK_MODEL_NOTE"] = self.grok_model_note
        config_file = self.config_file
        info.update({
            "GROK_CONFIG_FILE": str(config_file) if config_file else "不可用",
            "GROK_DEBUG": self.debug_enabled,
            "GROK_LOG_LEVEL": self.log_level,
            "GROK_LOG_DIR": str(log_dir) if log_dir else "不可用（已停用文件日志）",
            "GROK_LOG_RETENTION_DAYS": self.log_retention_days,
            "GROK_SEARCH_STYLE": self.search_style,
            "GROK_MODELS_CACHE_TTL_S": self.models_cache_ttl_s,
            "GROK_MAX_CONCURRENCY": self.max_concurrency,
            "GROK_RETRY_MAX_ATTEMPTS": self.retry_max_attempts,
            "GROK_RETRY_MULTIPLIER": self.retry_multiplier,
            "GROK_RETRY_MAX_WAIT": self.retry_max_wait,
            "GROK_RETRY_BUDGET_S": self.retry_budget_s,
            "GROK_API_MODE": self.api_mode,
            "GROK_REASONING_EFFORT": self.reasoning_effort or "未设置（上游默认）",
            "GROK_SSL_VERIFY": self.ssl_verify_enabled,
            "GROK_KEY_COOLDOWN_S": self.key_cooldown_s,
            "GROK_WEB_SEARCH_TOOL": self.web_search_tool_enabled,
            "GROK_EXTRA_HEADERS": self._masked_extra_headers(),
            "GROK_RETRY_EXTRA_STATUS_CODES": sorted(self.retry_extra_status_codes) or "未设置",
            "GROK_OUTPUT_CLEANUP": self.output_cleanup_enabled,
            "GROK_READ_TIMEOUT_S": self.read_timeout_s,
            "GROK_SEARCH_TIMEOUT_S": self.search_timeout_s,
            "GROK_BREAKER": {
                "threshold": self.breaker_threshold,
                "window_s": self.breaker_window_s,
                "cooldown_s": self.breaker_cooldown_s,
                "max_cooldown_s": self.breaker_max_cooldown_s,
            },
            "GROK_VERIFY_IDS": self.verify_ids,
            "GROK_VERIFY_URLS": self.verify_urls,
            "GROK_VERIFY_TIMEOUT_S": self.verify_timeout_s,
            "GROK_VERIFY_MAILTO": self.verify_mailto or "未设置",
            "GROK_VERIFY_FAKE_IP": self.verify_fake_ip,
            "GROK_VERIFY_DOH_URL": mask_url(self.verify_doh_url),
            "GROK_VERIFY_DETAIL": self.verify_detail,
            "GROK_PLANNING_TOOLS": self.planning_tools_enabled,
            "GROK_TOOL_PREFIX": self.tool_prefix or "未设置",
            "GROK_FETCH_MIN_CHARS": self.fetch_min_chars,
            "GROK_FETCH_MAX_CHARS": self.fetch_max_chars,
            "GROK_FETCH_SNAPSHOT_TTL_S": self.fetch_snapshot_ttl_s,
            "GROK_FETCH_MAX_CHARS_CJK": self.fetch_max_chars_cjk,
            "GROK_FETCH_ARXIV_BUDGET_S": self.fetch_arxiv_budget_s,
            "GROK_FETCH_MAX_AGE_S": self.fetch_max_age_s,
            "GROK_FETCH_PAGE_FIRST": self.fetch_page_first,
            "GROK_FETCH_STRIP_IMAGES": self.fetch_strip_images,
            "GROK_FETCH_DIRECT": self.fetch_direct_enabled,
            "GROK_FETCH_SPECIALISTS": self.fetch_specialists_mode,
            "GROK_FETCH_HEDGE_DELAY": self.fetch_hedge_delay_s,
            "GROK_FETCH_SAVE_RAW": self.fetch_save_raw,
            "GROK_FETCH_LOCAL_FALLBACK": self.fetch_local_fallback,
            "GROK_BACKEND": self.grok_backend,
            "GROK_SEARCH_SOURCE_PROVIDERS": list(self.search_source_providers),
            "MCP_TRANSPORT": self.mcp_transport,
            "GROK_ENABLE_ADMIN_TOOLS": self.enable_admin_tools,
            "GROK_MCP_DISABLED_TOOL_GROUPS": sorted(self.disabled_tool_groups) or "未设置",
            "GROK_MAP_REGEX_TIMEOUT_S": self.map_regex_timeout_s,
            "TAVILY_API_URL": mask_url(self.tavily_api_url),
            "TAVILY_ENABLED": self.tavily_enabled,
            "TAVILY_EXTRACT_TIMEOUT_S": self.tavily_extract_timeout_s,
            "TAVILY_API_KEY": self._mask_api_keys(self.tavily_api_keys),
            "FIRECRAWL_API_URL": mask_url(self.firecrawl_api_url),
            "FIRECRAWL_API_KEY": self._mask_api_keys(self.firecrawl_api_keys),
            "EXA_API_URL": mask_url(self.exa_api_url),
            "EXA_API_KEY": self._mask_api_keys(self.exa_api_keys),
            "TINYFISH_API_URL": mask_url(self.tinyfish_api_url),
            "TINYFISH_API_KEY": self._mask_api_keys(self.tinyfish_api_keys),
            "SEARXNG_BASE_URL": mask_url(self.searxng_base_url) or "未配置",
            "providers": self.provider_status(),
            "key_pools": self.key_pool_status(),
            "config_status": config_status,
        })
        warnings = self.config_warnings()
        if warnings:
            info["config_warnings"] = warnings
        return info

config = Config()
