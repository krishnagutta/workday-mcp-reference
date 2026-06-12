"""Flat configuration module.

All values come from environment variables (loaded via python-dotenv in
``server.main``) with safe, vendor-neutral defaults. Importing this module never
performs I/O beyond reading ``os.environ``.

WHAT YOU NEED IN WORKDAY
------------------------
1. An OAuth 2.0 API Client (Authorization Code Grant). Confidential clients use
   ``WORKDAY_CLIENT_ID`` + ``WORKDAY_CLIENT_SECRET``; public/PKCE clients use the
   client id only. Register the redirect URI to match ``WORKDAY_REDIRECT_URI``.
2. The client must be granted the functional-area scopes your tools touch:
       - Staffing            -> /staffing/* (worker, history)
       - Common              -> /common/*   (worker core, history)
       - Compensation        -> /compensation/* and Compensation SOAP
       - Absence Management   -> /absenceManagement/* (time off)
       - Benefits            -> /benefits/*
       - Business Process    -> /businessProcess/* (inbox tasks)
       - Payroll             -> /payroll/*
       - Human Resources SOAP -> Get_Workers, etc.
       - Reports-as-a-Service -> custom report execution (if RaaS tools enabled)
3. The ``offline_access`` scope (or equivalent) so a refresh token is issued.
"""

from __future__ import annotations

import os

# ---------------------------------------------------------------------------
# Tenant + base hostnames
# ---------------------------------------------------------------------------

# Hostname of the Workday "services" environment (no trailing slash).
WORKDAY_BASE_URL: str = os.environ.get(
    "WORKDAY_BASE_URL", "https://wd2-impl-services1.workday.com"
).rstrip("/")

# Tenant short name that appears in API paths.
WORKDAY_TENANT_ID: str = os.environ.get("WORKDAY_TENANT_ID", "your_tenant")

# ---------------------------------------------------------------------------
# REST API base URLs (Workday "api" surface, per functional area)
#
# Workday's REST APIs are versioned per functional area under
#   {host}/api/{area}/{version}/{tenant}
# The default version segment here is "v1", which is correct for most areas
# at the time of writing; override per-area below if your tenant differs.
# ---------------------------------------------------------------------------

_API_ROOT = f"{WORKDAY_BASE_URL}/api"

# Worker self-service core ("Workday REST API" / Person area).
BASE: str = f"{_API_ROOT}/v1/{WORKDAY_TENANT_ID}"

# Common area: worker core + history.
BASE_COMMON: str = f"{_API_ROOT}/common/v1/{WORKDAY_TENANT_ID}"

# Staffing: positions, job changes.
BASE_STAFFING: str = f"{_API_ROOT}/staffing/v6/{WORKDAY_TENANT_ID}"

# Compensation: salary, total rewards.
BASE_COMPENSATION: str = f"{_API_ROOT}/compensation/v1/{WORKDAY_TENANT_ID}"

# Absence Management: time off balances + requests.
BASE_ABSENCE: str = f"{_API_ROOT}/absenceManagement/v1/{WORKDAY_TENANT_ID}"

# Benefits: enrollment, elections.
BASE_BENEFITS: str = f"{_API_ROOT}/benefits/v1/{WORKDAY_TENANT_ID}"

# Business Process: inbox tasks, approvals.
BASE_BP: str = f"{_API_ROOT}/businessProcess/v1/{WORKDAY_TENANT_ID}"

# Payroll.
BASE_PAYROLL: str = f"{_API_ROOT}/payroll/v1/{WORKDAY_TENANT_ID}"

# Workday Query Language (WQL) endpoint.
BASE_WQL: str = f"{_API_ROOT}/wql/v1/{WORKDAY_TENANT_ID}"

# ---------------------------------------------------------------------------
# SOAP web service endpoints
#
# SOAP services live under {host}/ccx/service/{tenant}/{Service}/{version}.
# Versions differ by service; defaults reflect commonly available versions.
# ---------------------------------------------------------------------------

WORKDAY_HR_SOAP_VERSION: str = os.environ.get("WORKDAY_HR_SOAP_VERSION", "v44.0")
WORKDAY_COMP_SOAP_VERSION: str = os.environ.get("WORKDAY_COMP_SOAP_VERSION", "v46.0")

_SOAP_ROOT = f"{WORKDAY_BASE_URL}/ccx/service/{WORKDAY_TENANT_ID}"

