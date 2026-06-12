"""Tool registration + shared helpers every tool module imports.

A FastMCP tool is a plain sync function. It needs three things this module
provides:

    1. ``get_client()`` — a :class:`WorkdayClient` bound to the *current request's*
       Workday access token (silently refreshed). The opaque MCP bearer for the
       in-flight request is published by the server's Bearer gate into a
       ContextVar; this helper reads it, resolves the live Workday token via the
       token store, and constructs the client.
    2. ``resolve_me_wid(client)`` — the caller's worker WID, fetched once from
       ``/workers/me`` and cached per request.
    3. ``register_all(mcp)`` — imports each tool module and calls its
       ``register(mcp)``.

CONTRACT FOR TOOL AUTHORS
-------------------------
Every tool module exposes ``def register(mcp: FastMCP) -> None`` and, inside it,
defines ``@mcp.tool()`` functions that call ``get_client()`` / ``resolve_me_wid``.
Do not read tokens or construct ``WorkdayClient`` any other way.
"""

from __future__ import annotations

import contextvars
import logging
from typing import Any

import requests

from workday_mcp_reference import config
from workday_mcp_reference.auth import token_store as _token_store_mod
from workday_mcp_reference.auth.token_store import (
    TokenStore,
    WorkdayTokenExpiredError,
    resolve_workday_token,
)
from workday_mcp_reference.workday.client import WorkdayClient

logger = logging.getLogger(__name__)

__all__ = [
    "register_all",
    "get_client",
    "resolve_me_wid",
    "set_token_store",
    "current_mcp_token",
    "bind_request",
    "clear_request",
]

# -- per-request context ----------------------------------------------------

# The opaque MCP bearer for the in-flight request, published by the server gate.
_current_token: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_mcp_token", default=None
)
# Per-request cache of the caller's worker WID.
_current_me_wid: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_me_wid", default=None
)

# The configured token store (set once at startup by the server).
_token_store: TokenStore | None = None


def set_token_store(store: TokenStore) -> None:
    global _token_store
    _token_store = store


def bind_request(mcp_token_id: str) -> contextvars.Token[str | None]:
    """Publish the request's opaque MCP token; returns a reset handle."""
    _current_me_wid.set(None)
    return _current_token.set(mcp_token_id)


def clear_request(token: contextvars.Token[str | None]) -> None:
    _current_token.reset(token)
    _current_me_wid.set(None)


def current_mcp_token() -> str:
    token = _current_token.get()
    if not token:
        raise WorkdayTokenExpiredError("no bearer token bound to this request")
    return token


# -- HTTP callable used for silent token refresh ----------------------------


def _refresh_post(url: str, data: dict[str, str]) -> requests.Response:
    """Form-encoded POST to the token endpoint (used by silent refresh)."""
    return requests.post(url, data=data, timeout=30)


# -- public helpers tool modules use ----------------------------------------


def get_client() -> WorkdayClient:
    """Build a :class:`WorkdayClient` for the current request.

    Resolves the opaque MCP token -> live Workday access token (refreshing
    silently when near expiry). Raises :class:`WorkdayTokenExpiredError` if the
    session is unknown or unrefreshable — the server gate turns that into a 401.
    """
    if _token_store is None:
        raise RuntimeError("token store not configured; call tools.set_token_store() at startup")
    mcp_token_id = current_mcp_token()
    access_token = resolve_workday_token(_token_store, mcp_token_id, _refresh_post)
    requester = _token_store.get_email(mcp_token_id)
    return WorkdayClient(token=access_token, requester=requester)


def resolve_me_wid(client: WorkdayClient) -> str:
    """Caller's worker WID from ``/workers/me``, cached for the request.

    Returns "" if the id cannot be resolved (the caller should surface a
    friendly error rather than proceed).
    """
    cached = _current_me_wid.get()
    if cached:
        return cached
    envelope = client.get("/workers/me", base=config.BASE)
    if not envelope.get("ok"):
        return ""
    wid = _extract_wid(envelope.get("data", {}))
    if wid:
        _current_me_wid.set(wid)
    return wid


def _extract_wid(data: dict[str, Any]) -> str:
    """Pull the worker WID from a /workers/me payload.

    Workday returns the worker resource id under ``id`` (a WID). Some shapes nest
    it under ``descriptor``/``href``; we only need the id here.
    """
    wid = data.get("id")
    if isinstance(wid, str) and wid:
        return wid
    return ""


# -- registration -----------------------------------------------------------


def register_all(mcp: Any) -> None:
    """Import each tool module and call its ``register(mcp)``.

    Add new tool modules to ``_TOOL_MODULES``. Import is deferred so a broken
    optional module cannot break server startup wholesale (it logs and skips).
    """
    # Ensure the tools layer shares the same store the auth layer built.
    if _token_store is None and _token_store_mod is not None:
        # Lazily fall back to a default store if the server did not set one.
        set_token_store(_token_store_mod.build_default_token_store())

    for module_name in _TOOL_MODULES:
        try:
            module = __import__(
                f"workday_mcp_reference.tools.{module_name}", fromlist=["register"]
            )
            module.register(mcp)
            logger.info("registered tool module: %s", module_name)
        except Exception as exc:  # noqa: BLE001 - one bad module must not abort startup
            logger.exception("failed to register tool module %s: %s", module_name, exc)


# Tool modules to load. The reference ships the exemplar; add yours here.
_TOOL_MODULES: tuple[str, ...] = (
    "me",
    "pay",
    "benefits",
    "time",
    "org",
    "inbox",
    "admin",
    "headcount",
)
