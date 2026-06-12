"""Token store: opaque MCP session id -> Workday OAuth tokens, with silent refresh.

The MCP client never sees a raw Workday token. On successful OAuth, the broker
mints an opaque UUID ("mcp token id") and stashes the Workday access token,
refresh token, expiry, and resolved user email under that id. Every tool call
resolves the live access token via :func:`resolve_workday_token`, which silently
refreshes against the Workday token endpoint when the access token is near
expiry.

Stored record shape (a plain dict):
    {
        "access_token": str,
        "refresh_token": str,          # may be absent for public/no-offline clients
        "expires_at": float,           # epoch seconds
        "email": str,                  # resolved user email (may be "")
        "token_type": str,             # usually "Bearer"
    }
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Protocol, runtime_checkable

from workday_mcp_reference import config

logger = logging.getLogger(__name__)

__all__ = [
    "TokenStore",
    "InMemoryTokenStore",
    "RedisTokenStore",
    "WorkdayTokenExpiredError",
    "generate_mcp_token",
    "resolve_workday_token",
]

# Refresh when the access token is within this many seconds of expiring.
_REFRESH_BUFFER_SECONDS = config.REFRESH_BUFFER_SECONDS

# Default retention for a stored record.
_DEFAULT_TTL_SECONDS = config.TOKEN_TTL_SECONDS

# Token-record field names (avoid magic strings).
_ACCESS_TOKEN = "access_token"
_REFRESH_TOKEN = "refresh_token"
_EXPIRES_AT = "expires_at"
_EMAIL = "email"
_TOKEN_TYPE = "token_type"


class WorkdayTokenExpiredError(Exception):
    """Raised when the Workday access token is missing or cannot be refreshed.

    The caller should surface this to the MCP client as a 401 so the OAuth flow
    can re-run.
    """


@runtime_checkable
class TokenStore(Protocol):
    """Pluggable storage for MCP-session -> Workday-token records."""

    def get(self, mcp_token_id: str) -> dict[str, Any] | None: ...

    def set(self, mcp_token_id: str, data: dict[str, Any], ttl: int | None = None) -> None: ...

    def exists(self, mcp_token_id: str) -> bool: ...

    def get_email(self, mcp_token_id: str) -> str | None: ...


def generate_mcp_token() -> str:
    """Opaque, unguessable session id handed to the MCP client."""
    return uuid.uuid4().hex


class InMemoryTokenStore:
    """Process-local store. Tokens are lost on restart; fine for single-process dev."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # id -> (record, hard_expiry_epoch)
        self._records: dict[str, tuple[dict[str, Any], float]] = {}

    def get(self, mcp_token_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._records.get(mcp_token_id)
            if entry is None:
                return None
            record, hard_expiry = entry
            if time.time() >= hard_expiry:
                del self._records[mcp_token_id]
                return None
            return dict(record)

    def set(self, mcp_token_id: str, data: dict[str, Any], ttl: int | None = None) -> None:
        effective_ttl = ttl if ttl is not None else _DEFAULT_TTL_SECONDS
        with self._lock:
            self._records[mcp_token_id] = (dict(data), time.time() + effective_ttl)

    def exists(self, mcp_token_id: str) -> bool:
        return self.get(mcp_token_id) is not None

    def get_email(self, mcp_token_id: str) -> str | None:
        record = self.get(mcp_token_id)
        if record is None:
            return None
        return record.get(_EMAIL) or None


class RedisTokenStore:
    """Redis-backed store for multi-process / multi-host deployments.

    Records are JSON-serialized. Construct with a connection URL (typically
    ``config.REDIS_URL``). The ``redis`` package is imported lazily so the rest
    of the server runs without it installed.
    """

    _KEY_PREFIX = "workday_mcp:token:"

    def __init__(self, redis_url: str) -> None:
        try:
            import redis  # lazy import; optional dependency
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise RuntimeError(
                "RedisTokenStore requires the 'redis' package. "
                "Install with: pip install 'workday-mcp-reference[redis]'"
            ) from exc
        self._client = redis.Redis.from_url(redis_url, decode_responses=True)

    def _key(self, mcp_token_id: str) -> str:
        return f"{self._KEY_PREFIX}{mcp_token_id}"

    def get(self, mcp_token_id: str) -> dict[str, Any] | None:
        import json

        raw = self._client.get(self._key(mcp_token_id))
        if raw is None:
            return None
        return json.loads(raw)

    def set(self, mcp_token_id: str, data: dict[str, Any], ttl: int | None = None) -> None:
        import json

        effective_ttl = ttl if ttl is not None else _DEFAULT_TTL_SECONDS
        self._client.set(self._key(mcp_token_id), json.dumps(data), ex=effective_ttl)

    def exists(self, mcp_token_id: str) -> bool:
        return bool(self._client.exists(self._key(mcp_token_id)))

    def get_email(self, mcp_token_id: str) -> str | None:
        record = self.get(mcp_token_id)
        if record is None:
            return None
        return record.get(_EMAIL) or None


def build_default_token_store() -> TokenStore:
    """Redis when ``REDIS_URL`` is set, else in-memory."""
    if config.REDIS_URL:
        try:
            return RedisTokenStore(config.REDIS_URL)
        except RuntimeError:
            logger.warning(
                "REDIS_URL set but redis unavailable; falling back to in-memory store"
            )
    return InMemoryTokenStore()


def _needs_refresh(record: dict[str, Any]) -> bool:
    expires_at = float(record.get(_EXPIRES_AT, 0.0))
    return time.time() >= (expires_at - _REFRESH_BUFFER_SECONDS)


def _build_refresh_form(refresh_token: str) -> dict[str, str]:
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": config.WORKDAY_CLIENT_ID,
    }
    if config.WORKDAY_CLIENT_SECRET:
        form["client_secret"] = config.WORKDAY_CLIENT_SECRET
    return form


