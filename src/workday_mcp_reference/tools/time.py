"""Tool module: ``workday_time`` (the caller's time off).

Follows the gold-standard pattern from :mod:`workday_mcp_reference.tools.me`:

    - get a client via ``tools.get_client()`` (never touch tokens directly)
    - resolve the caller's WID via ``tools.resolve_me_wid(client)``
    - call REST (``client.get`` / ``client.post``) against the Absence
      Management surface
    - unwrap the uniform envelope; format the failure path with
      ``result_to_text`` and the success path with a local formatter
    - keep the public tool function thin; dispatch to private ``_time_*`` helpers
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
from workday_mcp_reference.workday.client import WorkdayClient
from workday_mcp_reference.workday.formatters import result_to_text

logger = logging.getLogger(__name__)

__all__ = ["register"]

TimeAction = Literal["scheduled", "balance", "eligible_types", "request"]

# Default daily quantity (in hours) for a one-day time off request.
_DEFAULT_DAILY_QUANTITY = "8"

_NO_CALLER = "Could not resolve your worker record from /workers/me."
_MISSING_REQUEST_ARGS = (
    "The 'request' action needs both 'date' (YYYY-MM-DD) and 'absence_type_id'."
)


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    def workday_time(
        action: TimeAction,
        date: str = "",
        absence_type_id: str = "",
        daily_quantity: str = _DEFAULT_DAILY_QUANTITY,
    ) -> str:
        """Time off for the calling worker.

        action:
            scheduled       - upcoming/scheduled time off (REST timeOffDetails)
            balance         - current time off balances (REST balances)
            eligible_types  - absence types you can request (REST eligibleAbsenceTypes)
            request         - submit a one-day time off request (REST POST)
        date: requested day as 'YYYY-MM-DD' (required for the 'request' action).
        absence_type_id: id of the absence type to request (required for 'request').
        daily_quantity: hours for the requested day (defaults to 8; 'request' only).
        """
        client = get_client()
        dispatch = {
            "scheduled": lambda: _time_scheduled(client),
            "balance": lambda: _time_balance(client),
            "eligible_types": lambda: _time_eligible_types(client),
            "request": lambda: _time_request(client, date, absence_type_id, daily_quantity),
        }
        handler = dispatch.get(action)
        if handler is None:  # defensive; Literal should prevent this
            return f"Unknown action: {action}"
        return handler()


# ---------------------------------------------------------------------------
# Action handlers (one thing each)
# ---------------------------------------------------------------------------


def _time_scheduled(client: WorkdayClient) -> str:
    wid = resolve_me_wid(client)
    if not wid:
        return _NO_CALLER
    envelope = client.get(f"/workers/{wid}/timeOffDetails", base=config.BASE_ABSENCE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_scheduled(envelope["data"])


def _time_balance(client: WorkdayClient) -> str:
    wid = resolve_me_wid(client)
    if not wid:
        return _NO_CALLER
    envelope = client.get(f"/balances?worker={wid}", base=config.BASE_ABSENCE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_balances(envelope["data"])


def _time_eligible_types(client: WorkdayClient) -> str:
    wid = resolve_me_wid(client)
    if not wid:
        return _NO_CALLER
    envelope = client.get(
        f"/workers/{wid}/eligibleAbsenceTypes", base=config.BASE_ABSENCE
    )
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_eligible_types(envelope["data"])


def _time_request(
    client: WorkdayClient,
    date: str,
    absence_type_id: str,
    daily_quantity: str,
) -> str:
    if not date or not absence_type_id:
        return _MISSING_REQUEST_ARGS
    wid = resolve_me_wid(client)
    if not wid:
        return _NO_CALLER
    body = _build_request_body(date, absence_type_id, daily_quantity)
    envelope = client.post(
        f"/workers/{wid}/requestTimeOff", json_body=body, base=config.BASE_ABSENCE
    )
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_request_confirmation(date, daily_quantity, envelope["data"])


# ---------------------------------------------------------------------------
# Request payload construction
# ---------------------------------------------------------------------------


def _build_request_body(date: str, absence_type_id: str, daily_quantity: str) -> dict[str, Any]:
    return {
        "days": [
            {
                "start": date,
                "date": date,
                "dailyQuantity": daily_quantity,
                "timeOffType": {"id": absence_type_id},
            }
        ]
    }


# ---------------------------------------------------------------------------
# REST payload formatting (kept local to this module)
# ---------------------------------------------------------------------------


def _format_scheduled(data: dict[str, Any]) -> str:
    entries = _items(data)
    if not entries:
        return "No scheduled time off found."
    lines = [f"Scheduled time off ({len(entries)} entr(y/ies)):"]
    for entry in entries:
        day = entry.get("start") or entry.get("date") or "(date)"
        type_name = _descriptor_of(entry.get("timeOffType") or entry.get("type"))
        quantity = entry.get("dailyQuantity") or entry.get("quantity") or ""
        status = _descriptor_of(entry.get("status"))
        line = f"  - {day}"
        if type_name:
            line += f": {type_name}"
        if quantity:
            line += f" ({quantity})"
        if status:
            line += f" [{status}]"
        lines.append(line)
    return "\n".join(lines)


def _format_balances(data: dict[str, Any]) -> str:
    entries = _items(data)
    if not entries:
        return "No time off balances found."
    lines = [f"Time off balances ({len(entries)}):"]
    for entry in entries:
        plan = _descriptor_of(entry.get("timeOffPlan") or entry.get("plan")) or "(plan)"
        balance = entry.get("balance") or entry.get("quantity") or ""
        unit = _descriptor_of(entry.get("unitOfTime") or entry.get("unit"))
        line = f"  - {plan}: {balance}".rstrip()
        if unit:
            line += f" {unit}"
        lines.append(line)
    return "\n".join(lines)


def _format_eligible_types(data: dict[str, Any]) -> str:
    entries = _items(data)
    if not entries:
        return "No eligible absence types found."
    lines = [f"Eligible absence types ({len(entries)}):"]
    for entry in entries:
        name = entry.get("descriptor") or _descriptor_of(entry.get("type")) or "(type)"
        type_id = entry.get("id") or ""
        line = f"  - {name}"
        if type_id:
            line += f" (id: {type_id})"
        lines.append(line)
    return "\n".join(lines)


def _format_request_confirmation(
    date: str, daily_quantity: str, data: dict[str, Any]
) -> str:
    descriptor = data.get("descriptor") or data.get("id") or ""
    line = f"Time off requested for {date} ({daily_quantity})."
    if descriptor:
        line += f" Reference: {descriptor}"
    return line


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _items(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Workday list endpoints wrap rows under ``data``; tolerate other shapes."""
    rows = data.get("data")
    if isinstance(rows, list):
        return [row for row in rows if isinstance(row, dict)]
    return []


def _descriptor_of(reference: Any) -> str:
    if isinstance(reference, dict):
        return str(reference.get("descriptor", ""))
    if isinstance(reference, str):
        return reference
    return ""
