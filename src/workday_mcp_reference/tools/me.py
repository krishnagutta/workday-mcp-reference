"""Exemplar tool module: ``workday_me`` (the caller's own data).

This is the gold-standard pattern other tool modules should copy:

    - get a client via ``tools.get_client()`` (never touch tokens directly)
    - resolve the caller's WID via ``tools.resolve_me_wid(client)``
    - call REST (``client.get``) and/or SOAP (``client.soap_get_workers``)
    - unwrap the uniform envelope; format the success path with a domain
      formatter and the failure path with ``result_to_text``
    - keep the public tool function thin; dispatch to private ``_me_*`` helpers
    - expose ``register(mcp)``

A single tool with an ``action`` Literal keeps the MCP tool list small and the
dispatch explicit.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from workday_mcp_reference import config
from workday_mcp_reference.tools import get_client, resolve_me_wid
from workday_mcp_reference.workday import parsers
from workday_mcp_reference.workday.client import WorkdayClient
from workday_mcp_reference.workday.formatters import (
    format_employment,
    result_to_text,
)

logger = logging.getLogger(__name__)

__all__ = ["register"]

MeAction = Literal["profile", "employment", "job_profile", "history", "summary"]

# SOAP response groups used by the employment/summary actions.
_EMPLOYMENT_GROUPS = ["Employment_Information"]

# History paging.
_HISTORY_LIMIT = 50

_NO_CALLER = "Could not resolve your worker record from /workers/me."


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    def workday_me(action: MeAction, offset: int = 0) -> str:
        """Return information about the calling worker.

        action:
            profile      - core profile (name, email, location) via REST
            employment   - position, manager, tenure via SOAP Get_Workers
            job_profile  - profile with the job profile expanded (REST)
            history      - recent worker history events (REST, paged by offset)
            summary      - composite of profile + employment
        offset: paging offset for the 'history' action (ignored otherwise).
        """
        client = get_client()
        dispatch = {
            "profile": lambda: _me_profile(client),
            "job_profile": lambda: _me_job_profile(client),
            "employment": lambda: _me_employment(client),
            "history": lambda: _me_history(client, offset),
            "summary": lambda: _me_summary(client),
        }
        handler = dispatch.get(action)
        if handler is None:  # defensive; Literal should prevent this
            return f"Unknown action: {action}"
        return handler()


# ---------------------------------------------------------------------------
# Action handlers (one thing each)
# ---------------------------------------------------------------------------


def _me_profile(client: WorkdayClient) -> str:
    envelope = client.get("/workers/me", base=config.BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_profile(envelope["data"])


def _me_job_profile(client: WorkdayClient) -> str:
    envelope = client.get("/workers/me?expand=jobProfile", base=config.BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_profile(envelope["data"], include_job_profile=True)


def _me_employment(client: WorkdayClient) -> str:
    wid = resolve_me_wid(client)
    if not wid:
        return _NO_CALLER
    xml = client.soap_get_workers(wid, include_groups=_EMPLOYMENT_GROUPS)
    employment = parsers.parse_employment(xml)
    return format_employment(employment)


def _me_history(client: WorkdayClient, offset: int) -> str:
    wid = resolve_me_wid(client)
    if not wid:
        return _NO_CALLER
    safe_offset = max(offset, 0)
    path = f"/workers/{wid}/history?limit={_HISTORY_LIMIT}&offset={safe_offset}"
    envelope = client.get(path, base=config.BASE_COMMON)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_history(envelope["data"])


def _me_summary(client: WorkdayClient) -> str:
    profile_text = _me_profile(client)
    employment_text = _me_employment(client)
    return f"{profile_text}\n\n-- Employment --\n{employment_text}"


# ---------------------------------------------------------------------------
# REST payload formatting (kept local to this module)
# ---------------------------------------------------------------------------


def _format_profile(data: dict[str, Any], include_job_profile: bool = False) -> str:
    name = data.get("descriptor") or data.get("preferredName") or "(unknown)"
    lines = [f"Name: {name}"]
    email = data.get("primaryWorkEmail") or data.get("email")
    if email:
        lines.append(f"Email: {email}")
    location = _descriptor_of(data.get("location"))
    if location:
        lines.append(f"Location: {location}")
    if include_job_profile:
        job_profile = _descriptor_of(data.get("jobProfile"))
        if job_profile:
            lines.append(f"Job profile: {job_profile}")
    return "\n".join(lines)


def _format_history(data: dict[str, Any]) -> str:
    items = data.get("data") if isinstance(data.get("data"), list) else []
    if not items:
        return "No history events found."
    lines = [f"Worker history ({len(items)} event(s)):"]
    for event in items:
        descriptor = event.get("descriptor") or event.get("eventType") or "(event)"
        effective = event.get("effectiveDate") or event.get("date") or ""
        line = f"  - {descriptor}"
        if effective:
            line += f" ({effective})"
        lines.append(line)
    return "\n".join(lines)


def _descriptor_of(reference: Any) -> str:
    if isinstance(reference, dict):
        return str(reference.get("descriptor", ""))
    if isinstance(reference, str):
        return reference
    return ""
