"""Remote HTTP/SSE transport hardening: loopback checks, Bearer token ASGI auth, and server runner."""
from __future__ import annotations

import hmac
import ipaddress
import json
from typing import Any

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def is_loopback_host(host: str) -> bool:
    raw = (host or "").strip().lower()
    if raw in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(raw.strip("[]")).is_loopback
    except ValueError:
        return False


def validate_remote_security(
    transport: str,
    host: str,
    auth_token: str,
    allow_unauthenticated: bool = False,
) -> None:
    """Require MCP_AUTH_TOKEN before listening on non-loopback HTTP/SSE interfaces."""
    mode = (transport or "stdio").strip().lower()
    if mode == "stdio":
        return
    if not is_loopback_host(host) and not auth_token and not allow_unauthenticated:
        raise ValueError(
            f"Refusing to expose {mode} MCP server on non-loopback host {host!r} without MCP_AUTH_TOKEN "
            "(set MCP_AUTH_TOKEN or GROK_ALLOW_UNAUTHENTICATED_REMOTE=true)."
        )


class BearerAuthMiddleware:
    """ASGI middleware enforcing `Authorization: Bearer <MCP_AUTH_TOKEN>` on HTTP/SSE routes (except /health)."""

    def __init__(self, app: Any, token: str, *, exempt_paths: frozenset[str] = frozenset({"/health"})):
        self.app = app
        self.token = token
        self.exempt_paths = exempt_paths

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if scope.get("path") in self.exempt_paths:
            await self.app(scope, receive, send)
            return
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in (scope.get("headers") or [])
        }
        auth = headers.get("authorization", "")
        prefix = "bearer "
        provided = auth[len(prefix) :].strip() if auth.lower().startswith(prefix) else ""
        if not provided or not hmac.compare_digest(provided, self.token):
            body = json.dumps({"error": "unauthorized", "message": "Valid Bearer token required"}).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"www-authenticate", b"Bearer"),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def build_http_app(mcp_server: Any, transport: str, auth_token: str = ""):
    """Build the Starlette/FastMCP ASGI app with optional Bearer auth middleware."""
    mode = "streamable-http" if transport in ("http", "streamable-http") else transport
    app = mcp_server.http_app(transport=mode)
    if auth_token:
        app = BearerAuthMiddleware(app, auth_token)
    return app


def run_http_server(
    mcp_server: Any,
    transport: str,
    host: str,
    port: int,
    auth_token: str = "",
    allow_unauthenticated: bool = False,
) -> None:
    """Validate security policy and run uvicorn over the configured FastMCP HTTP/SSE ASGI app."""
    import uvicorn

    validate_remote_security(transport, host, auth_token, allow_unauthenticated)
    app = build_http_app(mcp_server, transport, auth_token=auth_token)
    uvicorn.run(app, host=host, port=port, log_level="info")
