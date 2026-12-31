"""S20 — display clock: user-facing timestamps render in CET/CEST.
Winter = CET (+1), summer = CEST (+2) — zone Europe/Vienna (= Europe/Berlin
offset-wise: both CET/CEST). Storage contracts stay UTC — the
tests below assert that conversions happen only at the render boundary and
that an unparseable/naive ts renders verbatim (display helpers never raise).
"""

from __future__ import annotations

import contextlib
import io
import json as _json
from datetime import UTC, datetime

from scripts import propose
from src.display_time import to_local, ts_local
from src.proposal_render import render


def test_winter_plus_one() -> None:
    assert to_local("2026-12-25T14:29:28Z") == datetime(
        2026, 12, 25, 15, 29, 28, tzinfo=to_local("2026-12-25T14:29:28Z").tzinfo
    )
    assert ts_local("2026-12-25T14:29:28Z") == "2026-12-25T15:29:28CET"


def test_summer_plus_two_ceast_label() -> None:
    assert ts_local("2026-07-15T09:15:00Z") == "2026-07-15T11:15CEST"


def test_offset_form_and_datetime_inputs() -> None:
    assert ts_local("2026-12-28T09:15:00+00:00") == "2026-12-28T10:15CET"
    aware = datetime(2026, 12, 28, 9, 15, tzinfo=UTC)
    assert ts_local(aware) == "2026-12-28T10:15CET"


def test_seconds_kept_only_when_nonzero() -> None:
    assert ts_local("2026-12-28T09:15:30Z") == "2026-12-28T10:15:30CET"
    assert ts_local("2026-12-28T09:15:00Z") == "2026-12-28T10:15CET"


def test_unparseable_and_naive_render_verbatim() -> None:
    assert ts_local("not-a-ts") == "not-a-ts"
    assert ts_local("2026-12-28T09:15:00") == "2026-12-28T09:15:00"  # naive
    assert ts_local(None) == ""


def test_naive_datetime_refused() -> None:
    assert to_local(datetime(2026, 12, 28, 9, 15)) is None


def test_proposal_render_head_uses_local_ts() -> None:
    md = render(
        {
            "symbol": "IFX.DE",
            "action": "BUY",
            "created_ts": "2026-12-25T14:29:28Z",
            "confidence": "0.37",
            "_score": "0.18",
            "targets": [],
        }
    )
    head = md.splitlines()[0]
    assert head == "# Proposal IFX.DE — 2026-12-25T15:29:28CET"


def test_propose_list_and_show_render_local() -> None:
    row = {
        "id": 7,
        "status": "open",
        "action": "BUY",
        "symbol": "IFX.DE",
        "ts": "2026-12-25T14:29:28Z",
        "confidence": 0.37,
        "horizon": None,
        "size_hint": None,
        "risk_flags": None,
        "entry_zone": None,
        "stop": None,
        "target_1": None,
        "target_2": None,
        "json": _json.dumps({"proposal": {}}),
    }
    conn = _fake_conn([row])
    args = propose._parse_args(["list", "--no-expire", "--limit", "5"])
    propose.run_list(conn, args)  # would raise if the ts crashed formatting
    captured = _stdout_of(lambda: propose.run_list(conn, args))
    assert "2026-12-25T15:29:28CET" in captured
    show_args = propose._parse_args(["show", "7"])
    shown = _stdout_of(lambda: propose.run_show(conn, show_args))
    assert "created 2026-12-25T15:29:28CET" in shown


# --- tiny stdout/conn helpers (no capsys dependency in this module) --------------


def _stdout_of(fn) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn()
    return buf.getvalue()


class _FakeCursor:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def fetchall(self) -> list[dict]:
        return self._rows

    def fetchone(self) -> dict | None:
        return self._rows[0] if self._rows else None

    def execute(self, *a, **kw) -> _FakeCursor:
        return self


class _FakeConn:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def execute(self, *a, **kw) -> _FakeCursor:
        return _FakeCursor(self._rows)


def _fake_conn(rows: list[dict]):
    return _FakeConn(rows)
