"""Regex-based parsing of Workday SOAP (Get_Workers) responses.

Deliberately uses the stdlib ``re`` + ``html`` modules, NOT lxml, so the
reference server has no native build dependency. Workday SOAP responses are
predictable enough that targeted regexes are sufficient for the fields these
tools need. For heavier XML work in production you may prefer a real parser.

ASSUMED Get_Workers RESPONSE GROUPS
-----------------------------------
The parsers below expect the worker XML produced when Get_Workers is called with
these Response_Group flags:

    - Employment_Information  -> Worker_Job_Data: position title, hire date,
                                 worker type, time type, business title.
    - Compensation            -> Compensation_Data: base pay amount, currency,
                                 frequency, pay rate.
    - Benefit_Enrollments     -> Benefit_Enrollments_Data: plan name, coverage,
                                 employee + employer cost.

Each ``parse_*`` function takes the raw XML string and returns a flat dict of
display-ready values. Missing fields come back as "" (never raise).
"""

from __future__ import annotations

import html
import re
from datetime import date
from typing import Any

__all__ = [
    "xml_descriptor",
    "xml_first",
    "xml_ids",
    "friendly",
    "dec",
    "tenure_str",
    "parse_employment",
    "parse_compensation",
    "parse_benefits",
]

# Workday tags are namespace-prefixed (commonly "wd:"). We match any prefix.
_PREFIX = r"(?:[A-Za-z0-9]+:)?"


def dec(value: str | None) -> str:
    """HTML-unescape a value; tolerate None."""
    if value is None:
        return ""
    return html.unescape(value).strip()


def xml_first(xml: str, tag: str) -> str:
    """First text content of ``<tag>...</tag>`` (any namespace prefix)."""
    pattern = rf"<{_PREFIX}{re.escape(tag)}(?:\s[^>]*)?>(.*?)</{_PREFIX}{re.escape(tag)}>"
    match = re.search(pattern, xml, re.DOTALL)
    if not match:
        return ""
    return dec(match.group(1))


def xml_descriptor(xml: str, tag: str) -> str:
    """The ``wd:Descriptor`` attribute on the first ``<tag>`` element.

    Workday reference elements carry a human-readable Descriptor attribute
    alongside their machine IDs, e.g.
        <wd:Position_Reference wd:Descriptor="Software Engineer">...</wd:Position_Reference>
    """
    pattern = rf"<{_PREFIX}{re.escape(tag)}\b[^>]*?{_PREFIX}Descriptor=\"(.*?)\""
    match = re.search(pattern, xml, re.DOTALL)
    if not match:
        return ""
    return dec(match.group(1))


def xml_ids(xml: str, tag: str) -> dict[str, str]:
    """Map of ID type -> value within the first ``<tag>`` reference block.

    e.g. {"WID": "abc123...", "Employee_ID": "21001"}.
    """
    block = _first_block(xml, tag)
    if not block:
        return {}
    ids: dict[str, str] = {}
    id_pattern = rf"<{_PREFIX}ID\b[^>]*?{_PREFIX}type=\"(.*?)\"[^>]*>(.*?)</{_PREFIX}ID>"
    for id_type, value in re.findall(id_pattern, block, re.DOTALL):
        ids[dec(id_type)] = dec(value)
    return ids


def friendly(xml: str, tag: str) -> str:
    """Prefer the human Descriptor; fall back to a machine ID if absent."""
    descriptor = xml_descriptor(xml, tag)
    if descriptor:
        return descriptor
    ids = xml_ids(xml, tag)
    # Prefer a stable business id over a WID for display.
    for key in ("Employee_ID", "Organization_Reference_ID", "WID"):
        if ids.get(key):
            return ids[key]
    return next(iter(ids.values()), "")


def tenure_str(iso_date: str) -> str:
    """Render tenure from an ISO start date as 'N yr M mo'.

    Accepts 'YYYY-MM-DD' (optionally with a time suffix). Returns "" on parse
    failure or empty input.
    """
    if not iso_date:
        return ""
    head = iso_date[:10]
    try:
        start = date.fromisoformat(head)
    except ValueError:
        return ""
    today = date.today()
    if start > today:
        return "0 yr 0 mo"
    months = (today.year - start.year) * 12 + (today.month - start.month)
    if today.day < start.day:
        months -= 1
    months = max(months, 0)
    years, rem_months = divmod(months, 12)
    return f"{years} yr {rem_months} mo"


def _first_block(xml: str, tag: str) -> str:
    pattern = rf"<{_PREFIX}{re.escape(tag)}\b.*?</{_PREFIX}{re.escape(tag)}>"
    match = re.search(pattern, xml, re.DOTALL)
    return match.group(0) if match else ""


# ---------------------------------------------------------------------------
# Domain parsers
# ---------------------------------------------------------------------------


def parse_employment(xml: str) -> dict[str, Any]:
    """Extract employment fields from a Get_Workers (Employment_Information) body."""
    job_block = _first_block(xml, "Worker_Job_Data") or xml
    return {
        "worker_name": friendly(xml, "Worker_Reference") or xml_first(xml, "Formatted_Name"),
        "position_title": (
            xml_first(job_block, "Business_Title")
            or xml_descriptor(job_block, "Position_Reference")
        ),
        "job_profile": xml_descriptor(job_block, "Job_Profile_Reference"),
        "worker_type": xml_descriptor(job_block, "Worker_Type_Reference"),
        "time_type": xml_descriptor(job_block, "Position_Time_Type_Reference"),
        "hire_date": xml_first(xml, "Hire_Date"),
        "tenure": tenure_str(xml_first(xml, "Hire_Date")),
        "manager": xml_descriptor(xml, "Manager_Reference"),
        "location": xml_descriptor(job_block, "Business_Site_Reference"),
    }


def parse_compensation(xml: str) -> dict[str, Any]:
    """Extract base pay from a Get_Workers (Compensation) body."""
    comp_block = _first_block(xml, "Compensation_Data") or xml
    return {
        "amount": xml_first(comp_block, "Amount"),
        "currency": xml_descriptor(comp_block, "Currency_Reference")
        or xml_first(comp_block, "Currency"),
        "frequency": xml_descriptor(comp_block, "Frequency_Reference"),
        "pay_rate": xml_first(comp_block, "Pay_Rate"),
        "effective_date": xml_first(comp_block, "Effective_Date"),
    }


def parse_benefits(xml: str) -> list[dict[str, Any]]:
    """Extract enrolled benefit plans from a Get_Workers (Benefit_Enrollments) body."""
    enrollments: list[dict[str, Any]] = []
    pattern = (
        rf"<{_PREFIX}Benefit_Enrollment\b.*?</{_PREFIX}Benefit_Enrollment>"
    )
    for block in re.findall(pattern, xml, re.DOTALL):
        enrollments.append(
            {
                "plan": xml_descriptor(block, "Benefit_Plan_Reference"),
                "coverage": xml_descriptor(block, "Coverage_Reference")
                or xml_first(block, "Coverage_Amount"),
                "employee_cost": xml_first(block, "Employee_Contribution_Amount"),
                "employer_cost": xml_first(block, "Employer_Contribution_Amount"),
            }
        )
    return enrollments
