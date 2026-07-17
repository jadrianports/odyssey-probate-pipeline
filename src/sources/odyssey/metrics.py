"""Thread-safe in-process counter registry for parser operational metrics.

Phase 4's `/metrics` endpoint (API-10) surfaces these in Prometheus format;
this module stays a plain, lock-guarded dict of counters and does not add a
Prometheus client dependency -- that formatting is Phase 4's job, not this
one's.

`fallback_hits` counts every D-18 "loud fallback" invocation (the primary
parser found zero parties and the fallback parser was invoked to recover
what it could). `parse_failures` counts every raise out of
`parse_case_detail` (`ParserDriftError` or `IncompleteCaseError`).
"""

from __future__ import annotations

import threading

_DEFAULT_COUNTERS: tuple[str, ...] = ("fallback_hits", "parse_failures")


class MetricsRegistry:
    """A tiny, thread-safe named-counter registry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, int] = {name: 0 for name in _DEFAULT_COUNTERS}

    def increment(self, name: str, **labels: object) -> None:
        """Increment counter `name` by 1.

        `**labels` is accepted but currently unused -- reserved for Phase
        4's Prometheus label dimensions (e.g. per-error-code breakdowns)
        so call sites do not need to change when that lands.
        """
        del labels
        with self._lock:
            self._counters[name] = self._counters.get(name, 0) + 1

    def snapshot(self) -> dict[str, int]:
        """Return a point-in-time copy of every counter's current value."""
        with self._lock:
            return dict(self._counters)

    def reset(self) -> None:
        """Reset every counter to zero. Test-only; not called from production code."""
        with self._lock:
            self._counters = {name: 0 for name in _DEFAULT_COUNTERS}


_registry = MetricsRegistry()


def increment(name: str, **labels: object) -> None:
    _registry.increment(name, **labels)


def snapshot() -> dict[str, int]:
    return _registry.snapshot()


def reset() -> None:
    _registry.reset()
