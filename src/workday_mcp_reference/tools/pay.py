"""Tool module: ``workday_pay`` — compensation views + one-time payment.

Follows the same pattern as the exemplar :mod:`workday_mcp_reference.tools.me`:

    - get a client via ``tools.get_client()`` (never touch tokens directly)
    - resolve the caller's WID via ``tools.resolve_me_wid(client)``
    - call REST (``client.post``) and/or SOAP (``client.soap_get_workers`` /
      ``client.soap_post``)
    - unwrap the uniform envelope; format the success path with a domain
      formatter and the failure path with ``result_to_text``
    - keep the public tool function thin; dispatch to private ``_pay_*`` helpers
    - expose ``register(mcp)``

Compensation READS use SOAP Get_Workers with the ``Compensation`` Response_Group
and ``parsers.parse_compensation``. The WRITE actions initiate a one-time payment
either through the Compensation REST surface or, when REST is forbidden (403),
through the Compensation SOAP service as a fallback.

CONFIGURING PAYMENTS
--------------------
No plan id or currency WID is hardcoded anywhere in this module. Both come from
:mod:`workday_mcp_reference.config`:

    - ``PAYMENT_PLAN_ID``  (env ``PAYMENT_PLAN_ID``)  — the One-Time Payment Plan
      WID in YOUR tenant. Empty by default, so the payment actions refuse to run
      until it is set.
    - ``PAYMENT_CURRENCY`` (env ``PAYMENT_CURRENCY``) — ISO currency code, default
      ``USD``.

Set these in the environment before enabling the payment actions.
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
    format_compensation,
    result_to_text,
)

logger = logging.getLogger(__name__)

__all__ = ["register"]

PayAction = Literal[
    "my_compensation",
    "worker_compensation",
    "request_payment",
    "request_payment_soap",
]

# SOAP Get_Workers Response_Group used by the compensation read actions.
_COMPENSATION_GROUPS = ["Compensation"]

# Compensation REST: initiate a one-time payment for a worker.
_REQUEST_PAYMENT_PATH = "/workers/{worker_id}/requestOneTimePayment"

# Compensation SOAP operation used by the REST-403 fallback.
_REQUEST_PAYMENT_ACTION = "Request_One-Time_Payment"

# HTTP status that triggers the SOAP fallback suggestion for REST payments.
_FORBIDDEN = 403

_NO_CALLER = "Could not resolve your worker record from /workers/me."
_NO_WORKER_ID = "A worker_id (WID) is required for this action."
_NO_PLAN_ID = (
    "PAYMENT_PLAN_ID is not configured. Set the PAYMENT_PLAN_ID environment "
    "variable to your tenant's One-Time Payment Plan WID before initiating "
    "payments."
)


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    def workday_pay(
        action: PayAction,
        worker_id: str = "",
        amount: str = "",
        reason: str = "",
    ) -> str:
        """Compensation views and one-time payment initiation.

        action:
            my_compensation      - the caller's base pay via SOAP Get_Workers
            worker_compensation  - base pay for a given worker_id (WID) via SOAP
            request_payment      - initiate a one-time payment via Compensation REST
            request_payment_soap - initiate a one-time payment via Compensation SOAP
                                   (fallback when REST returns HTTP 403)
        worker_id: target worker WID (required for worker_compensation and both
            request_payment actions; ignored for my_compensation).
        amount: payment amount as a decimal string, e.g. "500.00"
            (required for the request_payment actions).
        reason: optional free-text comment recorded on the payment request.
        """
        client = get_client()
        dispatch = {
            "my_compensation": lambda: _pay_my_compensation(client),
            "worker_compensation": lambda: _pay_worker_compensation(client, worker_id),
            "request_payment": lambda: _pay_request_payment(client, worker_id, amount, reason),
            "request_payment_soap": lambda: _pay_request_payment_soap(client, worker_id, amount, reason),
        }
        handler = dispatch.get(action)
        if handler is None:  # defensive; Literal should prevent this
            return f"Unknown action: {action}"
        return handler()


# ---------------------------------------------------------------------------
# Compensation reads (SOAP Get_Workers -> parse_compensation)
# ---------------------------------------------------------------------------


def _pay_my_compensation(client: WorkdayClient) -> str:
    wid = resolve_me_wid(client)
    if not wid:
        return _NO_CALLER
    return _compensation_for_wid(client, wid)


def _pay_worker_compensation(client: WorkdayClient, worker_id: str) -> str:
    if not worker_id:
        return _NO_WORKER_ID
    return _compensation_for_wid(client, worker_id)


def _compensation_for_wid(client: WorkdayClient, worker_wid: str) -> str:
    xml = client.soap_get_workers(worker_wid, include_groups=_COMPENSATION_GROUPS)
    comp = parsers.parse_compensation(xml)
    return format_compensation(comp)


# ---------------------------------------------------------------------------
# One-time payment (write) — REST
# ---------------------------------------------------------------------------


def _pay_request_payment(
    client: WorkdayClient,
    worker_id: str,
    amount: str,
    reason: str,
) -> str:
    guard = _validate_payment_inputs(worker_id, amount)
    if guard:
        return guard
    path = _REQUEST_PAYMENT_PATH.format(worker_id=worker_id)
    body = _build_rest_payment_body(amount, reason)
    envelope = client.post(path, json_body=body, base=config.BASE_COMPENSATION)
    if not envelope.get("ok"):
        return _payment_error_text(envelope)
    return _format_payment_result(worker_id, amount, envelope["data"])


def _build_rest_payment_body(amount: str, reason: str) -> dict[str, Any]:
    """One-time payment REST payload.

    The plan and currency are taken from config (never hardcoded). Workday
    expects reference objects with an ``id`` (a WID) here:

        - ``onetimePaymentPlan.id`` -> config.PAYMENT_PLAN_ID
        - ``currency.id``           -> config.PAYMENT_CURRENCY

    Some tenants key the currency reference by ISO code rather than WID; if your
    tenant rejects the code, set PAYMENT_CURRENCY to the currency WID instead.
    """
    body: dict[str, Any] = {
        "onetimePaymentPlan": {"id": config.PAYMENT_PLAN_ID},
        "amount": amount,
        "currency": {"id": config.PAYMENT_CURRENCY},
    }
    if reason:
        body["comment"] = reason
    return body


def _payment_error_text(envelope: dict[str, Any]) -> str:
    base = result_to_text(envelope)
    if envelope.get("status") == _FORBIDDEN:
        return (
            f"{base}\n\nCompensation REST refused this payment (HTTP 403). "
            "Retry with action='request_payment_soap' to use the Compensation "
            "SOAP service instead."
        )
    return base


# ---------------------------------------------------------------------------
# One-time payment (write) — SOAP fallback
# ---------------------------------------------------------------------------


def _pay_request_payment_soap(
    client: WorkdayClient,
    worker_id: str,
    amount: str,
    reason: str,
) -> str:
    guard = _validate_payment_inputs(worker_id, amount)
    if guard:
        return guard
    envelope_xml = _build_soap_payment_envelope(client, worker_id, amount, reason)
    response_xml = client.soap_post(
        envelope_xml,
        config.SOAP_COMP_URL,
        action=_REQUEST_PAYMENT_ACTION,
    )
    return _format_soap_payment_result(worker_id, amount, response_xml)


def _build_soap_payment_envelope(
    client: WorkdayClient,
    worker_id: str,
    amount: str,
    reason: str,
) -> str:
    """Build a Request_One-Time_Payment SOAP envelope.

    Reference ids are config-driven, never hardcoded:

        - One_Time_Payment_Plan_Reference ID(type="WID") -> config.PAYMENT_PLAN_ID
        - Currency_Reference ID(type="Currency_ID")       -> config.PAYMENT_CURRENCY

    The reason is attached as a Comment_Data note. If your tenant requires a
    structured reason, change the Currency_Reference type or add a
    One_Time_Payment_Reason_Reference whose ID(type=...) matches your tenant's
    configured reason category (e.g. "One_Time_Payment_Reason_ID").
    """
    token = _soap_oauth_token(client)
    version = config.WORKDAY_COMP_SOAP_VERSION
    plan_id = parsers.dec(config.PAYMENT_PLAN_ID)
    currency = parsers.dec(config.PAYMENT_CURRENCY)
    comment_xml = _soap_comment_block(reason)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
                  xmlns:bsvc="urn:com.workday/bsvc">
  <soapenv:Header>
    <wsse:Security xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">
      <wsse:UsernameToken>
        <wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#OAuth2">{token}</wsse:Password>
      </wsse:UsernameToken>
    </wsse:Security>
  </soapenv:Header>
  <soapenv:Body>
    <bsvc:Request_One-Time_Payment_Request bsvc:version="{version}">
      <bsvc:Request_One-Time_Payment_Data>
        <bsvc:Employee_Reference>
          <bsvc:ID bsvc:type="WID">{worker_id}</bsvc:ID>
        </bsvc:Employee_Reference>
        <bsvc:One-Time_Payment_Data>
          <bsvc:One-Time_Payment_Plan_Reference>
            <bsvc:ID bsvc:type="WID">{plan_id}</bsvc:ID>
          </bsvc:One-Time_Payment_Plan_Reference>
          <bsvc:Amount>{parsers.dec(amount)}</bsvc:Amount>
          <bsvc:Currency_Reference>
            <bsvc:ID bsvc:type="Currency_ID">{currency}</bsvc:ID>
          </bsvc:Currency_Reference>
        </bsvc:One-Time_Payment_Data>{comment_xml}
      </bsvc:Request_One-Time_Payment_Data>
    </bsvc:Request_One-Time_Payment_Request>
  </soapenv:Body>
</soapenv:Envelope>"""


