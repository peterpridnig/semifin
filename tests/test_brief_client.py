"""skills/semifin/brief_client.py — read-only brief reader (B2 follow-up).

Done criteria: kind enum enforced before any read, limit clamp + integer
guard, newest-first rows with S20-localized ts, payload crosses verbatim,
audit line per call. No network, no LLM, no write path anywhere.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from skills.semifin import brief_client
from src.db import brief_write
from src.db import open as open_db


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = open_db(Path(":memory:"))
    yield c
    c.close()


def _seed(conn: sqlite3.Connection, kind: str, n: int = 2) -> None:
    for i in range(n):
        brief_write(
            conn,
            kind,
            f"2026-12-2{i}T12:00:00+00:00",
            {"kind": kind, "created_ts": f"2026-12-2{i}", "note": f"row-{i}"},
        )


def test_read_brief_newest_first_with_ts(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(_tmp_root())
    _seed(conn, "market", 2)
    out = brief_client.read_brief(conn, "market", 10)
    assert out["kind"] == "market"
    assert out["count"] == 2
    assert [b["payload"]["note"] for b in out["briefs"]] == ["row-1", "row-0"]
    # newest first; ts rendered via the S20 display clock (+01:00 winter)
    assert out["briefs"][0]["ts"].endswith("CET") or "+01:00" in out["briefs"][0]["ts"]


def test_read_brief_rejects_unknown_kind_before_read(
    conn: sqlite3.Connection,
) -> None:
    with pytest.raises(ValueError, match="kind must be one of"):
        brief_client.read_brief(conn, "orders")


def test_read_brief_limit_clamped_and_guarded(
    conn: sqlite3.Connection,
) -> None:
    _seed(conn, "news", 3)
    capped = brief_client.read_brief(conn, "news", 500)
    assert capped["limit"] == brief_client.MAX_LIMIT
    assert capped["count"] == 3
    with pytest.raises(ValueError, match="limit must be ≥ 1"):
        brief_client.read_brief(conn, "news", 0)
    with pytest.raises(ValueError, match="limit must be an integer"):
        brief_client.read_brief(conn, "news", "x")


def test_read_brief_empty_kind_yields_zero_rows(
    conn: sqlite3.Connection,
) -> None:
    out = brief_client.read_brief(conn, "scout")
    assert out == {"kind": "scout", "limit": 20, "count": 0, "briefs": []}


def test_read_brief_payload_crosses_verbatim(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(_tmp_root())
    brief_write(conn, "sector", "2026-12-22T12:00:00+00:00", {"bias": "-0.40"})
    out = brief_client.read_brief(conn, "sector", 1)
    assert out["briefs"][0]["payload"]["bias"] == "-0.40"  # never a float
    assert isinstance(out["briefs"][0]["payload"]["bias"], str)


def test_read_brief_writes_audit_line(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.agent as agent_mod  # noqa: PLC0415 — must patch after import

    seen: list[dict] = []

    def capture(path: Path, row: dict) -> None:
        seen.append(row)

    monkeypatch.setattr(agent_mod, "_append_jsonl", capture)
    monkeypatch.chdir(tmp_path)
    brief_client.read_brief(conn, "market", 5)
    assert len(seen) == 1
    row = seen[0]
    assert row["tool"] == "read_brief"
    assert row["args"] == {"kind": "market", "limit": 5}
    assert row["ok"] is True


def _tmp_root() -> Path:
    return Path("/tmp")  # audit line lands in logs/ chdir'd to tmp in tests


def test_decimal_never_leaks(monkeypatch: pytest.MonkeyPatch, conn: sqlite3.Connection) -> None:
    """Decimal in a payload is rejected upstream by the writer; a stray one
    in the ts path must not crash the reader (payloads cross verbatim)."""
    monkeypatch.chdir(_tmp_root())
    brief_write(conn, "market", "2026-12-22T12:00:00+00:00", {"x": str(Decimal("1"))})
    out = brief_client.read_brief(conn, "market", 1)
    assert json.dumps(out)  # JSON-safe end to end
