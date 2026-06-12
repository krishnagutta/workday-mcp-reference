"""MCP server entrypoint: FastMCP + streamable-http + OAuth Bearer gate.

HOW THE PIECES FIT TOGETHER
---------------------------
::

    MCP client ──bearer: <opaque-uuid>──▶  BearerGate (ASGI middleware)
                                              │  validates uuid against TokenStore
                                              │  binds it into a ContextVar
                                              ▼
                                          /mcp  (FastMCP streamable-http mount)
                                              │  a @mcp.tool() runs
                                              ▼
                                          tools.get_client()
                                              │  ContextVar → TokenStore →
                                              │  resolve_workday_token() (silent refresh)
                                              ▼
                                          WorkdayClient → Workday APIs

    No valid bearer? BearerGate returns 401 + WWW-Authenticate pointing at
    /.well-known/oauth-protected-resource, which kicks off OAuth discovery:

        /.well-known/oauth-protected-resource   (RFC 9728)
        /.well-known/oauth-authorization-server (RFC 8414)
        /authorize  → 302 to Workday  (oauth.build_authorize_redirect)
        /callback   → exchange code, mint opaque uuid (oauth.handle_callback)
        /register   → dynamic client registration (RFC 7591)

The opaque uuid the client receives from /callback is what it sends as the
bearer on every subsequent /mcp request.

NOTE ON SYNC TOOLS
------------------
Tool functions are sync. Depending on the installed ``mcp`` SDK version, a sync
tool may run inline on the event loop or in a worker thread. The Bearer gate
binds the request token into a ContextVar *before* the mount handler runs, so
the binding is visible either way (anyio copies the context into worker threads).
Blocking ``requests`` calls inside tools are acceptable under the threaded model;
keep tool work short regardless.
"""

from __future__ import annotations

import logging
import os

import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from workday_mcp_reference import config, tools
from workday_mcp_reference.auth import oauth
from workday_mcp_reference.auth.token_store import (
    TokenStore,
    WorkdayTokenExpiredError,
    build_default_token_store,
)

logger = logging.getLogger(__name__)

SERVER_NAME = "workday-mcp-reference"
MCP_MOUNT_PATH = "/mcp"
HEALTHCHECK_PATH = "/healthcheck"

# Paths the Bearer gate must let through unauthenticated (OAuth + discovery).
_PUBLIC_PATH_PREFIXES = (
    HEALTHCHECK_PATH,
    "/authorize",
    "/callback",
    "/token",
    "/register",
    "/.well-known/",
)

_BEARER_PREFIX = "Bearer "

# Param names safe to record in audit logs (no values, names only beyond these).
_AUDIT_SAFE_PARAMS = frozenset({"action", "offset", "limit", "format"})


# ---------------------------------------------------------------------------
# Tracing setup (optional)
# ---------------------------------------------------------------------------


def _setup_tracing() -> None:
    if not config.OTEL_EXPORTER_OTLP_ENDPOINT:
        return
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        logger.warning(
            "OTEL endpoint set but opentelemetry packages missing; tracing disabled. "
            "Install with: pip install 'workday-mcp-reference[otel]'"
        )
        return
    provider = TracerProvider(resource=Resource.create({"service.name": SERVER_NAME}))
    exporter = OTLPSpanExporter(endpoint=f"{config.OTEL_EXPORTER_OTLP_ENDPOINT}/v1/traces")
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    logger.info("opentelemetry tracing enabled -> %s", config.OTEL_EXPORTER_OTLP_ENDPOINT)


# ---------------------------------------------------------------------------
# Shared HTTP callables for the OAuth broker (injected so auth stays testable)
# ---------------------------------------------------------------------------


def _oauth_post(url: str, data: dict[str, str]) -> requests.Response:
    return requests.post(url, data=data, timeout=30)


def _oauth_get(url: str, headers: dict[str, str]) -> requests.Response:
    return requests.get(url, headers=headers, timeout=30)


# ---------------------------------------------------------------------------
# Bearer gate (ASGI middleware around the whole app)
# ---------------------------------------------------------------------------


class BearerGate:
    """Authenticate ``/mcp`` requests against the opaque-token store.

    Public paths (OAuth + discovery + health) pass through untouched. For the
    MCP mount, a valid opaque bearer is required; on success the token is bound
    into the tools ContextVar for the lifetime of the request.
    """

    def __init__(self, app: ASGIApp, store: TokenStore) -> None:
        self._app = app
        self._store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        if self._is_public(path):
            await self._app(scope, receive, send)
            return

        token_id = self._extract_bearer(scope)
        if not token_id or not self._store.exists(token_id):
            await self._send_401(scope, send)
            return

        ctx_token = tools.bind_request(token_id)
        try:
            await self._app(scope, receive, send)
        finally:
            tools.clear_request(ctx_token)

    @staticmethod
    def _is_public(path: str) -> bool:
        return any(path.startswith(prefix) for prefix in _PUBLIC_PATH_PREFIXES)

    @staticmethod
    def _extract_bearer(scope: Scope) -> str | None:
        for raw_name, raw_value in scope.get("headers", []):
            if raw_name == b"authorization":
                value = raw_value.decode("latin-1")
                if value.startswith(_BEARER_PREFIX):
                    return value[len(_BEARER_PREFIX) :].strip()
        return None

    async def _send_401(self, scope: Scope, send: Send) -> None:
        base_url = oauth.public_base_url(_headers_dict(scope))
        resource_metadata = f"{base_url}/.well-known/oauth-protected-resource"
        www_authenticate = (
            f'Bearer realm="{SERVER_NAME}", '
            f'resource_metadata="{resource_metadata}"'
        )
        response = JSONResponse(
            {"error": "invalid_token", "error_description": "missing or unknown bearer token"},
            status_code=401,
            headers={"WWW-Authenticate": www_authenticate},
        )
        await response(scope, _empty_receive, send)


