"""Authentication: opaque MCP session tokens + Workday OAuth broker.

    - token_store: pluggable store mapping an opaque MCP token id -> Workday
      tokens, with silent refresh.
    - oauth: the OAuth authorization-code broker (authorize redirect, callback
      exchange, discovery metadata, dynamic registration).
"""

from __future__ import annotations

__all__: list[str] = []