def _soap_comment_block(reason: str) -> str:
    if not reason:
        return ""
    return (
        "\n        <bsvc:Comment_Data>"
        f"\n          <bsvc:Comment>{parsers.dec(reason)}</bsvc:Comment>"
        "\n        </bsvc:Comment_Data>"
    )


def _soap_oauth_token(client: WorkdayClient) -> str:
    """The bearer token the client uses for SOAP UsernameToken/OAuth2 auth.

    ``WorkdayClient`` keeps the token private; ``soap_get_workers`` embeds it for
    us, but the payment envelope is built here, so read it back off the client.
    """
    return getattr(client, "_token", "")


def _format_soap_payment_result(worker_id: str, amount: str, response_xml: str) -> str:
    if _is_soap_error(response_xml):
        return _soap_error_text(response_xml)
    event_id = parsers.friendly(response_xml, "One-Time_Payment_Reference") or parsers.xml_first(
        response_xml, "Request_One-Time_Payment_Event_Reference"
    )
    suffix = f" (event: {event_id})" if event_id else ""
    return (
        f"One-time payment of {amount} {config.PAYMENT_CURRENCY} submitted via SOAP "
        f"for worker {worker_id}{suffix}."
    )


def _is_soap_error(response_xml: str) -> bool:
    if not response_xml:
        return True
    lowered = response_xml.lower()
    return "<error>" in lowered or "fault" in lowered


def _soap_error_text(response_xml: str) -> str:
    fault = parsers.xml_first(response_xml, "faultstring") or parsers.xml_first(
        response_xml, "error"
    )
    detail = fault or response_xml[:2000]
    return f"SOAP payment request failed: {detail}"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _validate_payment_inputs(worker_id: str, amount: str) -> str:
    """Guard clause for the payment write actions. Returns "" when inputs pass."""
    if not config.PAYMENT_PLAN_ID:
        return _NO_PLAN_ID
    if not worker_id:
        return _NO_WORKER_ID
    if not amount:
        return "An amount (e.g. '500.00') is required to initiate a payment."
    return ""


def _format_payment_result(worker_id: str, amount: str, data: dict[str, Any]) -> str:
    reference = data.get("id") or data.get("descriptor") or ""
    suffix = f" (id: {reference})" if reference else ""
    return (
        f"One-time payment of {amount} {config.PAYMENT_CURRENCY} submitted "
        f"for worker {worker_id}{suffix}."
    )
