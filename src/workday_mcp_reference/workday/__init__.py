"""Workday transport + parsing + formatting layer.

    - client.WorkdayClient: REST + SOAP calls returning a uniform envelope
    - parsers: regex-based SOAP XML extraction (no lxml)
    - formatters: envelope -> human-readable text (+ optional HTML artifacts)
"""

from __future__ import annotations

__all__: list[str] = []