def _merge_refreshed_record(
    old_record: dict[str, Any], token_response: dict[str, Any]
) -> dict[str, Any]:
    """Build the new stored record, preserving email and the old refresh token
    when the provider does not rotate it."""
    expires_in = float(token_response.get("expires_in", 3600))
    rotated_refresh = token_response.get(_REFRESH_TOKEN)
    return {
        _ACCESS_TOKEN: token_response[_ACCESS_TOKEN],
        # Fall back to the prior refresh token if the provider did not rotate it.
        _REFRESH_TOKEN: rotated_refresh or old_record.get(_REFRESH_TOKEN, ""),
        _EXPIRES_AT: time.time() + expires_in,
        _EMAIL: old_record.get(_EMAIL, ""),
        _TOKEN_TYPE: token_response.get(_TOKEN_TYPE, old_record.get(_TOKEN_TYPE, "Bearer")),
    }


def resolve_workday_token(
    store: TokenStore,
    mcp_token_id: str,
    http_post_callable: Any,
) -> str:
    """Return a live Workday access token for ``mcp_token_id``, refreshing silently.

    ``http_post_callable`` is a callable ``(url, data) -> response`` where
    ``response`` exposes ``status_code`` and ``json()`` (e.g. a bound
    ``requests.Session.post`` with ``data=`` form encoding). Injecting it keeps
    this module free of a hard HTTP dependency and trivially testable.

    Raises :class:`WorkdayTokenExpiredError` when no usable token exists and no
    refresh is possible.
    """
    record = store.get(mcp_token_id)
    if record is None:
        raise WorkdayTokenExpiredError("no session for token id")

    access_token = record.get(_ACCESS_TOKEN)
    if not access_token:
        raise WorkdayTokenExpiredError("session has no access token")

    if not _needs_refresh(record):
        return str(access_token)

    refresh_token = record.get(_REFRESH_TOKEN)
    if not refresh_token:
        # Access token is expiring and there is nothing to refresh with.
        raise WorkdayTokenExpiredError("access token expired and no refresh token available")

    response = http_post_callable(config.WORKDAY_TOKEN_URL, _build_refresh_form(refresh_token))
    if getattr(response, "status_code", 500) != 200:
        logger.warning("token refresh failed: status=%s", getattr(response, "status_code", "?"))
        raise WorkdayTokenExpiredError("refresh request rejected by token endpoint")

    token_response = response.json()
    if _ACCESS_TOKEN not in token_response:
        raise WorkdayTokenExpiredError("refresh response missing access_token")

    new_record = _merge_refreshed_record(record, token_response)
    store.set(mcp_token_id, new_record)
    logger.info("refreshed workday access token for session")
    return str(new_record[_ACCESS_TOKEN])
