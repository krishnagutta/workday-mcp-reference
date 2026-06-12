"""Tool module: ``workday_org`` (org structure + people).

Follows the same pattern as the exemplar ``workday_me`` module:

    - get a client via ``tools.get_client()`` (never touch tokens directly)
    - resolve the caller's WID via ``tools.resolve_me_wid(client)`` when an
      action defaults to "me"
    - call REST (``client.get``) and/or SOAP (``client.soap_get_workers``)
    - unwrap the uniform envelope; format the success path with a domain
      formatter (or a local formatter) and the failure path with
      ``result_to_text``
    - keep the public tool function thin; dispatch to private ``_org_*`` helpers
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
    format_manager_snapshot,
    result_to_text,
)

logger = logging.getLogger(__name__)

__all__ = ["register"]

OrgAction = Literal[
    "manager",
    "direct_reports",
    "manager_snapshot",
    "org_chart",
    "org_members",
    "orgs_managed",
    "worker_orgs",
    "search",
    "lookup",
]

# Paging limits per Workday's recommended page sizes for each collection.
_MEMBERS_LIMIT = 50
_REPORTS_LIMIT = 50
_ORGS_MANAGED_LIMIT = 20
_WORKER_ORGS_LIMIT = 50
_SEARCH_LIMIT = 20

# SOAP response groups used when enriching a manager snapshot (hire date, level,
# comp) per direct report.
_SNAPSHOT_GROUPS = ["Employment_Information", "Compensation"]

_NO_CALLER = "Could not resolve your worker record from /workers/me."
_NO_ORG = (
    "Could not resolve a supervisory organization. Pass org_id, or ensure your "
    "worker record has a primary supervisory organization."
)


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    def workday_org(
        action: OrgAction,
        worker_id: str = "",
        org_id: str = "",
        name: str = "",
    ) -> str:
        """Explore org structure and people around a worker.

        action:
            manager          - the worker's manager(s) (REST)
            direct_reports   - the worker's direct reports (REST)
            manager_snapshot - reports enriched via SOAP (hire date, comp, tenure);
                               pass worker_id to snapshot a single report instead
            org_chart        - members of a supervisory org, org-chart view (REST)
            org_members      - members of a supervisory org (REST)
            orgs_managed     - supervisory orgs the worker manages (REST)
            worker_orgs      - organizations the worker belongs to (REST)
            search           - search workers by name (REST)
            lookup           - fetch one worker by id (REST)
        worker_id: target worker WID; defaults to the caller when omitted.
        org_id: supervisory organization id; defaults to the caller's primary
            supervisory organization when omitted.
        name: search term for the 'search' action (ignored otherwise).
        """
        client = get_client()
        dispatch = {
            "manager": lambda: _org_manager(client, worker_id),
            "direct_reports": lambda: _org_direct_reports(client, worker_id),
            "manager_snapshot": lambda: _org_manager_snapshot(client, worker_id),
            "org_chart": lambda: _org_chart(client, org_id),
            "org_members": lambda: _org_members(client, org_id),
            "orgs_managed": lambda: _org_orgs_managed(client, worker_id),
            "worker_orgs": lambda: _org_worker_orgs(client, worker_id),
            "search": lambda: _org_search(client, name),
            "lookup": lambda: _org_lookup(client, worker_id),
        }
        handler = dispatch.get(action)
        if handler is None:  # defensive; Literal should prevent this
            return f"Unknown action: {action}"
        return handler()


# ---------------------------------------------------------------------------
# Action handlers (one thing each)
# ---------------------------------------------------------------------------


def _org_manager(client: WorkdayClient, worker_id: str) -> str:
    wid = _resolve_worker(client, worker_id)
    if not wid:
        return _NO_CALLER
    envelope = client.get(f"/workers/{wid}/managers", base=config.BASE_COMMON)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_people(envelope["data"], header="Manager(s)")


def _org_direct_reports(client: WorkdayClient, worker_id: str) -> str:
    wid = _resolve_worker(client, worker_id)
    if not wid:
        return _NO_CALLER
    path = f"/workers/{wid}/directReports?limit={_REPORTS_LIMIT}"
    envelope = client.get(path, base=config.BASE_COMMON)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_people(envelope["data"], header="Direct reports")


def _org_manager_snapshot(client: WorkdayClient, worker_id: str) -> str:
    manager_wid = _resolve_worker(client, worker_id)
    if not manager_wid:
        return _NO_CALLER
    if worker_id:
        # Snapshot a single named worker rather than a manager's whole team.
        report = _snapshot_one(client, worker_id)
        return format_manager_snapshot({"name": report["name"]}, [report])

    manager = _worker_summary(client, manager_wid)
    report_refs = _fetch_report_refs(client, manager_wid)
    reports = [_snapshot_one(client, ref["id"]) for ref in report_refs if ref.get("id")]
    return format_manager_snapshot(manager, reports)


def _org_chart(client: WorkdayClient, org_id: str) -> str:
    resolved = _resolve_org(client, org_id)
    if not resolved:
        return _NO_ORG
    path = f"/supervisoryOrganizations/{resolved}/orgChart?limit={_MEMBERS_LIMIT}"
    envelope = client.get(
        f"/supervisoryOrganizations/{resolved}/members?limit={_MEMBERS_LIMIT}",
        base=config.BASE_COMMON,
    )
    if not envelope.get("ok"):
        envelope = client.get(path, base=config.BASE_STAFFING)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_people(envelope["data"], header="Org chart")


def _org_members(client: WorkdayClient, org_id: str) -> str:
    resolved = _resolve_org(client, org_id)
    if not resolved:
        return _NO_ORG
    path = f"/supervisoryOrganizations/{resolved}/members?limit={_MEMBERS_LIMIT}"
    envelope = client.get(path, base=config.BASE_COMMON)
    if not envelope.get("ok"):
        envelope = client.get(path, base=config.BASE_STAFFING)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_people(envelope["data"], header="Org members")


def _org_orgs_managed(client: WorkdayClient, worker_id: str) -> str:
    wid = _resolve_worker(client, worker_id)
    if not wid:
        return _NO_CALLER
    path = f"/workers/{wid}/supervisoryOrganizationsManaged?limit={_ORGS_MANAGED_LIMIT}"
    envelope = client.get(path, base=config.BASE_COMMON)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_people(envelope["data"], header="Supervisory orgs managed")


def _org_worker_orgs(client: WorkdayClient, worker_id: str) -> str:
    wid = _resolve_worker(client, worker_id)
    if not wid:
        return _NO_CALLER
    path = f"/workers/{wid}/organizations?limit={_WORKER_ORGS_LIMIT}"
    envelope = client.get(path, base=config.BASE_COMMON)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_people(envelope["data"], header="Organizations")


def _org_search(client: WorkdayClient, name: str) -> str:
    if not name:
        return "Provide a 'name' to search for."
    path = f"/workers?search={name}&limit={_SEARCH_LIMIT}"
    envelope = client.get(path, base=config.BASE_COMMON)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_people(envelope["data"], header=f"Workers matching '{name}'")


def _org_lookup(client: WorkdayClient, worker_id: str) -> str:
    wid = _resolve_worker(client, worker_id)
    if not wid:
        return _NO_CALLER
    envelope = client.get(f"/workers/{wid}", base=config.BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_worker(envelope["data"])


# ---------------------------------------------------------------------------
# Resolution helpers
# ---------------------------------------------------------------------------


def _resolve_worker(client: WorkdayClient, worker_id: str) -> str:
    """An explicit worker_id wins; otherwise fall back to the caller's WID."""
    if worker_id:
        return worker_id
    return resolve_me_wid(client)


