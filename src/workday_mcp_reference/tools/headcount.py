"""Headcount management tool: ``workday_headcount``.

This is the most data-source-heavy tool in the reference. It leans on
Reports-as-a-Service (RaaS) and Workday Query Language (WQL) in addition to the
REST APIs, because open-position, approver, and change-job-diff data is not
cleanly exposed by a single REST resource.

Everything tenant-specific is configurable, never hardcoded:

    - RaaS report owner + report names come from ``config`` (empty defaults; an
      action that needs an unset report returns a clear "not configured" message).
    - Report/WQL *field names* are tenant-specific. They are read from small
      mapping constants in THIS module with generic fallbacks — swap them for
      your tenant's field names rather than editing the logic.
    - Slack delivery uses ``config.SLACK_BOT_TOKEN`` and the approver's real
      Slack id resolved from the directory mapping. No id is ever hardcoded.

Structure mirrors the ``me`` exemplar: a thin ``@mcp.tool()`` that dispatches an
``action`` Literal to private ``_hc_*`` helpers, each of which unwraps the
uniform client envelope (``result_to_text`` on failure) and formats success
locally.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

import requests
from mcp.server.fastmcp import FastMCP

from workday_mcp_reference import config
from workday_mcp_reference.tools import get_client, resolve_me_wid
from workday_mcp_reference.workday.client import WorkdayClient
from workday_mcp_reference.workday.formatters import result_to_text

logger = logging.getLogger(__name__)

__all__ = ["register"]

HeadcountAction = Literal[
    "open_positions",
    "approval_status",
    "position_detail",
    "pending_approvals",
    "slack_nudge",
    "change_job_diff",
]

# ---------------------------------------------------------------------------
# Tenant-specific field mappings (edit these for YOUR tenant; do NOT hardcode
# values into the logic below). Each maps a stable internal key the code uses
# to the field name the corresponding report / WQL view returns.
# ---------------------------------------------------------------------------

# Open-positions RaaS report column names. Override the right-hand values to
# match the columns your report emits; the generic fallbacks below are guesses.
_OPEN_POSITION_FIELDS: dict[str, str] = {
    "position_id": "Position_ID",
    "job_profile": "Job_Profile",
    "title": "Business_Title",
    "supervisory_org": "Supervisory_Organization",
    "location": "Location",
    "hiring_manager": "Hiring_Manager",
    "status": "Recruiting_Status",
}

# Awaiting-approval RaaS report column names (one row per pending approval step).
_APPROVAL_FIELDS: dict[str, str] = {
    "event": "Business_Process",
    "step": "Awaiting_Step",
    "approver_name": "Approver",
    # Optional column holding the approver's Slack member id. If your report does
    # not expose it, leave it absent — slack_nudge falls back to the directory.
    "approver_slack_id": "Approver_Slack_ID",
    "subject": "Subject",
}

# Change-Job diff RaaS report column pairs: internal label -> (current, proposed)
# report column names. These are tenant-specific; replace with your report's
# columns. Generic fallbacks shown.
_CHANGE_JOB_FIELD_PAIRS: dict[str, tuple[str, str]] = {
    "Business title": ("Current_Business_Title", "Proposed_Business_Title"),
    "Job profile": ("Current_Job_Profile", "Proposed_Job_Profile"),
    "Manager": ("Current_Manager", "Proposed_Manager"),
    "Location": ("Current_Location", "Proposed_Location"),
}

# WQL: standard position fields on the (Workday-delivered) allOpenPositions data
# source. Custom fields are tenant-specific — add them to this list using your
# tenant's calculated-field aliases.
_POSITION_DETAIL_WQL_FIELDS: tuple[str, ...] = (
    "positionId",
    "jobProfile",
    "location",
    "supervisoryOrganization",
    "availableForRecruiting",
    "timeType",
)

# Business processes that are NOT headcount-related and should be excluded from
# approval_status. Empty default => exclude nothing. Add keywords (lower-cased
# substrings) that match your tenant's non-headcount BP names.
_NON_HEADCOUNT_BP_KEYWORDS: tuple[str, ...] = ()

# Substrings (lower-cased) that flag a position row as blocked/frozen. Generic;
# tune for your tenant's recruiting-status vocabulary.
_BLOCKED_STATUS_KEYWORDS: tuple[str, ...] = ("freeze", "frozen", "blocked", "hold", "on hold")

# Substrings (lower-cased) used to recognize an approval inbox step.
_APPROVAL_STEP_KEYWORDS: tuple[str, ...] = ("approval", "approve")

# Substring (lower-cased) used to recognize a Change Job inbox task / event.
_CHANGE_JOB_KEYWORD = "change job"

# Paging / limits.
_WORKER_SEARCH_LIMIT = 5
_EVENTS_LIMIT = 100
_INBOX_LIMIT = 50

# Slack chat.postMessage endpoint (vendor API, not tenant-specific).
_SLACK_POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"
_SLACK_TIMEOUT_SECONDS = 15

_NO_CALLER = "Could not resolve your worker record from /workers/me."


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    def workday_headcount(action: HeadcountAction, name: str = "", offset: int = 0) -> str:
        """Headcount management: open requisitions, approvals, and job changes.

        action:
            open_positions    - open requisitions from a RaaS report, as a table
            approval_status   - in-progress headcount events for a worker and who
                                 they're awaiting (resolve the worker via `name`)
            position_detail   - standard position fields for a position via WQL
                                 (pass the position id as `name`)
            pending_approvals - the caller's own inbox approval steps, as cards
            slack_nudge       - DM the real approver(s) for a worker's pending
                                 events (resolve via `name`); needs a Slack token
            change_job_diff   - current vs proposed fields for Change Job tasks
                                 in the caller's inbox
        name:   worker name (approval_status, slack_nudge) or position id
                (position_detail). Ignored by the inbox-based actions.
        offset: reserved for paging; currently unused.
        """
        client = get_client()
        dispatch = {
            "open_positions": lambda: _hc_open_positions(client),
            "approval_status": lambda: _hc_approval_status(client, name),
            "position_detail": lambda: _hc_position_detail(client, name),
            "pending_approvals": lambda: _hc_pending_approvals(client),
            "slack_nudge": lambda: _hc_slack_nudge(client, name),
            "change_job_diff": lambda: _hc_change_job_diff(client),
        }
        handler = dispatch.get(action)
        if handler is None:  # defensive; Literal should prevent this
            return f"Unknown action: {action}"
        return handler()


# ---------------------------------------------------------------------------
# Action: open_positions (RaaS report -> markdown table)
# ---------------------------------------------------------------------------


def _hc_open_positions(client: WorkdayClient) -> str:
    if not config.REPORT_OPEN_POSITIONS:
        return _report_not_configured("REPORT_OPEN_POSITIONS")
    if not config.RAAS_REPORT_OWNER:
        return _report_not_configured("RAAS_REPORT_OWNER")
    envelope = client.get(_raas_path(config.REPORT_OPEN_POSITIONS), base=config.RAAS_BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    rows = _raas_rows(envelope["data"])
    return _format_open_positions(rows)


def _format_open_positions(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No open positions found."
    header = ["Position", "Title", "Job profile", "Org", "Location", "Hiring manager", "Status"]
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(["---"] * len(header)) + " |"]
    blocked = 0
    for row in rows:
        status = _field(row, "status")
        if _is_blocked(status):
            blocked += 1
            status = f"BLOCKED: {status}" if status else "BLOCKED"
        cells = [
            _field(row, "position_id"),
            _field(row, "title"),
            _field(row, "job_profile"),
            _field(row, "supervisory_org"),
            _field(row, "location"),
            _field(row, "hiring_manager"),
            status,
        ]
        lines.append("| " + " | ".join(_md_cell(cell) for cell in cells) + " |")
    summary = f"Open positions: {len(rows)} total"
    if blocked:
        summary += f", {blocked} flagged blocked/frozen"
    return f"{summary}\n\n" + "\n".join(lines)


def _is_blocked(status: str) -> bool:
    lowered = status.lower()
    return any(keyword in lowered for keyword in _BLOCKED_STATUS_KEYWORDS)


# ---------------------------------------------------------------------------
# Action: approval_status (resolve worker -> in-progress events -> approvers)
# ---------------------------------------------------------------------------


def _hc_approval_status(client: WorkdayClient, name: str) -> str:
    if not name.strip():
        return "Provide a worker name to look up approval status."
    wid = _resolve_worker_wid(client, name)
    if not wid:
        return f"No worker found matching '{name}'."
    events = _fetch_in_progress_events(client, wid)
    if isinstance(events, str):  # error text passthrough
        return events
    headcount_events = [e for e in events if not _is_excluded_bp(_event_name(e))]
    approvers_by_event = _approvers_by_event()
    return _format_approval_status(name, headcount_events, approvers_by_event)


def _fetch_in_progress_events(client: WorkdayClient, wid: str) -> list[dict[str, Any]] | str:
    path = f"/events?worker={wid}&limit={_EVENTS_LIMIT}"
    envelope = client.get(path, base=config.BASE_BP)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _list_field(envelope["data"], "data")


def _format_approval_status(
    name: str,
    events: list[dict[str, Any]],
    approvers_by_event: dict[str, list[dict[str, str]]],
) -> str:
    if not events:
        return f"No in-progress headcount events for {name}."
    lines = [f"In-progress events for {name} ({len(events)}):"]
    for event in events:
        label = _event_name(event) or "(event)"
        step = _descriptor_of(event.get("currentStep") or event.get("step"))
        line = f"  - {label}"
        if step:
            line += f" [{step}]"
        lines.append(line)
        for approver in approvers_by_event.get(label, []):
            approver_name = approver.get("name", "(approver)")
            lines.append(f"      awaiting: {approver_name}")
    if not any(approvers_by_event.values()):
        lines.append(
            "\n(Approver detail unavailable: set REPORT_BP_AWAITING to your "
            "tenant's awaiting-approval report.)"
        )
    return "\n".join(lines)


def _is_excluded_bp(event_name: str) -> bool:
    lowered = event_name.lower()
    return any(keyword in lowered for keyword in _NON_HEADCOUNT_BP_KEYWORDS)


# ---------------------------------------------------------------------------
# Action: position_detail (WQL -> standard position fields)
# ---------------------------------------------------------------------------


def _hc_position_detail(client: WorkdayClient, position_id: str) -> str:
    if not position_id.strip():
        return "Provide a position id to look up position detail."
    query = _build_position_wql(position_id.strip())
    envelope = client.get(f"/data?query={query}", base=config.BASE_WQL)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    rows = _list_field(envelope["data"], "data")
    if not rows:
        return f"No open position found for id '{position_id}'."
    return _format_position_detail(rows[0])


def _build_position_wql(position_id: str) -> str:
    # Selects STANDARD, Workday-delivered position fields. Custom/calculated
    # fields are tenant-specific — extend _POSITION_DETAIL_WQL_FIELDS with your
    # tenant's aliases rather than hardcoding them here.
    field_list = ", ".join(_POSITION_DETAIL_WQL_FIELDS)
    # WQL string literals are single-quoted; escape any embedded quote.
    safe_id = position_id.replace("'", "''")
    raw = (
        f"SELECT {field_list} FROM allOpenPositions "
        f"WHERE positionId = '{safe_id}'"
    )
    return requests.utils.quote(raw, safe="")


def _format_position_detail(row: dict[str, Any]) -> str:
    lines = ["Position detail:"]
    for field in _POSITION_DETAIL_WQL_FIELDS:
        value = _scalar(row.get(field))
        if value:
            lines.append(f"  {field}: {value}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Action: pending_approvals (caller inbox -> approval steps only -> cards)
# ---------------------------------------------------------------------------


def _hc_pending_approvals(client: WorkdayClient) -> str:
    tasks = _fetch_inbox_tasks(client)
    if isinstance(tasks, str):
        return tasks
    approval_tasks = [t for t in tasks if _is_approval_step(t)]
    return _format_approval_cards(approval_tasks)


def _format_approval_cards(tasks: list[dict[str, Any]]) -> str:
    if not tasks:
        return "No approval tasks awaiting you."
    lines = [f"Approvals awaiting you ({len(tasks)}):"]
    for index, task in enumerate(tasks, start=1):
        subject = _task_subject(task)
        step = _descriptor_of(task.get("step") or task.get("stepType")) or "Approval"
        due = task.get("dueDate") or task.get("due") or ""
        lines.append(f"\n  [{index}] {subject}")
        lines.append(f"      step: {step}")
        if due:
            lines.append(f"      due:  {due}")
    return "\n".join(lines)


def _is_approval_step(task: dict[str, Any]) -> bool:
    haystack = f"{_descriptor_of(task.get('step') or task.get('stepType'))} {_task_subject(task)}".lower()
    return any(keyword in haystack for keyword in _APPROVAL_STEP_KEYWORDS)


# ---------------------------------------------------------------------------
# Action: slack_nudge (resolve approvers -> DM via chat.postMessage)
# ---------------------------------------------------------------------------


def _hc_slack_nudge(client: WorkdayClient, name: str) -> str:
    if not name.strip():
        return "Provide a worker name to nudge their pending approvers."
    if not config.SLACK_BOT_TOKEN:
        return (
            "Slack is not configured (set SLACK_BOT_TOKEN). "
            "Resolve approvers with the 'approval_status' action instead."
        )
    wid = _resolve_worker_wid(client, name)
    if not wid:
        return f"No worker found matching '{name}'."
    approvers = _approvers_for_events(client, wid)
    if isinstance(approvers, str):
        return approvers
    return _send_slack_nudges(name, approvers)


def _approvers_for_events(client: WorkdayClient, wid: str) -> list[dict[str, str]] | str:
    events = _fetch_in_progress_events(client, wid)
    if isinstance(events, str):
        return events
    headcount_events = [e for e in events if not _is_excluded_bp(_event_name(e))]
    approvers_by_event = _approvers_by_event()
    approvers: list[dict[str, str]] = []
    for event in headcount_events:
        approvers.extend(approvers_by_event.get(_event_name(event), []))
    return approvers


def _send_slack_nudges(name: str, approvers: list[dict[str, str]]) -> str:
    if not approvers:
        return f"No pending approvers found for {name}; nothing to nudge."
    sent: list[str] = []
    skipped: list[str] = []
    for approver in approvers:
        approver_name = approver.get("name", "(approver)")
        slack_id = approver.get("slack_id", "")
        if not slack_id:
            skipped.append(approver_name)
            continue
        if _post_slack_message(slack_id, _nudge_text(name)):
            sent.append(approver_name)
        else:
            skipped.append(approver_name)
    return _nudge_summary(sent, skipped)


def _nudge_text(worker_name: str) -> str:
    return (
        f"Reminder: a headcount approval for {worker_name} is awaiting your "
        f"action in Workday."
    )


def _post_slack_message(channel: str, text: str) -> bool:
    headers = {"Authorization": f"Bearer {config.SLACK_BOT_TOKEN}"}
    payload = {"channel": channel, "text": text}
    try:
        response = requests.post(
            _SLACK_POST_MESSAGE_URL,
            headers=headers,
            json=payload,
            timeout=_SLACK_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.warning("slack nudge transport error: %s", exc)
        return False
    body = _safe_slack_json(response)
    if not body.get("ok"):
        logger.warning("slack nudge rejected: error=%s", body.get("error", "unknown"))
        return False
    return True


def _nudge_summary(sent: list[str], skipped: list[str]) -> str:
    parts: list[str] = []
    if sent:
        parts.append(f"Nudged {len(sent)} approver(s): {', '.join(sent)}.")
    if skipped:
        parts.append(
            f"Could not nudge {len(skipped)} (no resolvable Slack id): "
            f"{', '.join(skipped)}."
        )
    return " ".join(parts) if parts else "No approvers to nudge."


# ---------------------------------------------------------------------------
# Action: change_job_diff (inbox Change Job tasks -> current vs proposed)
# ---------------------------------------------------------------------------


def _hc_change_job_diff(client: WorkdayClient) -> str:
    tasks = _fetch_inbox_tasks(client)
    if isinstance(tasks, str):
        return tasks
    change_job_tasks = [t for t in tasks if _is_change_job(t)]
    if not change_job_tasks:
        return "No Change Job tasks in your inbox."
    if not config.REPORT_BP_PENDING:
        return _report_not_configured("REPORT_BP_PENDING")
    sections = [_change_job_section(client, task) for task in change_job_tasks]
    return "\n\n".join(sections)


def _change_job_section(client: WorkdayClient, task: dict[str, Any]) -> str:
    subject = _task_subject(task)
    event_id = _task_event_id(task)
    if not event_id:
        return f"Change Job: {subject}\n  (no event id to load diff)"
    diff_row = _fetch_pending_diff_row(client, event_id)
    if isinstance(diff_row, str):
        return f"Change Job: {subject}\n  {diff_row}"
    return _format_change_job_diff(subject, diff_row)


def _fetch_pending_diff_row(client: WorkdayClient, event_id: str) -> dict[str, Any] | str:
    path = _raas_path(config.REPORT_BP_PENDING, params={"Event": event_id})
    envelope = client.get(path, base=config.RAAS_BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    rows = _raas_rows(envelope["data"])
    if not rows:
        return "No diff data returned for this event."
    return rows[0]


def _format_change_job_diff(subject: str, row: dict[str, Any]) -> str:
    lines = [f"Change Job: {subject}", "  field            current -> proposed"]
    any_change = False
    for label, (current_field, proposed_field) in _CHANGE_JOB_FIELD_PAIRS.items():
        current = _scalar(row.get(current_field))
        proposed = _scalar(row.get(proposed_field))
        if not current and not proposed:
            continue
        any_change = True
        marker = "*" if current != proposed else " "
        lines.append(f"  {marker} {label}: {current or '—'} -> {proposed or '—'}")
    if not any_change:
        lines.append("  (no mapped fields present; check _CHANGE_JOB_FIELD_PAIRS)")
    return "\n".join(lines)


def _is_change_job(task: dict[str, Any]) -> bool:
    haystack = f"{_descriptor_of(task.get('stepType'))} {_task_subject(task)}".lower()
    return _CHANGE_JOB_KEYWORD in haystack


# ---------------------------------------------------------------------------
# Shared worker / event / approver helpers
# ---------------------------------------------------------------------------


def _resolve_worker_wid(client: WorkdayClient, name: str) -> str:
    query = requests.utils.quote(name.strip(), safe="")
    path = f"/workers?search={query}&limit={_WORKER_SEARCH_LIMIT}"
    envelope = client.get(path, base=config.BASE_COMMON)
    if not envelope.get("ok"):
        return ""
    rows = _list_field(envelope["data"], "data")
    if not rows:
        return ""
    return _scalar(rows[0].get("id"))


def _approvers_by_event() -> dict[str, list[dict[str, str]]]:
    """Map event/BP name -> list of approver dicts {name, slack_id}.

    Sourced from the awaiting-approval RaaS report (config.REPORT_BP_AWAITING).
    Returns an empty mapping when the report is unconfigured — callers degrade
    to showing event names without approver detail. The approver's Slack id is
    only populated if the report exposes the mapped column; it is never
    hardcoded.

    NOTE: This helper is intentionally permissive about failures — it returns
    ``{}`` rather than raising so the parent action still renders event names.
    """
    if not config.REPORT_BP_AWAITING or not config.RAAS_REPORT_OWNER:
        return {}
    try:
        client = get_client()
        envelope = client.get(_raas_path(config.REPORT_BP_AWAITING), base=config.RAAS_BASE)
    except Exception as exc:  # noqa: BLE001 - approver detail is best-effort
        logger.warning("could not load awaiting-approval report: %s", exc)
        return {}
    if not envelope.get("ok"):
        return {}
    grouped: dict[str, list[dict[str, str]]] = {}
    for row in _raas_rows(envelope["data"]):
        event = _field(row, "event", _APPROVAL_FIELDS)
        if not event:
            continue
        grouped.setdefault(event, []).append(
            {
                "name": _field(row, "approver_name", _APPROVAL_FIELDS),
                "slack_id": _field(row, "approver_slack_id", _APPROVAL_FIELDS),
            }
        )
    return grouped


def _fetch_inbox_tasks(client: WorkdayClient) -> list[dict[str, Any]] | str:
    wid = resolve_me_wid(client)
    if not wid:
        return _NO_CALLER
    envelope = client.get(f"/workers/me/inboxTasks?limit={_INBOX_LIMIT}", base=config.BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _list_field(envelope["data"], "data")


def _event_name(event: dict[str, Any]) -> str:
    return _descriptor_of(event.get("businessProcess") or event.get("descriptor"))


def _task_subject(task: dict[str, Any]) -> str:
    return (
        _descriptor_of(task.get("subject"))
        or _descriptor_of(task.get("descriptor"))
        or "(no subject)"
    )


def _task_event_id(task: dict[str, Any]) -> str:
    overall = task.get("overallProcess") or task.get("businessProcess")
    if isinstance(overall, dict):
        return _scalar(overall.get("id"))
    return _scalar(task.get("id"))


# ---------------------------------------------------------------------------
# RaaS + JSON shape helpers
# ---------------------------------------------------------------------------


def _raas_path(report_name: str, params: dict[str, str] | None = None) -> str:
    """Build the RaaS report path under RAAS_BASE.

    Shape: /{owner}/{report_name}?format=json[&extra params]. The owner and
    report name both come from config (env), never hardcoded.
    """
    query = {"format": "json"}
    if params:
        query.update(params)
    query_string = "&".join(
        f"{key}={requests.utils.quote(str(value), safe='')}" for key, value in query.items()
    )
    return f"/{config.RAAS_REPORT_OWNER}/{report_name}?{query_string}"


def _raas_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    """RaaS JSON wraps rows under a top-level ``Report_Entry`` array."""
    rows = data.get("Report_Entry")
    if isinstance(rows, list):
        return [row for row in rows if isinstance(row, dict)]
    return []


def _field(row: dict[str, Any], key: str, mapping: dict[str, str] | None = None) -> str:
    """Read a logical field from a report row via a tenant field mapping."""
    field_map = mapping if mapping is not None else _OPEN_POSITION_FIELDS
    column = field_map.get(key, key)
    return _scalar(row.get(column))


def _list_field(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value = data.get(key)
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _descriptor_of(reference: Any) -> str:
    if isinstance(reference, dict):
        return str(reference.get("descriptor", ""))
    if isinstance(reference, str):
        return reference
    return ""


def _scalar(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return _descriptor_of(value)
    return str(value)


def _md_cell(value: str) -> str:
    """Escape a value for a single markdown table cell."""
    return value.replace("|", "\\|").replace("\n", " ").strip() or "—"


def _safe_slack_json(response: requests.Response) -> dict[str, Any]:
    try:
        parsed = response.json()
    except ValueError:
        return {"ok": False, "error": "non_json_response"}
    return parsed if isinstance(parsed, dict) else {"ok": False, "error": "unexpected_shape"}


def _report_not_configured(env_name: str) -> str:
    return (
        f"This action needs a tenant report. Set {env_name} (and RAAS_REPORT_OWNER) "
        f"to a report that exists in your Workday tenant."
    )
