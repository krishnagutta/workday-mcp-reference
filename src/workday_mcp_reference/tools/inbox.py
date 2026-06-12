"""Tool module: ``workday_inbox`` (the caller's Workday inbox + approvals).

Follows the exemplar pattern in :mod:`workday_mcp_reference.tools.me`:

    - get a client via ``tools.get_client()`` (never touch tokens directly)
    - call REST (``client.get`` / ``client.put``) and/or SOAP
      (``client.soap_get_workers``)
    - unwrap the uniform envelope; format the success path with a domain
      formatter and the failure path with ``result_to_text``
    - keep the public tool function thin; dispatch to private ``_inbox_*`` helpers
    - expose ``register(mcp)``

Inbox tasks are the items awaiting the caller's action in Workday business
processes. ``list`` shows them; ``list_with_context`` enriches each with the
subject worker's employment context (via SOAP Get_Workers) so an approver can
decide without leaving the chat; ``approve`` / ``deny`` action a specific task.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from workday_mcp_reference import config
from workday_mcp_reference.tools import get_client
from workday_mcp_reference.workday import parsers
from workday_mcp_reference.workday.client import WorkdayClient
from workday_mcp_reference.workday.formatters import (
    format_inbox_with_context,
    result_to_text,
)

logger = logging.getLogger(__name__)

__all__ = ["register"]

InboxAction = Literal["list", "list_with_context", "approve", "deny"]

# Inbox listing paging (Workday REST default page is small; cap explicitly).
_INBOX_LIMIT = 20

# Inbox task PUT actions. Workday's transition endpoint takes a `type` query
# param naming the transition to apply.
_TYPE_APPROVAL = "approval"
_TYPE_DENIAL = "denial"

# SOAP response groups used to enrich a subject worker with employment context.
_EMPLOYMENT_GROUPS = ["Employment_Information"]

_MISSING_STEP_ID = (
    "An event_step_id is required. Run the 'list' action first to get the id "
    "of the task you want to action."
)


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    def workday_inbox(
        action: InboxAction,
        event_step_id: str = "",
        comment: str = "",
    ) -> str:
        """Read and action the calling worker's Workday inbox.

        action:
            list              - tasks awaiting your action (REST)
            list_with_context - same list, each enriched with the subject
                                worker's employment context (REST + SOAP)
            approve           - approve the task identified by event_step_id
            deny              - deny the task identified by event_step_id
                                (a comment is recommended)
        event_step_id: the inbox task id to action (required for approve/deny).
        comment: free-text note attached to the transition (used by deny).
        """
        client = get_client()
        dispatch = {
            "list": lambda: _inbox_list(client),
            "list_with_context": lambda: _inbox_list_with_context(client),
            "approve": lambda: _inbox_approve(client, event_step_id),
            "deny": lambda: _inbox_deny(client, event_step_id, comment),
        }
        handler = dispatch.get(action)
        if handler is None:  # defensive; Literal should prevent this
            return f"Unknown action: {action}"
        return handler()


# ---------------------------------------------------------------------------
# Action handlers (one thing each)
# ---------------------------------------------------------------------------


def _inbox_list(client: WorkdayClient) -> str:
    envelope = client.get(f"/workers/me/inboxTasks?limit={_INBOX_LIMIT}", base=config.BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    tasks = _to_inbox_tasks(envelope["data"])
    return format_inbox_with_context(tasks)


def _inbox_list_with_context(client: WorkdayClient) -> str:
    envelope = client.get(f"/workers/me/inboxTasks?limit={_INBOX_LIMIT}", base=config.BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    tasks = _to_inbox_tasks(envelope["data"])
    enriched = [_with_subject_context(client, task) for task in tasks]
    return format_inbox_with_context(enriched)


def _inbox_approve(client: WorkdayClient, event_step_id: str) -> str:
    if not event_step_id:
        return _MISSING_STEP_ID
    return _transition(client, event_step_id, _TYPE_APPROVAL, comment="")


def _inbox_deny(client: WorkdayClient, event_step_id: str, comment: str) -> str:
    if not event_step_id:
        return _MISSING_STEP_ID
    return _transition(client, event_step_id, _TYPE_DENIAL, comment=comment)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _transition(client: WorkdayClient, event_step_id: str, transition_type: str, comment: str) -> str:
    path = f"/inboxTasks/{event_step_id}?type={transition_type}"
    body: dict[str, Any] | None = {"comment": comment} if comment else None
    envelope = client.put(path, json_body=body, base=config.BASE)
    if not envelope.get("ok"):
        return result_to_text(envelope)
    return f"Task {event_step_id} {transition_type} submitted."


def _to_inbox_tasks(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a Workday inboxTasks payload into formatter-ready task dicts.

    The formatter expects keys ``subject``, ``step``, ``due``; we also carry
    ``subject_id`` (the subject worker's id) for the context-enrichment path.
    """
    items = data.get("data") if isinstance(data.get("data"), list) else []
    tasks: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        tasks.append(
            {
                "subject": _descriptor_of(item.get("subject")) or item.get("descriptor", "(no subject)"),
                "step": _descriptor_of(item.get("stepType")) or item.get("step", ""),
                "due": item.get("dueDate") or item.get("due", ""),
                "subject_id": _id_of(item.get("subject")),
            }
        )
    return tasks


def _with_subject_context(client: WorkdayClient, task: dict[str, Any]) -> dict[str, Any]:
    """Append the subject worker's title/manager to a task's step label.

    On any miss (no subject id, SOAP fault) the task is returned unchanged —
    enrichment is best-effort and must never block listing the inbox.
    """
    subject_id = task.get("subject_id")
    if not subject_id:
        return task
    xml = client.soap_get_workers(subject_id, include_groups=_EMPLOYMENT_GROUPS)
    employment = parsers.parse_employment(xml)
    context = _employment_summary(employment)
    if not context:
        return task
    existing_step = task.get("step", "")
    merged_step = f"{existing_step} — {context}" if existing_step else context
    return {**task, "step": merged_step}


def _employment_summary(employment: dict[str, Any]) -> str:
    parts: list[str] = []
    title = employment.get("position_title")
    if title:
        parts.append(str(title))
    manager = employment.get("manager")
    if manager:
        parts.append(f"reports to {manager}")
    return ", ".join(parts)


def _descriptor_of(reference: Any) -> str:
    if isinstance(reference, dict):
        return str(reference.get("descriptor", ""))
    if isinstance(reference, str):
        return reference
    return ""


def _id_of(reference: Any) -> str:
    if isinstance(reference, dict):
        candidate = reference.get("id")
        if isinstance(candidate, str) and candidate:
            return candidate
    return ""
