"""Local xAI `grok` CLI backend with recursion protection and streaming JSON parsing."""
from __future__ import annotations

import asyncio
import json
import os
import shutil

from ..config import config
from ..errors import redact
from .grok import GrokResponse, GrokUpstreamError


def is_cli_available() -> bool:
    """True when `grok` CLI exists on PATH and we are not already inside a CLI-invoked child server."""
    if os.environ.get("GROK_SEARCH_NESTED") == "1":
        return False
    return bool(shutil.which(config.grok_cli_path))


def _collect_sources(obj: dict, annotations: list[dict], seen: set[str]) -> None:
    raw_sources = (
        obj.get("sources")
        or (obj.get("rawOutput") or {}).get("sources")
        or ((obj.get("tool_call_update") or {}).get("rawOutput") or {}).get("sources")
    )
    if not isinstance(raw_sources, list):
        return
    for src in raw_sources:
        if isinstance(src, str):
            url, title = src.strip(), ""
        elif isinstance(src, dict):
            url = (src.get("url") or src.get("link") or "").strip()
            title = (src.get("title") or "").strip()
        else:
            continue
        if url.startswith(("http://", "https://")) and url not in seen:
            seen.add(url)
            annotations.append({"type": "url_citation", "url": url, **({"title": title} if title else {})})


def parse_cli_ndjson(lines: list[str]) -> GrokResponse:
    """Parse streaming-json NDJSON output produced by `grok -p ... --output-format streaming-json`."""
    parts: list[str] = []
    annotations: list[dict] = []
    seen_urls: set[str] = set()
    plain_lines: list[str] = []
    saw_json = False

    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            if not saw_json:
                plain_lines.append(line)
            continue
        saw_json = True
        if not isinstance(event, dict):
            continue
        if event.get("error"):
            err = event["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise GrokUpstreamError(f"grok CLI error: {redact(msg, 300)}", error_type="upstream_error", retryable=False)
        _collect_sources(event, annotations, seen_urls)
        for key in ("delta", "text", "content", "message", "result"):
            val = event.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
                break
            if isinstance(val, dict):
                _collect_sources(val, annotations, seen_urls)
                inner = val.get("content") or val.get("text")
                if isinstance(inner, str) and inner:
                    parts.append(inner)
                    break

    content = "".join(parts).strip() if parts else "\n".join(plain_lines).strip()
    return GrokResponse(content=content, annotations=annotations, done_seen=bool(content))


async def cli_search_with_sources(query: str, platform: str = "", instructions: str = "") -> GrokResponse:
    """Execute a live web search via local `grok` CLI."""
    if os.environ.get("GROK_SEARCH_NESTED") == "1":
        raise GrokUpstreamError("recursive grok CLI invocation blocked", error_type="config", retryable=False)
    exe = shutil.which(config.grok_cli_path)
    if not exe:
        raise GrokUpstreamError(
            f"grok CLI executable not found: {config.grok_cli_path!r}",
            error_type="not_configured",
            retryable=False,
        )

    prompt = (query or "").strip()
    if platform:
        prompt += f"\nFocus on platform: {platform}"
    if instructions and instructions.strip():
        prompt += f"\nInstructions: {instructions.strip()}"

    env = dict(os.environ)
    env["GROK_SEARCH_NESTED"] = "1"
    proc = await asyncio.create_subprocess_exec(
        exe,
        "-p",
        prompt,
        "--output-format",
        "streaming-json",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=config.grok_cli_timeout_s)
    except asyncio.TimeoutError as e:
        proc.kill()
        await proc.wait()
        raise GrokUpstreamError(
            f"grok CLI timed out after {config.grok_cli_timeout_s:.0f}s",
            error_type="timeout",
            retryable=False,
        ) from e

    if proc.returncode != 0:
        err = redact((stderr_b or b"").decode("utf-8", "replace"), 300)
        raise GrokUpstreamError(
            f"grok CLI exited {proc.returncode}: {err or 'no stderr'}",
            error_type="upstream_error",
            retryable=False,
        )

    lines = (stdout_b or b"").decode("utf-8", "replace").splitlines()
    result = parse_cli_ndjson(lines)
    if not result.content:
        raise GrokUpstreamError("grok CLI returned empty content", error_type="empty_response", retryable=False)
    return result
