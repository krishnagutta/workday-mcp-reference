"""OAuth 2.0 authorization-code broker for Workday.

Flow (confidential client shown; PKCE public-client is a documented alternative):

    1. MCP client hits a protected tool with no/invalid bearer -> server returns
       401 + WWW-Authenticate pointing at the protected-resource metadata
       (RFC 9728).
    2. Client discovers the authorization server (RFC 8414) and (optionally)
       dynamically registers (RFC 7591).
    3. Client opens /authorize -> :func:`build_authorize_redirect` 302s the user
       to Workday's authorize endpoint with ``offline_access`` so a refresh token
       is issued.
    4. Workday redirects back to /callback with ``code`` -> :func:`handle_callback`
       exchanges it for tokens at the token endpoint, resolves the user email,
       stores everything under an opaque UUID, and returns that UUID. The MCP
       client uses the UUID as its bearer for subsequent tool calls.

These functions are framework-light: they take/return plain data plus an HTTP
POST callable, so they slot into any ASGI/WSGI layer. ``server.py`` wires them to
Starlette routes.

PKCE ALTERNATIVE
----------------
For a public client (no secret), generate a ``code_verifier`` / ``code_challenge``
pair, send ``code_challenge`` + ``code_challenge_method=S256`` on /authorize, and
send ``code_verifier`` (no ``client_secret``) on the token exchange. The store +
refresh semantics are otherwise identical.
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import time
import urllib.parse
from typing import Any

from workday_mcp_reference import config
from workday_mcp_reference.auth.token_store import (
    TokenStore,
    generate_mcp_token,
)

logger = logging.getLogger(__name__)

__all__ = [
    "build_authorize_redirect",
    "handle_callback",
    "public_base_url",
    "protected_resource_metadata",
    "authorization_server_metadata",
    "register_client",
]

# OAuth scopes. ``offline_access`` is required to receive a refresh token.
_SCOPES = "openid profile email offline_access"

# Forwarded headers honored when PUBLIC_BASE_URL is not set.
_FWD_PROTO = "x-forwarded-proto"
_FWD_HOST = "x-forwarded-host"
_HOST = "host"

# Field names.
_ACCESS_TOKEN = "access_token"
_REFRESH_TOKEN = "refresh_token"
_ID_TOKEN = "id_token"
_EXPIRES_IN = "expires_in"
_EMAIL = "email"
_TOKEN_TYPE = "token_type"

# In-process state -> nonce cache (CSRF protection for the auth code flow).
# Keyed by the opaque ``state`` value; value is the issue time.
_state_cache: dict[str, float] = {}
_STATE_TTL_SECONDS = 600


# ---------------------------------------------------------------------------
# Public base URL resolution
# ---------------------------------------------------------------------------


def public_base_url(headers: dict[str, str]) -> str:
    """Resolve this server's externally reachable base URL.

    ``PUBLIC_BASE_URL`` (when set) always wins. Otherwise derive from
    X-Forwarded-Proto / X-Forwarded-Host (falling back to Host), so the value is
    correct behind a TLS-terminating proxy.
    """
    if config.PUBLIC_BASE_URL:
        return config.PUBLIC_BASE_URL
    lowered = {key.lower(): value for key, value in headers.items()}
    proto = lowered.get(_FWD_PROTO, "https")
    host = lowered.get(_FWD_HOST) or lowered.get(_HOST, "localhost")
    return f"{proto}://{host}".rstrip("/")


# ---------------------------------------------------------------------------
# /authorize
# ---------------------------------------------------------------------------


def build_authorize_redirect() -> str:
    """Build the Workday authorize URL the user's browser is redirected to."""
    state = secrets.token_urlsafe(24)
    _state_cache[state] = time.time()
    _prune_state_cache()
    params = {
        "client_id": config.WORKDAY_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": config.WORKDAY_REDIRECT_URI,
        "scope": _SCOPES,
        "state": state,
    }
    return f"{config.WORKDAY_AUTH_URL}?{urllib.parse.urlencode(params)}"


def _prune_state_cache() -> None:
    now = time.time()
    expired = [s for s, issued in _state_cache.items() if now - issued > _STATE_TTL_SECONDS]
    for state in expired:
        _state_cache.pop(state, None)


def _consume_state(state: str | None) -> bool:
    if not state:
        return False
    issued = _state_cache.pop(state, None)
    if issued is None:
        return False
    return (time.time() - issued) <= _STATE_TTL_SECONDS


# ---------------------------------------------------------------------------
# /callback
# ---------------------------------------------------------------------------


