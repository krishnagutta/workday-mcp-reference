"""Human-readable formatters: envelope/parsed-dict -> text (+ optional HTML).

Text formatters are what MCP tools return by default. The HTML helpers produce
self-contained "artifact" snippets a client may choose to render. All styling
is neutral: a single ``--accent`` CSS variable, no brand colors, no career-ladder
coupling, no third-party vendor names.

Any career-ladder / level enrichment is OPTIONAL and config-driven; it is OFF by
default and intentionally not wired into these formatters.
"""

from __future__ import annotations

import html
from typing import Any

from workday_mcp_reference import config

__all__ = [
    "result_to_text",
    "format_employment",
    "format_compensation",
    "format_benefits",
    "format_total_rewards",
    "format_manager_snapshot",
    "format_inbox_with_context",
]

# Neutral theme. Override via a host stylesheet if desired.
_ACCENT = "#4a6cf7"
_BLUR_CSS_VAR = "--sensitive-blur"


def _employer_suffix() -> str:
    """' at ACME' when EMPLOYER_NAME is set, else ''."""
    if config.EMPLOYER_NAME:
        return f" at {config.EMPLOYER_NAME}"
    return ""


def result_to_text(envelope: dict[str, Any]) -> str:
    """Render a WorkdayClient envelope for the failure case (or echo raw data).

    Tool code generally formats the success ``data`` with a domain formatter and
    only calls this for errors, but it also handles success defensively.
    """
    if envelope.get("ok"):
        data = envelope.get("data", {})
        return _pretty_kv(data) if data else "OK"
    status = envelope.get("status", 0)
    error = envelope.get("error", "unknown error")
    if status == 0:
        return f"Request failed (transport error): {error}"
    return f"Workday returned HTTP {status}: {_stringify(error)}"


# ---------------------------------------------------------------------------
# Domain text formatters
# ---------------------------------------------------------------------------


def format_employment(employment: dict[str, Any]) -> str:
    title = employment.get("position_title", "")
    lines = [
        f"Name: {employment.get('worker_name', '') or '(unknown)'}",
        f"Title: {title}{_employer_suffix() if title else ''}",
    ]
    _append_if(lines, "Job profile", employment.get("job_profile"))
    _append_if(lines, "Worker type", employment.get("worker_type"))
    _append_if(lines, "Time type", employment.get("time_type"))
    _append_if(lines, "Manager", employment.get("manager"))
    _append_if(lines, "Location", employment.get("location"))
    _append_if(lines, "Hire date", employment.get("hire_date"))
    _append_if(lines, "Tenure", employment.get("tenure"))
    return "\n".join(lines)


def format_compensation(comp: dict[str, Any]) -> str:
    amount = comp.get("amount", "")
    currency = comp.get("currency") or config.PAYMENT_CURRENCY
    frequency = comp.get("frequency", "")
    if not amount:
        return "No base compensation data available."
    parts = [f"Base pay: {amount} {currency}".rstrip()]
    if frequency:
        parts.append(f"({frequency})")
    line = " ".join(parts)
    effective = comp.get("effective_date")
    if effective:
        line += f"\nEffective: {effective}"
    return line


def format_benefits(enrollments: list[dict[str, Any]]) -> str:
    if not enrollments:
        return "No active benefit enrollments found."
    lines = ["Benefit enrollments:"]
    for enrollment in enrollments:
        plan = enrollment.get("plan", "(plan)")
        coverage = enrollment.get("coverage", "")
        suffix = f" — {coverage}" if coverage else ""
        lines.append(f"  - {plan}{suffix}")
        ee = enrollment.get("employee_cost")
        if ee:
            lines.append(f"      employee cost: {ee} {config.PAYMENT_CURRENCY}")
    return "\n".join(lines)


def format_manager_snapshot(manager: dict[str, Any], reports: list[dict[str, Any]]) -> str:
    lines = [f"Manager: {manager.get('name', '(unknown)')}"]
    _append_if(lines, "Title", manager.get("title"))
    if reports:
        lines.append(f"Direct reports ({len(reports)}):")
        for report in reports:
            lines.append(f"  - {report.get('name', '(unknown)')}: {report.get('title', '')}".rstrip())
    else:
        lines.append("Direct reports: none")
    return "\n".join(lines)


