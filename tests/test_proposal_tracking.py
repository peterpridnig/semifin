"""[S13] proposal tracking tests — src/db lifecycle helpers + propose.py CLI.

Covers the §12 Stage D tracking deliverable: the §8 auto-expire write
(:func:`src.db.expire_stale_proposals`, env-overridable via
``PROPOSAL_EXPIRE_MAX_AGE_DAYS``), the ``proposals`` lifecycle
read/annotate helpers (proposal_get, proposal_set_note) and the
``scripts/propose.py`` subcommands ``list``/``show``/``mark``/``week``
``scripts/propose.py`` subcommands ``list``/``show``/``mark``/``week``
(weekly review → ``notes/experiments.md``). Seeds are relative to the
real clock at test runtime (see the NOW comment below) so the §8
auto-expire and weekly-review assertions hold on any run date.
Deterministic ``now`` injection everywhere; money as decimal strings
when amounts appear (§11); no LLM, no network.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.db import (
    PROPOSAL_STATUSES,
    expire_max_age_days,
    expire_stale_proposals,
    proposal_get,
    proposal_list,
    proposal_set_note,
    proposal_write,
)
from src.db import open as open_db

ROOT = Path(__file__).resolve().parents[1]

# Relative-seed convention (Stage-D review HIGH-1): every timestamp in this
# module is derived from the *real* clock at test runtime (never a pinned
# wall-clock date), so the §8 auto-expire (7 d) and weekly-review ISO-week
# assertions stay valid on any day the suite runs. Where an "old" row must
# be a *different ISO week* than NOW, seed it 10 days back — always a
# previous ISO week, no boundary arithmetic needed.
NOW = datetime.now(UTC).replace(microsecond=0)
NOW_TEXT = NOW.isoformat(timespec="seconds")
OLD_TEXT = (NOW - timedelta(days=10)).isoformat(timespec="seconds")
FRESH_TEXT = (NOW - timedelta(minutes=5)).isoformat(timespec="seconds")
CUTOFF_TEXT = (NOW - timedelta(days=2)).isoformat(timespec="seconds")
WEEK_LABEL = f"{NOW.isocalendar()[0]}-W{NOW.isocalendar()[1]:02d}"


@pytest.fixture()
def conn():
    c = open_db(":memory:")
    yield c
    c.close()


def _write(
    conn,
    ts: str,
    symbol: str = "IFX.DE",
    action: str = "BUY",
    status: str = "open",
    payload: dict | None = None,
) -> int:
    return proposal_write(
        conn,
        ts=ts,
        symbol=symbol,
        action=action,
        horizon="2w",
        confidence=0.62,
        risk_flags=["gap-open"],
        payload=payload,
        status=status,
    )


# --- src/db expiry helpers (§8) ----------------------------------------------------


class TestExpireMaxAgeDays:
    def test_default_is_7(self) -> None:
        assert expire_max_age_days() == 7

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PROPOSAL_EXPIRE_MAX_AGE_DAYS", "3")
        assert expire_max_age_days() == 3

    def test_env_invalid_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PROPOSAL_EXPIRE_MAX_AGE_DAYS", "abc")
        with pytest.raises(ValueError, match="non-negative integer"):
            expire_max_age_days()

    def test_env_negative_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PROPOSAL_EXPIRE_MAX_AGE_DAYS", "-1")
        with pytest.raises(ValueError, match="non-negative integer"):
            expire_max_age_days()


class TestExpireStaleProposals:
    def test_negative_age_raises(self, conn) -> None:
        with pytest.raises(ValueError, match="must be ≥ 0"):
            expire_stale_proposals(conn, NOW, max_age_days=-1)

    def test_boundary_kept_old_expired(self, conn) -> None:
        at_cut = _write(conn, CUTOFF_TEXT)
        before = _write(conn, (NOW - timedelta(days=3)).isoformat(timespec="seconds"))
        expired = expire_stale_proposals(conn, NOW, max_age_days=2)
        assert [r["id"] for r in expired] == [before]
        assert proposal_get(conn, at_cut)["status"] == "open"  # exact cutoff kept
        assert proposal_get(conn, before)["status"] == "expired"

    def test_marks_open_only_and_returns_pre_flip_rows(self, conn) -> None:
        stale_open = _write(conn, OLD_TEXT)
        acted = _write(conn, OLD_TEXT, action="HOLD", status="acted")
        dismissed = _write(conn, OLD_TEXT, status="dismissed")
        superseded = _write(conn, OLD_TEXT, status="superseded")
        fresh = _write(conn, FRESH_TEXT)
        expired = expire_stale_proposals(conn, NOW, max_age_days=2)
        assert [r["id"] for r in expired] == [stale_open]
        assert expired[0]["status"] == "open"  # returned as they were before
        assert expired[0]["symbol"] == "IFX.DE"
        for pid, want in (
            (stale_open, "expired"),
            (acted, "acted"),
            (dismissed, "dismissed"),
            (superseded, "superseded"),
            (fresh, "open"),
        ):
            assert proposal_get(conn, pid)["status"] == want, pid


# --- payload note + lifecycle read helpers -----------------------------------------


def test_proposal_set_note_preserves_payload(conn) -> None:
    pid = _write(
        conn, NOW_TEXT, payload={"proposal": {}, "gate_results": [{"ok": True}]}
    )
    proposal_set_note(conn, pid, "bought partial")
    row = proposal_get(conn, pid)
    payload = json.loads(row["json"])
    assert payload["_note"] == "bought partial"
    assert payload["gate_results"] == [{"ok": True}]


def test_proposal_get_missing_is_none(conn) -> None:
    assert proposal_get(conn, 999) is None


def test_proposal_list_rejects_unknown_status(conn) -> None:
    with pytest.raises(ValueError, match="invalid proposal status"):
        proposal_list(conn, status="closed")


def test_status_tuple_covers_every_lifecycle_value(conn) -> None:
    check = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'proposals'"
    ).fetchone()["sql"]
    assert "CHECK" in check
    for status in PROPOSAL_STATUSES:
        assert status in check
        pid = _write(conn, NOW_TEXT, status=status)
        assert proposal_get(conn, pid)["status"] == status


def test_unknown_status_rejected_by_db_check(conn) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO proposals (ts, symbol, action, horizon, status)"
            " VALUES (?, 'IFX.DE', 'BUY', '2w', 'closed')",
            (NOW_TEXT,),
        )


# --- propose.py CLI (tmp dirs; REPO_ROOT monkeypatched — S09 test pattern) ---------


def _load_propose(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    spec = importlib.util.spec_from_file_location(
        "propose_s13_test", ROOT / "scripts" / "propose.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.REPO_ROOT = tmp_path  # notes/ + results/ land in tmp
    return module


def test_propose_list_default_auto_expires_and_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    stale = _write(conn, OLD_TEXT)
    fresh = _write(conn, NOW_TEXT)
    conn.commit()
    conn.close()
    assert module.main(["list", "--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "auto-expired 1 open proposal(s)" in out
    assert f"{stale:>6}  expired" in out
    assert f"{fresh:>6}  open" in out
    row = proposal_get(open_db(db_path), stale)
    assert row["status"] == "expired"  # expire write persisted to the db file


def test_propose_list_filters_status_symbol_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    ifx = _write(conn, NOW_TEXT, symbol="IFX.DE")
    mxl = _write(conn, NOW_TEXT, symbol="MXL", action="HOLD")
    conn.commit()
    conn.close()
    assert module.main(["list", "--db", str(db_path), "--status", "open"]) == 0
    out = capsys.readouterr().out
    assert f"{ifx:>6}  open" in out and f"{mxl:>6}  open" in out
    assert (
        module.main(["list", "--db", str(db_path), "--symbol", "MXL", "--limit", "5"])
        == 0
    )
    out = capsys.readouterr().out
    assert "MXL" in out and "IFX.DE" not in out
    assert module.main(["list", "--db", str(db_path), "--status", "acted"]) == 0
    assert "no proposals (status=acted)" in capsys.readouterr().out


def test_propose_list_invalid_status_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    with pytest.raises(SystemExit):
        module.main(["list", "--db", str(tmp_path / "state.db"), "--status", "closed"])


def test_propose_show_by_id_then_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    pid = _write(
        conn,
        NOW_TEXT,
        payload={
            "proposal": {"symbol": "IFX.DE", "action": "BUY", "_score": 6.5},
            "gate_results": [
                {"ok": True, "rule_id": "R1", "action": "pass", "message": "ok"}
            ],
        },
    )
    conn.commit()
    conn.close()
    assert module.main(["show", str(pid), "--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert f"id {pid} · status open" in out
    assert "score 6.5" in out and "gates: R1[pass]" in out
    file_line = next(line for line in out.splitlines() if line.startswith("file:"))
    file_path = Path(file_line.split("file: ", 1)[1])
    assert file_path.parent == tmp_path / "results" / "proposals"
    assert not file_path.exists()
    assert file_line.endswith("(missing)")
    # symbol target resolves to the newest row for that symbol (any status)
    assert module.main(["show", "IFX.DE", "--db", str(db_path)]) == 0
    assert f"id {pid} · status open" in capsys.readouterr().out
    assert module.main(["show", "9999", "--db", str(db_path)]) == 1
    assert "no proposal row" in capsys.readouterr().out


def test_propose_show_json_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    pid = _write(conn, NOW_TEXT, payload={"proposal": {"_score": 2.0}})
    conn.commit()
    conn.close()
    assert module.main(["show", str(pid), "--db", str(db_path), "--json"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["id"] == pid and row["status"] == "open"
    assert "_score" in json.loads(row["json"])["proposal"]


def test_propose_mark_acted_with_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    pid = _write(conn, NOW_TEXT)
    conn.commit()
    conn.close()
    assert (
        module.main(
            [
                "mark",
                str(pid),
                "acted",
                "--note",
                "bought 12 @ 35.4",
                "--db",
                str(db_path),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert f"proposal {pid}: open → acted · note: bought 12 @ 35.4" in out
    row = proposal_get(open_db(db_path), pid)
    assert row["status"] == "acted"
    assert json.loads(row["json"])["_note"] == "bought 12 @ 35.4"
    note_file = tmp_path / "notes" / "experiments.md"
    assert note_file.exists()
    text = note_file.read_text(encoding="utf-8")
    iso = NOW.isocalendar()
    assert f"[{iso[0]}-W{iso[1]:02d}] mark #{pid} acted: bought 12 @ 35.4" in text


def test_propose_mark_refuses_auto_closed_without_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    expired = _write(conn, OLD_TEXT)
    superseded = _write(conn, NOW_TEXT, status="superseded")
    acted = _write(conn, NOW_TEXT, status="acted")
    conn.commit()
    conn.close()
    conn2 = open_db(db_path)
    expire_stale_proposals(conn2, NOW, max_age_days=2)
    conn2.commit()
    conn2.close()
    for pid, status in ((expired, "expired"), (superseded, "superseded")):
        rc = module.main(
            [
                "mark",
                str(pid),
                "acted" if status == "expired" else "dismissed",
                "--db",
                str(db_path),
            ]
        )
        assert rc == 1
        out = capsys.readouterr().out
        assert "refusing to mark" in out
        assert f"{status} (§8 auto-closed" in out
        assert proposal_get(open_db(db_path), pid)["status"] == status
    # open/acted transitions are allowed without --force
    assert module.main(["mark", str(acted), "dismissed", "--db", str(db_path)]) == 0
    # --force overrides the auto-closed guard
    assert (
        module.main(
            ["mark", str(expired), "dismissed", "--force", "--db", str(db_path)]
        )
        == 0
    )
    assert proposal_get(open_db(db_path), expired)["status"] == "dismissed"


def test_propose_mark_unknown_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    open_db(db_path).close()
    assert module.main(["mark", "999", "acted", "--db", str(db_path)]) == 1
    assert "no proposal row" in capsys.readouterr().out


def test_propose_week_appends_block_with_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    _write(conn, FRESH_TEXT)  # this ISO week → counted
    _write(conn, OLD_TEXT, symbol="MXL")  # last week → NOT counted
    conn.commit()
    conn.close()
    assert module.main(["week", "--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    # the stale last-week row auto-expires (§8) but is NOT counted in the
    # week's proposal counts (its ts predates the week window)
    assert "auto-expired 1 open proposal(s)" in out
    text = (tmp_path / "notes" / "experiments.md").read_text(encoding="utf-8")
    assert f"## Weekly review {WEEK_LABEL}" in text
    assert "- proposals created: 1" in text
    assert "- status: open 1" in text and "acted 1" not in text
    assert "- action counts: BUY 1" in text
    assert "- auto-expired this run: 1" in text
    assert "MXL" not in text


def test_propose_week_iso_override_repeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    _write(conn, "2026-06-05T10:00:00+00:00")  # ISO week 2026-W23
    conn.commit()
    conn.close()
    assert module.main(["week", "--iso", "2026-W23", "--db", str(db_path)]) == 0
    assert module.main(["week", "--iso", "2026-W23", "--db", str(db_path)]) == 0
    text = (tmp_path / "notes" / "experiments.md").read_text(encoding="utf-8")
    assert text.count("## Weekly review 2026-W23") == 2
    assert "proposals created: 1" in text


def test_propose_week_invalid_iso_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="invalid ISO week"):
        module.main(["week", "--iso", "bogus", "--db", str(tmp_path / "state.db")])