SOAP_HR_URL: str = f"{_SOAP_ROOT}/Human_Resources/{WORKDAY_HR_SOAP_VERSION}"
SOAP_COMP_URL: str = f"{_SOAP_ROOT}/Compensation/{WORKDAY_COMP_SOAP_VERSION}"

# ---------------------------------------------------------------------------
# Reports-as-a-Service (RaaS)
#
# Custom reports are served under:
#   {host}/ccx/service/customreport2/{tenant}/{owner}/{report_name}?format=json
# ---------------------------------------------------------------------------

RAAS_REPORT_OWNER: str = os.environ.get("RAAS_REPORT_OWNER", "")
RAAS_BASE: str = f"{WORKDAY_BASE_URL}/ccx/service/customreport2/{WORKDAY_TENANT_ID}"

# Custom report names. Empty default => the corresponding action is disabled.
# Set each to a report that exists in YOUR tenant.
REPORT_OPEN_POSITIONS: str = os.environ.get("REPORT_OPEN_POSITIONS", "")  # set to your tenant's report
REPORT_BP_AWAITING: str = os.environ.get("REPORT_BP_AWAITING", "")  # set to your tenant's report
REPORT_BP_PENDING: str = os.environ.get("REPORT_BP_PENDING", "")  # set to your tenant's report

# ---------------------------------------------------------------------------
# OAuth 2.0 client + endpoints
# ---------------------------------------------------------------------------

WORKDAY_CLIENT_ID: str = os.environ.get("WORKDAY_CLIENT_ID", "")
WORKDAY_CLIENT_SECRET: str = os.environ.get("WORKDAY_CLIENT_SECRET", "")
WORKDAY_REDIRECT_URI: str = os.environ.get(
    "WORKDAY_REDIRECT_URI", "https://your-host/callback"
)

# Authorization + token endpoints are tenant-scoped under /ccx/oauth2/{tenant}.
WORKDAY_AUTH_URL: str = f"{WORKDAY_BASE_URL}/ccx/oauth2/{WORKDAY_TENANT_ID}/authorize"
WORKDAY_TOKEN_URL: str = f"{WORKDAY_BASE_URL}/ccx/oauth2/{WORKDAY_TENANT_ID}/token"

# ---------------------------------------------------------------------------
# Display / branding (kept neutral)
# ---------------------------------------------------------------------------

# Appended to job titles as " at {EMPLOYER_NAME}" when non-empty. Default '' =>
# no suffix is added anywhere.
EMPLOYER_NAME: str = os.environ.get("EMPLOYER_NAME", "")

# ---------------------------------------------------------------------------
# Payment / currency
# ---------------------------------------------------------------------------

# Workday WID of the payment plan used when initiating payments. Empty default
# => payment-initiating actions must be configured before use.
PAYMENT_PLAN_ID: str = os.environ.get("PAYMENT_PLAN_ID", "")  # set to your tenant's payment plan WID
PAYMENT_CURRENCY: str = os.environ.get("PAYMENT_CURRENCY", "USD")

# ---------------------------------------------------------------------------
# MCP tool gating
# ---------------------------------------------------------------------------


def _parse_enabled_tools(raw: str) -> frozenset[str]:
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


# Comma-separated allowlist. Empty => all registered tools are enabled.
ENABLED_TOOLS: frozenset[str] = _parse_enabled_tools(os.environ.get("ENABLED_TOOLS", ""))

# ---------------------------------------------------------------------------
# Optional infrastructure
# ---------------------------------------------------------------------------

REDIS_URL: str = os.environ.get("REDIS_URL", "")
SLACK_BOT_TOKEN: str = os.environ.get("SLACK_BOT_TOKEN", "")

# ---------------------------------------------------------------------------
# Tracing + public addressing
# ---------------------------------------------------------------------------

OTEL_EXPORTER_OTLP_ENDPOINT: str = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "")

# Externally reachable base URL of THIS server. Empty => derive from request
# headers (Host + X-Forwarded-Proto). When set, it always wins.
PUBLIC_BASE_URL: str = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")

# ---------------------------------------------------------------------------
# Token lifecycle constants
# ---------------------------------------------------------------------------

# Refresh the Workday access token when it is within this many seconds of expiry.
REFRESH_BUFFER_SECONDS: int = 300

# How long an MCP session token (and its bundled Workday tokens) is retained.
TOKEN_TTL_SECONDS: int = 90 * 24 * 60 * 60  # 90 days


def is_tool_enabled(tool_name: str) -> bool:
    """Empty allowlist means every tool is enabled."""
    if not ENABLED_TOOLS:
        return True
    return tool_name in ENABLED_TOOLS
