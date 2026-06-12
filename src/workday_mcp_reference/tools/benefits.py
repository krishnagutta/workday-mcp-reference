"""Tool module: ``workday_benefits`` (benefit enrollments + total rewards).

Follows the exemplar pattern in ``tools.me``:

    - get a client via ``tools.get_client()`` (never touch tokens directly)
    - resolve the caller's WID via ``tools.resolve_me_wid(client)``
    - call REST (``client.get``) and/or SOAP (``client.soap_get_workers``)
    - unwrap the uniform envelope; format the success path with a domain
      formatter and the failure path with ``result_to_text``
    - keep the public tool function thin; dispatch to private ``_benefits_*``
      helpers
    - expose ``register(mcp)``

A single tool with an ``action`` Literal keeps the MCP tool list small and the
dispatch explicit.
"""

from __future__ import annotations

import logging
from typing import Literal

from mcp.server.fastmcp import FastMCP

from workday_mcp_reference import config
from workday_mcp_reference.tools import get_client, resolve_me_wid
from workday_mcp_reference.workday import parsers
from workday_mcp_reference.workday.client import WorkdayClient
from workday_mcp_reference.workday.formatters import (
    format_benefits,
    format_total_rewards,
    result_to_text,
)

logger = logging.getLogger(__name__)

__all__ = ["register"]

BenefitsAction = Literal["enrollments", "elections", "total_rewards"]

# SOAP Response_Group flags. Benefit enrollments include related persons
# (dependents/beneficiaries) so coverage context is available; total rewards
# also needs the compensation group.
_BENEFITS_GROUPS = ["Benefit_Enrollments", "Related_Persons"]
# Compensation call also carries employment info so total rewards can show the
# worker's name/title/manager alongside base pay (still a single SOAP call).
_COMPENSATION_GROUPS = ["Compensation", "Employment_Information"]

# Benefits REST endpoint for the worker's current enrollment event/elections.
_ENROLLMENT_EVENT_PATH = "/employeeEnrollmentEvent"

_NO_CALLER = "Could not resolve your worker record from /workers/me."


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    def workday_benefits(action: BenefitsAction) -> str:
        """Return the calling worker's benefit information.

        action:
            enrollments   - active benefit plan enrollments via SOAP Get_Workers
            elections     - current enrollment event/elections via REST
            total_rewards - composite of employment + compensation + benefits
        """
        client = get_client()
        dispatch = {
            "enrollments": lambda: _benefits_enrollments(client),
            "elections": lambda: _benefits_elections(client),
            "total_rewards": lambda: _benefits_total_rewards(client),
        }
        handler = dispatch.get(action)
        if handler is None:  # defensive; Literal should prevent this
            return f"Unknown action: {action}"
        return handler()


# ---------------------------------------------------------------------------
# Action handlers (one thing each)
# ---------------------------------------------------------------------------


def _benefits_enrollments(client: WorkdayClient) -> str:
    wid = resolve_me_wid(client)
    if not wid:
        return _NO_CALLER
    xml = client.soap_get_workers(wid, include_groups=_BENEFITS_GROUPS)
    enrollments = parsers.parse_benefits(xml)
    return format_benefits(enrollments)


def _benefits_elections(client: WorkdayClient) -> str:
    envelope = client.get(_ENROLLMENT_EVENT_PATH, base=config.BASE_BENEFITS)
    # The benefits enrollment-event payload has no dedicated parser/formatter;
    # result_to_text renders both the success data and any error uniformly.
    return result_to_text(envelope)


def _benefits_total_rewards(client: WorkdayClient) -> str:
    wid = resolve_me_wid(client)
    if not wid:
        return _NO_CALLER
    comp_xml = client.soap_get_workers(wid, include_groups=_COMPENSATION_GROUPS)
    benefits_xml = client.soap_get_workers(wid, include_groups=_BENEFITS_GROUPS)
    employment = parsers.parse_employment(comp_xml)
    comp = parsers.parse_compensation(comp_xml)
    benefits = parsers.parse_benefits(benefits_xml)
    return format_total_rewards(employment, comp, benefits)
