"""Tool module: ``workday_admin`` — HR admin operations for hire workflows.

Follows the exemplar pattern in ``tools.me``:

    - get a client via ``tools.get_client()`` (never touch tokens directly)
    - call REST (``client.get`` / ``client.put``) with the right base URL
    - unwrap the uniform envelope; format the success path locally and the
      failure path with ``result_to_text``
    - keep the public tool function thin; dispatch to private ``_admin_*`` helpers
    - expose ``register(mcp)``

These actions support the manager/HR side of a hire: discovering job profiles and
pay groups, reading the hire inbox task, assigning a pay group on a task step, and
checking where a business-process event stands (remaining vs completed steps).
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from workday_mcp_reference import config
from workday_mcp_reference.tools import get_client
from workday_mcp_reference.workday.client import WorkdayClient
from workday_mcp_reference.workday.formatters import result_to_text

logger = logging.getLogger(__name__)

__all__ = ["register"]

AdminAction = Literal[
    "job_profiles",
    "pay_groups",
    "hire_details",
    "assign_pay_group",
    "event_status",
]

# Paging defaults per endpoint.
_JOB_PROFILE_LIMIT = 50
_PAY_GROUP_LIMIT = 100

# Inbox task step "type" routing for the assignPayGroup PUT.
_ASSIGN_PAY_GROUP_TYPE = "assignPayGroup"

# Missing-argument messages (kept explicit so the model can self-correct).
_NEED_EVENT_ID = "An 'event_id' is required for the 'hire_details' action."
_NEED_STEP_AND_PAY_GROUP = (
    "Both 'event_step_id' and 'pay_group_id' are required for "
    "the 'assign_pay_group' action."
)
_NEED_EVENT_WID = "An 'event_wid' is required for the 'event_status' action."


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    def workday_admin(
        action: AdminAction,
        event_id: str = "",
        event_step_id: str = "",
        event_wid: str = "",
        pay_group_id: str = "",
        search: str = "",
        include_inactive: bool = False,
    ) -> str:
        """HR admin operations for hire workflows.

        action:
            job_profiles     - list job profiles (REST). Optional 'search' text
                               filter; set 'include_inactive' to include inactive
                               profiles.
            pay_groups       - list pay groups available for assignment (REST).
            hire_details     - read one hire inbox task by 'event_id' (REST).
            assign_pay_group - assign 'pay_group_id' to the inbox task step
                               'event_step_id' (REST PUT).
            event_status     - report a business-process event's status, plus its
                               remaining and completed steps, for 'event_wid'.

        Only the arguments named for an action are used; the rest are ignored.
        """
        client = get_client()
        dispatch = {
            "job_profiles": lambda: _admin_job_profiles(client, search, include_inactive),
            "pay_groups": lambda: _admin_pay_groups(client),
            "hire_details": lambda: _admin_hire_details(client, event_id),
            "assign_pay_group": lambda: _admin_assign_pay_group(
                client, event_step_id, pay_group_id
            ),
            "event_status": lambda: _admin_event_status(client, event_wid),
        }
        handler = dispatch.get(action)
        if handler is None:  # defensive; Literal should prevent this
            return f"Unknown action: {action}"
        return handler()


# ---------------------------------------------------------------------------
# Action handlers (one thing each)
# ---------------------------------------------------------------------------


def _admin_job_profiles(client: WorkdayClient, search: str, include_inactive: bool) -> str:
    path = f"/jobProfiles?limit={_JOB_PROFILE_LIMIT}"
    if search:
        path += f"&search={search}"
    if include_inactive:
        path += "&includeInactive=true"
    envelope = client.get(path, base=config.BASE_STAFFING)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_named_list(envelope["data"], heading="Job profiles")


def _admin_pay_groups(client: WorkdayClient) -> str:
    path = f"/payGroups?limit={_PAY_GROUP_LIMIT}"
    envelope = client.get(path, base=config.BASE_PAYROLL)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_named_list(envelope["data"], heading="Pay groups")


def _admin_hire_details(client: WorkdayClient, event_id: str) -> str:
    if not event_id:
        return _NEED_EVENT_ID
    envelope = client.get(f"/inboxTasks/{event_id}", base=config.BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return _format_hire_details(envelope["data"])


def _admin_assign_pay_group(client: WorkdayClient, event_step_id: str, pay_group_id: str) -> str:
    if not event_step_id or not pay_group_id:
        return _NEED_STEP_AND_PAY_GROUP
    path = f"/inboxTasks/{event_step_id}?type={_ASSIGN_PAY_GROUP_TYPE}"
    body = {"payGroup": {"id": pay_group_id}}
    envelope = client.put(path, json_body=body, base=config.BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return f"Assigned pay group {pay_group_id} to inbox task step {event_step_id}."


def _admin_event_status(client: WorkdayClient, event_wid: str) -> str:
    if not event_wid:
        return _NEED_EVENT_WID
    base_path = f"/events/{event_wid}"
    event = client.get(base_path, base=config.BASE_BP)
    if not event.get("ok"):
        return result_to_text(event)
    remaining = client.get(f"{base_path}/remainingSteps", base=config.BASE_BP)
    completed = client.get(f"{base_path}/completedSteps", base=config.BASE_BP)
    return _format_event_status(event["data"], remaining, completed)


# ---------------------------------------------------------------------------
# REST payload formatting (kept local to this module)
# ---------------------------------------------------------------------------


def _format_named_list(data: dict[str, Any], heading: str) -> str:
    items = data.get("data") if isinstance(data.get("data"), list) else []
    if not items:
        return f"No {heading.lower()} found."
    lines = [f"{heading} ({len(items)}):"]
    for item in items:
        name = item.get("descriptor") or item.get("name") or "(unnamed)"
        item_id = item.get("id", "")
        line = f"  - {name}"
        if item_id:
            line += f" [id: {item_id}]"
        lines.append(line)
    return "\n".join(lines)


def _format_hire_details(data: dict[str, Any]) -> str:
    subject = data.get("descriptor") or data.get("subject") or "(no subject)"
    lines = [f"Hire task: {subject}"]
    _append_if(lines, "Task id", data.get("id"))
    _append_if(lines, "Step", _descriptor_of(data.get("stepType") or data.get("step")))
    _append_if(lines, "Status", _descriptor_of(data.get("status")))
    _append_if(lines, "Assigned to", _descriptor_of(data.get("assignedTo")))
    _append_if(lines, "Due", data.get("dueDate") or data.get("due"))
    _append_if(lines, "Worker", _descriptor_of(data.get("worker") or data.get("subjectWorker")))
    return "\n".join(lines)


def _format_event_status(
    event: dict[str, Any],
    remaining: dict[str, Any],
    completed: dict[str, Any],
) -> str:
    name = event.get("descriptor") or event.get("name") or "(event)"
    status = _descriptor_of(event.get("overallStatus") or event.get("status"))
    lines = [f"Event: {name}"]
    if status:
        lines.append(f"Status: {status}")
    lines.append(_format_step_section("Completed steps", completed))
    lines.append(_format_step_section("Remaining steps", remaining))
    return "\n".join(lines)


def _format_step_section(heading: str, envelope: dict[str, Any]) -> str:
    if not envelope.get("ok"):
        return f"{heading}: unavailable ({result_to_text(envelope)})"
    steps = _step_items(envelope.get("data", {}))
    if not steps:
        return f"{heading}: none"
    lines = [f"{heading} ({len(steps)}):"]
    for step in steps:
        label = step.get("descriptor") or step.get("stepType") or step.get("name") or "(step)"
        lines.append(f"  - {label}")
    return "\n".join(lines)


def _step_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    items = data.get("data")
    return items if isinstance(items, list) else []


def _descriptor_of(reference: Any) -> str:
    if isinstance(reference, dict):
        return str(reference.get("descriptor", ""))
    if isinstance(reference, str):
        return reference
    return ""


def _append_if(lines: list[str], label: str, value: Any) -> None:
    if value:
        lines.append(f"{label}: {value}")