def _resolve_org(client: WorkdayClient, org_id: str) -> str:
    """An explicit org_id wins; otherwise the caller's primary supervisory org."""
    if org_id:
        return org_id
    envelope = client.get("/workers/me", base=config.BASE)
    if not envelope.get("ok"):
        return ""
    primary = envelope["data"].get("primarySupervisoryOrganization")
    if isinstance(primary, dict):
        return str(primary.get("id", ""))
    return ""


# ---------------------------------------------------------------------------
# Manager-snapshot enrichment (SOAP per report)
# ---------------------------------------------------------------------------


def _fetch_report_refs(client: WorkdayClient, manager_wid: str) -> list[dict[str, Any]]:
    path = f"/workers/{manager_wid}/directReports?limit={_REPORTS_LIMIT}"
    envelope = client.get(path, base=config.BASE_COMMON)
    if not envelope.get("ok"):
        return []
    return _as_items(envelope["data"])


def _worker_summary(client: WorkdayClient, wid: str) -> dict[str, Any]:
    """Lightweight name/title for a worker via REST (no SOAP)."""
    envelope = client.get(f"/workers/{wid}", base=config.BASE)
    if not envelope.get("ok"):
        return {"name": "(unknown)", "title": ""}
    data = envelope["data"]
    return {
        "name": data.get("descriptor") or data.get("preferredName") or "(unknown)",
        "title": _descriptor_of(data.get("primaryJob")) or _descriptor_of(data.get("jobProfile")),
    }