async def _empty_receive() -> dict[str, object]:
    # Starlette Response.__call__ takes a `receive` callable; the gate sends a
    # response without reading the request body, so this is never awaited for
    # data — it just satisfies the ASGI signature.
    return {"type": "http.request", "body": b"", "more_body": False}


def _headers_dict(scope: Scope) -> dict[str, str]:
    return {
        name.decode("latin-1"): value.decode("latin-1")
        for name, value in scope.get("headers", [])
    }


# ---------------------------------------------------------------------------
# Tool gating + audit logging (wrap each registered tool)
# ---------------------------------------------------------------------------


def _apply_tool_gating(mcp: FastMCP) -> None:
    """Drop tools not in ENABLED_TOOLS and wrap survivors with audit logging.

    Gating is enforced by removing disabled tools from the ToolManager so they
    never appear in ``list_tools``.
    """
    manager = mcp._tool_manager  # documented attribute used by FastMCP internals
    tools_map = manager._tools
    for name in list(tools_map.keys()):
        if not config.is_tool_enabled(name):
            del tools_map[name]
            logger.info("tool disabled by ENABLED_TOOLS allowlist: %s", name)
            continue
        _wrap_with_audit(tools_map[name])


def _wrap_with_audit(tool: object) -> None:
    """Wrap a tool's ``fn`` to log the call with only whitelisted param NAMES."""
    original_fn = getattr(tool, "fn", None)
    if original_fn is None:
        return
    tool_name = getattr(tool, "name", "<tool>")

    def audited(*args: object, **kwargs: object) -> object:
        safe_names = sorted(k for k in kwargs if k in _AUDIT_SAFE_PARAMS)
        logger.info("tool_invoked name=%s params=%s", tool_name, safe_names)
        return original_fn(*args, **kwargs)

    # Preserve signature metadata FastMCP already derived; only swap the callable.
    setattr(tool, "fn", audited)


# ---------------------------------------------------------------------------
# OAuth + health routes
# ---------------------------------------------------------------------------


def _register_routes(mcp: FastMCP) -> None:
    @mcp.custom_route(HEALTHCHECK_PATH, methods=["GET"])
    async def healthcheck(_: Request) -> Response:
        return JSONResponse({"status": "ok", "service": SERVER_NAME})

    @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
    async def protected_resource(request: Request) -> Response:
        base_url = oauth.public_base_url(dict(request.headers))
        return JSONResponse(oauth.protected_resource_metadata(base_url))

    @mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
    async def authorization_server(request: Request) -> Response:
        base_url = oauth.public_base_url(dict(request.headers))
        return JSONResponse(oauth.authorization_server_metadata(base_url))

    @mcp.custom_route("/register", methods=["POST"])
    async def register(request: Request) -> Response:
        body = await request.json()
        base_url = oauth.public_base_url(dict(request.headers))
        return JSONResponse(oauth.register_client(body, base_url), status_code=201)

    @mcp.custom_route("/authorize", methods=["GET"])
    async def authorize(_: Request) -> Response:
        return RedirectResponse(oauth.build_authorize_redirect(), status_code=302)

    @mcp.custom_route("/callback", methods=["GET"])
    async def callback(request: Request) -> Response:
        code = request.query_params.get("code")
        state = request.query_params.get("state")
        if not code:
            return JSONResponse({"error": "missing code"}, status_code=400)
        try:
            mcp_token_id = oauth.handle_callback(code, _oauth_post, _oauth_get, state=state)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        # Hand the opaque token back to the user/client.
        return JSONResponse(
            {
                "access_token": mcp_token_id,
                "token_type": "Bearer",
                "message": "Use this access_token as the Bearer for /mcp requests.",
            }
        )


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


def build_app() -> ASGIApp:
    """Construct the fully wired ASGI app (FastMCP + gate + routes)."""
    store = build_default_token_store()
    tools.set_token_store(store)
    oauth.set_store(store)

    mcp = FastMCP(
        SERVER_NAME,
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        streamable_http_path=MCP_MOUNT_PATH,
    )

    tools.register_all(mcp)
    _apply_tool_gating(mcp)
    _register_routes(mcp)

    app = mcp.streamable_http_app()
    return BearerGate(app, store)


def main() -> None:
    load_dotenv()
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    _setup_tracing()

    import uvicorn

    app = build_app()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    logger.info("starting %s on %s:%s (mount %s)", SERVER_NAME, host, port, MCP_MOUNT_PATH)
    uvicorn.run(app, host=host, port=port, log_level=os.environ.get("LOG_LEVEL", "info").lower())


# Make WorkdayTokenExpiredError importable from server for callers that catch it.
__all__ = ["main", "build_app", "BearerGate", "WorkdayTokenExpiredError"]


if __name__ == "__main__":
    main()
