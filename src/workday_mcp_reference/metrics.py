"""Tiny metrics abstraction.

The default implementation is a no-op so the reference server has zero metrics
dependencies. To wire metrics into your own pipeline, implement the ``Metrics``
protocol and call ``set_metrics(your_impl)`` once at startup.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

__all__ = ["Metrics", "NoopMetrics", "get_metrics", "set_metrics"]


@runtime_checkable
class Metrics(Protocol):
    """Minimal statsd-style metrics interface.

    Tags are point tags / labels — dimensions on a metric. Implementations
    should keep tag-value cardinality low (no UUIDs, emails, or timestamps).
    """

    def incr(self, name: str, value: int = 1, tags: dict[str, str] | None = None) -> None: ...

    def timing(
        self, name: str, value_ms: float, tags: dict[str, str] | None = None
    ) -> None: ...

    def gauge(self, name: str, value: float, tags: dict[str, str] | None = None) -> None: ...


class NoopMetrics:
    """Discards every metric. Default implementation."""

    def incr(self, name: str, value: int = 1, tags: dict[str, str] | None = None) -> None:
        return None

    def timing(self, name: str, value_ms: float, tags: dict[str, str] | None = None) -> None:
        return None

    def gauge(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
        return None


_metrics: Metrics = NoopMetrics()


def get_metrics() -> Metrics:
    return _metrics


def set_metrics(impl: Metrics) -> None:
    global _metrics
    _metrics = impl
