"""Fake injectable clock for budget tests (no real time dependence)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

BASE = datetime(2026, 1, 5, 14, 0, 0, tzinfo=UTC)


def fake_clock(start: datetime = BASE, step_seconds: int = 0) -> Callable[[], datetime]:
    """Deterministic clock: each call advances `step_seconds`."""
    cur = start

    def now() -> datetime:
        nonlocal cur
        t = cur
        cur = cur + timedelta(seconds=step_seconds)
        return t

    return now