def _snapshot_one(client: WorkdayClient, wid: str) -> dict[str, Any]:
    """Per-report snapshot: name + title + hire date + tenure + base pay via SOAP."""
    xml = client.soap_get_workers(wid, include_groups=_SNAPSHOT_GROUPS)
    employment = parsers.parse_employment(xml)
    comp = parsers.parse_compensation(xml)
    hire_date = employment.get("hire_date", "")
    return {
        "name": employment.get("worker_name") or "(unknown)",
        "title": employment.get("position_title", ""),
        "hire_date": hire_date,
        "tenure": parsers.tenure_str(hire_date),
        "base_pay": comp.get("amount", ""),
        "currency": comp.get("currency") or config.PAYMENT_CURRENCY,
    }


# ---------------------------------------------------------------------------
# REST payload formatting (kept local to this module)
# ---------------------------------------------------------------------------


def _format_people(data: dict[str, Any], header: str) -> str:
    items = _as_items(data)
    if not items:
        return f"{header}: none found."
    lines = [f"{header} ({len(items)}):"]
    for item in items:
        descriptor = item.get("descriptor") or item.get("preferredName") or "(unknown)"
        title = _descriptor_of(item.get("primaryJob")) or _descriptor_of(item.get("jobProfile"))
        line = f"  - {descriptor}"
        if title:
            line += f": {title}"
        lines.append(line)
    return "\n".join(lines)


def _format_worker(data: dict[str, Any]) -> str:
    name = data.get("descriptor") or data.get("preferredName") or "(unknown)"
    lines = [f"Name: {name}"]
    email = data.get("primaryWorkEmail") or data.get("email")
    if email:
        lines.append(f"Email: {email}")
    title = _descriptor_of(data.get("primaryJob")) or _descriptor_of(data.get("jobProfile"))
    if title:
        lines.append(f"Title: {title}")
    location = _descriptor_of(data.get("location"))
    if location:
        lines.append(f"Location: {location}")
    org = _descriptor_of(data.get("primarySupervisoryOrganization"))
    if org:
        lines.append(f"Supervisory org: {org}")
    return "\n".join(lines)


def _as_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Workday collection payloads wrap rows under a top-level ``data`` array."""
    items = data.get("data")
    return items if isinstance(items, list) else []


def _descriptor_of(reference: Any) -> str:
    if isinstance(reference, dict):
        return str(reference.get("descriptor", ""))
    if isinstance(reference, str):
        return reference
    return ""