def handle_callback(
    code: str,
    http_post_callable: Any,
    http_get_callable: Any,
    state: str | None = None,
) -> str:
    """Exchange ``code`` for tokens, store them, and return the opaque MCP token id.

    ``http_post_callable(url, data) -> response`` and
    ``http_get_callable(url, headers) -> response`` are injected so this module
    stays HTTP-library-agnostic and testable. Responses expose ``status_code``
    and ``json()``.
    """
    if state is not None and not _consume_state(state):
        raise ValueError("invalid or expired oauth state")

    token_response = _exchange_code(code, http_post_callable)
    email = _resolve_email(token_response, http_get_callable)

    record = {
        _ACCESS_TOKEN: token_response[_ACCESS_TOKEN],
        _REFRESH_TOKEN: token_response.get(_REFRESH_TOKEN, ""),
        "expires_at": time.time() + float(token_response.get(_EXPIRES_IN, 3600)),
        _EMAIL: email,
        _TOKEN_TYPE: token_response.get(_TOKEN_TYPE, "Bearer"),
    }

    mcp_token_id = generate_mcp_token()
    _store().set(mcp_token_id, record)
    logger.info("stored workday tokens under new mcp session (email_present=%s)", bool(email))
    return mcp_token_id


def _exchange_code(code: str, http_post_callable: Any) -> dict[str, Any]:
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": config.WORKDAY_REDIRECT_URI,
        "client_id": config.WORKDAY_CLIENT_ID,
    }
    if config.WORKDAY_CLIENT_SECRET:
        form["client_secret"] = config.WORKDAY_CLIENT_SECRET

    response = http_post_callable(config.WORKDAY_TOKEN_URL, form)
    if getattr(response, "status_code", 500) != 200:
        raise ValueError(f"token exchange failed: status={getattr(response, 'status_code', '?')}")
    token_response = response.json()
    if _ACCESS_TOKEN not in token_response:
        raise ValueError("token response missing access_token")
    return token_response


def _resolve_email(token_response: dict[str, Any], http_get_callable: Any) -> str:
    """Resolve user email: id_token claim -> /workers/me -> userinfo fallback."""
    email = _email_from_id_token(token_response.get(_ID_TOKEN))
    if email:
        return email

    access_token = token_response[_ACCESS_TOKEN]
    auth_headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}

    email = _email_from_workers_me(http_get_callable, auth_headers)
    if email:
        return email

    return _email_from_userinfo(http_get_callable, auth_headers)


def _email_from_id_token(id_token: str | None) -> str:
    if not id_token:
        return ""
    try:
        payload_segment = id_token.split(".")[1]
        padded = payload_segment + "=" * (-len(payload_segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, IndexError, json.JSONDecodeError):
        return ""
    value = claims.get(_EMAIL) or claims.get("preferred_username") or ""
    return str(value)


def _email_from_workers_me(http_get_callable: Any, headers: dict[str, str]) -> str:
    url = f"{config.BASE}/workers/me"
    try:
        response = http_get_callable(url, headers)
    except Exception:  # noqa: BLE001 - email resolution is best-effort
        return ""
    if getattr(response, "status_code", 500) != 200:
        return ""
    data = response.json()
    primary = data.get("primaryWorkEmail") or data.get("email") or ""
    return str(primary)


def _email_from_userinfo(http_get_callable: Any, headers: dict[str, str]) -> str:
    url = f"{config.WORKDAY_BASE_URL}/ccx/oauth2/{config.WORKDAY_TENANT_ID}/userinfo"
    try:
        response = http_get_callable(url, headers)
    except Exception:  # noqa: BLE001 - best-effort
        return ""
    if getattr(response, "status_code", 500) != 200:
        return ""
    return str(response.json().get(_EMAIL, ""))


# ---------------------------------------------------------------------------
# Discovery metadata (RFC 8414 / RFC 9728) + dynamic registration (RFC 7591)
# ---------------------------------------------------------------------------


def protected_resource_metadata(base_url: str) -> dict[str, Any]:
    """RFC 9728 protected-resource metadata.

    Served at ``/.well-known/oauth-protected-resource``; points the MCP client at
    this server as the authorization server.
    """
    return {
        "resource": base_url,
        "authorization_servers": [base_url],
        "bearer_methods_supported": ["header"],
        "scopes_supported": _SCOPES.split(),
    }


def authorization_server_metadata(base_url: str) -> dict[str, Any]:
    """RFC 8414 authorization-server metadata.

    Served at ``/.well-known/oauth-authorization-server``. Endpoints point at
    THIS server, which proxies the user to Workday and brokers the exchange.
    """
    return {
        "issuer": base_url,
        "authorization_endpoint": f"{base_url}/authorize",
        "token_endpoint": f"{base_url}/token",
        "registration_endpoint": f"{base_url}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": _SCOPES.split(),
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
    }


def register_client(request_body: dict[str, Any], base_url: str) -> dict[str, Any]:
    """RFC 7591 dynamic client registration (minimal).

    The reference server uses a single pre-registered Workday client, so this
    echoes back a static client id and the requested redirect URIs. A production
    broker would persist per-client records.
    """
    redirect_uris = request_body.get("redirect_uris", [])
    return {
        "client_id": config.WORKDAY_CLIENT_ID or "workday-mcp-reference",
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "client_id_issued_at": int(time.time()),
    }


# ---------------------------------------------------------------------------
# Store wiring
# ---------------------------------------------------------------------------

_STORE: TokenStore | None = None


def set_store(store: TokenStore) -> None:
    global _STORE
    _STORE = store


def _store() -> TokenStore:
    if _STORE is None:
        raise RuntimeError("token store not configured; call auth.oauth.set_store() at startup")
    return _STORE