def format_inbox_with_context(tasks: list[dict[str, Any]]) -> str:
    if not tasks:
        return "Inbox is empty. No tasks awaiting action."
    lines = [f"Inbox ({len(tasks)} task(s)):"]
    for index, task in enumerate(tasks, start=1):
        subject = task.get("subject", "(no subject)")
        step = task.get("step", "")
        due = task.get("due", "")
        line = f"  {index}. {subject}"
        if step:
            line += f" [{step}]"
        if due:
            line += f" (due {due})"
        lines.append(line)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Total rewards (text + optional HTML artifact with blur-by-default toggle)
# ---------------------------------------------------------------------------


def format_total_rewards(
    employment: dict[str, Any],
    comp: dict[str, Any],
    benefits: list[dict[str, Any]],
    as_html: bool = False,
) -> str:
    if not as_html:
        return "\n\n".join(
            [
                "== Total Rewards ==",
                format_employment(employment),
                format_compensation(comp),
                format_benefits(benefits),
            ]
        )
    return _total_rewards_html(employment, comp, benefits)


def _total_rewards_html(
    employment: dict[str, Any],
    comp: dict[str, Any],
    benefits: list[dict[str, Any]],
) -> str:
    title = html.escape(employment.get("position_title", ""))
    name = html.escape(employment.get("worker_name", "") or "(unknown)")
    amount = html.escape(comp.get("amount", "") or "—")
    currency = html.escape(comp.get("currency") or config.PAYMENT_CURRENCY)
    benefit_items = "".join(
        f"<li>{html.escape(b.get('plan', ''))}"
        f"<span class='sensitive'> {html.escape(b.get('employee_cost', '') or '')}</span></li>"
        for b in benefits
    )
    body = f"""
    <h2>Total Rewards</h2>
    <p class="lead">{name}{html.escape(_employer_suffix())} — {title}</p>
    <section class="card">
      <h3>Base pay</h3>
      <p class="amount sensitive">{amount} {currency}</p>
    </section>
    <section class="card">
      <h3>Benefits</h3>
      <ul>{benefit_items or '<li>No active enrollments</li>'}</ul>
    </section>
    <button id="reveal" type="button">Show sensitive values</button>
    """
    script = """
    <script>
      (function () {
        var revealed = false;
        var btn = document.getElementById('reveal');
        if (!btn) return;
        btn.addEventListener('click', function () {
          revealed = !revealed;
          document.body.classList.toggle('revealed', revealed);
          btn.textContent = revealed ? 'Hide sensitive values' : 'Show sensitive values';
        });
      })();
    """
    return _html_wrap("Total Rewards", body, extra_script=script)


# ---------------------------------------------------------------------------
# Shared HTML shell
# ---------------------------------------------------------------------------


def _html_wrap(title: str, body_html: str, extra_script: str = "") -> str:
    """Self-contained HTML artifact with neutral styling.

    Sensitive values carry the ``sensitive`` class and are blurred until the
    user toggles them, using a neutral CSS variable (no brand colors).
    """
    closing_script = "</script>" if extra_script else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{
    --accent: {_ACCENT};
    {_BLUR_CSS_VAR}: blur(6px);
  }}
  body {{
    font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    color: #1f2430;
    margin: 0;
    padding: 1.25rem;
    line-height: 1.5;
  }}
  h2 {{ margin-top: 0; color: var(--accent); }}
  h3 {{ margin: 0 0 .25rem 0; font-size: .95rem; color: #555; }}
  .lead {{ color: #444; }}
  .card {{
    border: 1px solid #e4e7ec;
    border-radius: 8px;
    padding: .75rem 1rem;
    margin: .75rem 0;
  }}
  .amount {{ font-size: 1.4rem; font-weight: 600; }}
  ul {{ margin: .25rem 0; padding-left: 1.1rem; }}
  /* Blur sensitive values by default; reveal when body.revealed is set. */
  .sensitive {{ filter: var({_BLUR_CSS_VAR}); transition: filter .15s ease; }}
  body.revealed .sensitive {{ filter: none; }}
  button {{
    background: var(--accent);
    color: #fff;
    border: none;
    border-radius: 6px;
    padding: .5rem .9rem;
    cursor: pointer;
    font-size: .9rem;
  }}
</style>
</head>
<body>
{body_html}
{extra_script}{closing_script}
</body>
</html>"""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _append_if(lines: list[str], label: str, value: Any) -> None:
    if value:
        lines.append(f"{label}: {value}")


def _pretty_kv(data: dict[str, Any]) -> str:
    return "\n".join(f"{key}: {_stringify(value)}" for key, value in data.items())


def _stringify(value: Any) -> str:
    if isinstance(value, (dict, list)):
        import json

        return json.dumps(value, ensure_ascii=False)
    return str(value)
