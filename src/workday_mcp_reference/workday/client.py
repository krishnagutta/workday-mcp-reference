"""Workday REST + SOAP client.

A thin, explicit transport layer. There are no framework globals and no proxy
headers: the bearer ``token`` and optional ``requester`` are passed in directly.
Every REST call returns a uniform envelope so tool code never has to branch on
``requests`` exceptions:

    success      -> {"ok": True,  "status": int, "data": dict}
    HTTP error   -> {"ok": False, "status": int, "error": <body or text>}
    transport    -> {"ok": False, "status": 0,   "error": str(exc)}

A 401 is special: it raises :class:`WorkdayTokenExpiredError` so the caller can
trigger re-authentication instead of treating it as an ordinary failure.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from typing import Any, Iterator

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from workday_mcp_reference import config
from workday_mcp_reference.auth.token_store import WorkdayTokenExpiredError
from workday_mcp_reference.metrics import get_metrics

logger = logging.getLogger(__name__)

__all__ = ["WorkdayClient", "WorkdayTokenExpiredError", "Envelope"]

# Uniform envelope returned by REST methods.
Envelope = dict[str, Any]

_REQUEST_TIMEOUT_SECONDS = 30
_UNAUTHORIZED = 401

# Header names + content types as constants.
_AUTHORIZATION = "Authorization"
_ACCEPT = "Accept"
_CONTENT_TYPE = "Content-Type"
_JSON_CONTENT = "application/json"
_SOAP_CONTENT = "text/xml; charset=utf-8"
_SOAP_ACTION = "SOAPAction"

# Metric names.
_METRIC_REQUEST = "workday.request"
_METRIC_LATENCY = "workday.request.latency_ms"


# ---------------------------------------------------------------------------
# Shared session (module-level, reused across clients/threads)
# ---------------------------------------------------------------------------

_SESSION: requests.Session | None = None


def _build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "HEAD"],  # never auto-retry mutating verbs
        raise_on_status=False,
    )
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=20, max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _session() -> requests.Session:
    global _SESSION
    if _SESSION is None:
        _SESSION = _build_session()
    return _SESSION


# ---------------------------------------------------------------------------
# Optional OpenTelemetry span (no-op when the SDK / endpoint are absent)
# ---------------------------------------------------------------------------


@contextmanager
def _span(name: str, attributes: dict[str, str]) -> Iterator[None]:
    if not config.OTEL_EXPORTER_OTLP_ENDPOINT:
        yield
        return
    try:
        from opentelemetry import trace
    except ImportError:
        yield
        return
    tracer = trace.get_tracer("workday_mcp_reference")
    with tracer.start_as_current_span(name) as current:
        for key, value in attributes.items():
            current.set_attribute(key, value)
        yield


class WorkdayClient:
    """Per-request Workday client. Construct one per inbound MCP request."""

    def __init__(self, token: str, requester: str | None = None) -> None:
        self._token = token
        # `requester` (typically the caller's email) is informational context for
        # logs/spans only. It is intentionally NOT sent as an HTTP header — the
        # OAuth token already identifies the user, and emailing PII on every call
        # is unnecessary exposure.
        self._requester = requester

    # -- header helpers ----------------------------------------------------

    def _rest_headers(self) -> dict[str, str]:
        return {
            _AUTHORIZATION: f"Bearer {self._token}",
            _ACCEPT: _JSON_CONTENT,
        }

    def _soap_headers(self, action: str) -> dict[str, str]:
        return {
            _CONTENT_TYPE: _SOAP_CONTENT,
            _SOAP_ACTION: action,
        }

    # -- REST verbs --------------------------------------------------------

    def get(self, path: str, base: str | None = None) -> Envelope:
        return self._request("GET", path, base=base)

    def post(self, path: str, json_body: dict[str, Any] | None = None, base: str | None = None) -> Envelope:
        return self._request("POST", path, json_body=json_body, base=base)

    def put(self, path: str, json_body: dict[str, Any] | None = None, base: str | None = None) -> Envelope:
        return self._request("PUT", path, json_body=json_body, base=base)

    def _request(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        base: str | None = None,
    ) -> Envelope:
        base_url = base if base is not None else config.BASE
        url = f"{base_url}{path}"
        metrics = get_metrics()
        started = time.monotonic()
        tags = {"method": method}

        with _span("workday.rest", {"http.method": method, "http.url": url}):
            try:
                response = _session().request(
                    method,
                    url,
                    headers=self._rest_headers(),
                    json=json_body,
                    timeout=_REQUEST_TIMEOUT_SECONDS,
                )
            except requests.RequestException as exc:
                metrics.incr(_METRIC_REQUEST, tags={**tags, "result": "transport_error"})
                logger.warning("workday request transport error: %s %s err=%s", method, url, exc)
                return {"ok": False, "status": 0, "error": str(exc)}

        elapsed_ms = (time.monotonic() - started) * 1000.0
        metrics.timing(_METRIC_LATENCY, elapsed_ms, tags=tags)

        return self._to_envelope(method, url, response, metrics, tags)

    def _to_envelope(
        self,
        method: str,
        url: str,
        response: requests.Response,
        metrics: Any,
        tags: dict[str, str],
    ) -> Envelope:
        status = response.status_code

        if status == _UNAUTHORIZED:
            metrics.incr(_METRIC_REQUEST, tags={**tags, "result": "unauthorized"})
            logger.info("workday returned 401; token likely expired: %s %s", method, url)
            raise WorkdayTokenExpiredError("workday returned 401")

        if status >= 400:
            metrics.incr(_METRIC_REQUEST, tags={**tags, "result": "http_error"})
            logger.warning("workday http error: %s %s status=%s", method, url, status)
            return {"ok": False, "status": status, "error": _safe_body(response)}

        metrics.incr(_METRIC_REQUEST, tags={**tags, "result": "ok"})
        return {"ok": True, "status": status, "data": _safe_json(response)}

    # -- SOAP --------------------------------------------------------------

    def soap_get_workers(self, worker_wid: str, include_groups: list[str]) -> str:
        """Call Human_Resources Get_Workers for one worker; return raw XML.

        ``include_groups`` are Response_Group flags (e.g. "Employment_Information",
        "Compensation", "Benefit_Enrollments"). See parsers.py for the response
        groups this codebase assumes.
        """
        envelope = self._build_get_workers_envelope(worker_wid, include_groups)
        return self.soap_post(envelope, config.SOAP_HR_URL, action="Get_Workers")

    def soap_post(self, envelope: str, soap_url: str, action: str) -> str:
        """POST a SOAP envelope; return the raw XML body (or an XML-ish error string)."""
        metrics = get_metrics()
        started = time.monotonic()
        tags = {"action": action}

        with _span("workday.soap", {"soap.action": action, "http.url": soap_url}):
            try:
                response = _session().post(
                    soap_url,
                    data=envelope.encode("utf-8"),
                    headers=self._soap_headers(action),
                    timeout=_REQUEST_TIMEOUT_SECONDS,
                )
            except requests.RequestException as exc:
                metrics.incr(_METRIC_REQUEST, tags={**tags, "result": "transport_error"})
                logger.warning("workday soap transport error: action=%s err=%s", action, exc)
                return f"<error>{exc}</error>"

        elapsed_ms = (time.monotonic() - started) * 1000.0
        metrics.timing(_METRIC_LATENCY, elapsed_ms, tags={**tags, "kind": "soap"})

        if response.status_code == _UNAUTHORIZED:
            metrics.incr(_METRIC_REQUEST, tags={**tags, "result": "unauthorized"})
            raise WorkdayTokenExpiredError("workday returned 401 on soap call")

        metrics.incr(
            _METRIC_REQUEST,
            tags={**tags, "result": "ok" if response.status_code < 400 else "http_error"},
        )
        return response.text

    def _build_get_workers_envelope(self, worker_wid: str, include_groups: list[str]) -> str:
        version = config.WORKDAY_HR_SOAP_VERSION
        groups_xml = "\n".join(
            f"            <bsvc:Group>{group}</bsvc:Group>" for group in include_groups
        )
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
                  xmlns:bsvc="urn:com.workday/bsvc">
  <soapenv:Header>
    <wsse:Security xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">
      <wsse:UsernameToken>
        <wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#OAuth2">{self._token}</wsse:Password>
      </wsse:UsernameToken>
    </wsse:Security>
  </soapenv:Header>
  <soapenv:Body>
    <bsvc:Get_Workers_Request bsvc:version="{version}">
      <bsvc:Request_References>
        <bsvc:Worker_Reference>
          <bsvc:ID bsvc:type="WID">{worker_wid}</bsvc:ID>
        </bsvc:Worker_Reference>
      </bsvc:Request_References>
      <bsvc:Response_Group>
{groups_xml}
      </bsvc:Response_Group>
    </bsvc:Get_Workers_Request>
  </soapenv:Body>
</soapenv:Envelope>"""


def _safe_json(response: requests.Response) -> dict[str, Any]:
    try:
        parsed = response.json()
    except ValueError:
        return {"raw": response.text}
    if isinstance(parsed, dict):
        return parsed
    return {"data": parsed}


def _safe_body(response: requests.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        text = response.text
        # Avoid returning an unbounded body in an error envelope.
        return text[:2000]
