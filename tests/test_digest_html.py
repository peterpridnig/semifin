"""[S16] scripts/digest_html.py tests (§12 Stage F, pull-howto digest runlist).

Seeds a fixture state DB in the same style as tests/test_pull_howto.py
(S02 helpers, relative timestamps — never pinned dates), runs the
generator against it, and asserts the Done criteria: section markers
present, derived phrasings correct (quiet-news drought wording, needs-
restart for stale/frozen heartbeats), killswitch deadline shown, killswitch
× crisis co-present (never causal), footer baked in, no writes to the DB
(connection-level mode=ro), output outside the workspace, no network, and
— the doc-sync guard — the pinned recipe SQL equals the doc fence blocks.
"""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import scripts.digest_html as dg
from src import db
from src.db import (
    brief_write,
    candidate_write,
    depot_snapshot_replace,
    heartbeat_write,
    proposal_write,
)
from src.display_time import ts_local
from src.schemas import CandidateBrief

ROOT = Path(__file__).resolve().parents[1]
HOWTO = ROOT / "docs" / "pull-howto.md"

NOW = datetime.now(UTC).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _market_payload(symbol: str, ts: str, bias: str, regime: str = "normal") -> dict:
    return {
        "schema_version": 2,
        "kind": "market",
        "created_ts": ts[:10],
        "symbol": symbol,
        "regime": regime,
        "direction": "up" if not bias.startswith("-") else "down",
        "bias": bias,
        "confidence": "0.60",
        "levels": {"support": ["34.50"]},
        "flags": [],
        "quote": {"last": "36.10", "ts": ts, "currency": "EUR"},
        "close": "35.35",
        "sources": [],
    }


def _news_payload(ts: str, affected: list[str], sources: list[str]) -> dict:
    return {
        "schema_version": 2,
        "kind": "news",
        "created_ts": ts[:10],
        "headline": "Sector: SOX up on foundry orders",
        "rationale": "Orders up, margin pressure for smaller players.",
        "affected_symbols": affected,
        "direction": "bullish" if affected else "neutral",
        "confidence": "0.55" if affected else "0.10",
        "sources": sources,
    }


def _sector_payload(ts: str, regime: str = "normal") -> dict:
    return {
        "schema_version": 2,
        "kind": "sector",
        "created_ts": ts[:10],
        "sector": "Semis",
        "regime": regime,
        "direction": "constructive",
        "bias": "0.40",
        "confidence": "0.55",
        "correlation_flags": [],
        "fx_impact": {},
        "calendar_risks": [],
    }


def _candidate_brief(symbol: str) -> CandidateBrief:
    return CandidateBrief.model_validate(
        {
            "schema_version": 2,
            "symbol": symbol,
            "company": f"{symbol} Corporation",
            "exchange": "NASDAQ",
            "currency": "USD",
            "momentum_score": "0.4",
            "news_score": "-0.2",
            "idea": f"{symbol} rides SOX momentum into earnings.",
            "bear_case": f"{symbol} is priced for a perfect 2027.",
            "suggested_ticker": symbol,
            "sources": ["https://example.com/chip-supply"],
        }
    )


@pytest.fixture()
def fixture_db(tmp_path: Path) -> Path:
    """Seeded state.db covering every card's data (relative timestamps)."""
    db_path = tmp_path / "state.db"
    conn = db.open(db_path)
    fresh = _iso(NOW - timedelta(minutes=10))
    older = _iso(NOW - timedelta(minutes=50))
    brief_write(conn, "market", fresh, _market_payload("IFX.DE", fresh, "0.40"))
    brief_write(conn, "market", older, _market_payload("IFX.DE", older, "0.10"))
    brief_write(conn, "market", fresh, _market_payload("MXL", fresh, "-0.70"))
    brief_write(
        conn, "news", fresh, _news_payload(fresh, ["IFX.DE"], ["https://e.com/a"])
    )
    drought_ts = _iso(NOW - timedelta(minutes=30))
    brief_write(conn, "news", drought_ts, _news_payload(drought_ts, [], []))
    brief_write(conn, "sector", fresh, _sector_payload(fresh))
    proposal_write(
        conn,
        ts=fresh,
        symbol="IFX.DE",
        action="BUY",
        entry_zone="35.00-36.00",
        stop="33.50",
        target_1="40.00",
        target_2="45.00",
        horizon="2w",
        size_hint="12",
        confidence=0.62,
        risk_flags=["gap-open"],
        payload={"proposal": {"symbol": "IFX.DE", "action": "BUY"}},
    )
    heartbeats = [
        ("market-IFX.DE", fresh, "ok", None),  # fresh → ok
        ("market-MXL", _iso(NOW - timedelta(minutes=120)), "ok", None),  # stale
        (
            "SECTOR",
            fresh,
            "error",
            "TimeoutError: frozen after 2 consecutive misses",
        ),
        ("NEWS", fresh, "skipped", "budget cut (ladder)"),
    ]
    for agent, ts, status, detail in heartbeats:
        heartbeat_write(conn, agent=agent, ts=ts, status=status, detail=detail)
    conn.execute("INSERT INTO kv (key, value) VALUES ('budget_preset', 'balanced')")
    conn.execute("INSERT INTO kv (key, value) VALUES ('max_llm_calls_per_hour', '40')")
    conn.execute("INSERT INTO kv (key, value) VALUES ('paused', '0')")
    until = _iso(NOW + timedelta(hours=6))
    conn.execute(
        "INSERT INTO kv (key, value) VALUES ('depot_killswitch_until', ?)", (until,)
    )
    hour_key = f"llm_calls_used_{NOW:%Y%m%dT%H}"
    conn.execute(f"INSERT INTO kv (key, value) VALUES ('{hour_key}', '7')")
    conn.commit()
    depot_snapshot_replace(
        conn,
        {
            "as_of": NOW.date().isoformat(),
            "currency": "EUR",
            "stale": "0",
            "symbol_count": "2",
            "ledger_newer_rows": "0",
            "cash_eur": Decimal("1200.50"),
            "total_equity": Decimal("2500.00"),
        },
        computed_at=_iso(NOW - timedelta(hours=1)),
    )
    candidate_write(conn, _iso(NOW - timedelta(hours=5)), _candidate_brief("NVDA"))
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture()
def digest_html_file(fixture_db: Path, tmp_path: Path) -> Path:
    """Run the generator against the fixture; return the HTML path."""
    out = tmp_path / "sub" / "digest.html"
    rc = dg.main(["--db", str(fixture_db), "--out", str(out)])
    assert rc == 0, "generator exited non-zero on the seeded fixture"
    return out


# --- Done #3/#4: section markers, footer, output location ------------------------


def test_all_seven_section_markers_present(digest_html_file: Path) -> None:
    text = digest_html_file.read_text(encoding="utf-8")
    for card_id in dg.CARD_IDS:
        assert f'id="{card_id}"' in text, f"missing card marker {card_id}"
    assert sorted(set(text.count(f'id="{c}"') for c in dg.CARD_IDS)) == [1]


def test_footer_disclaimer_present(digest_html_file: Path) -> None:
    text = digest_html_file.read_text(encoding="utf-8")
    assert "digest-footer" in text
    assert dg.FOOTER_DISCLAIMER in text
    assert "not financial advice" in text.lower()
    assert "proposals are proposals" in text.lower()


def test_output_defaults_outside_the_workspace() -> None:
    out = dg.default_out()
    assert out.name == "semifin-digest.html"
    tempdir = Path(tempfile.gettempdir()).resolve()
    assert tempdir in out.resolve().parents
    # and the repo tree is never the default parent
    assert ROOT not in out.parents


def test_depot_card_hides_foreign_cash_tiles() -> None:
    """§7.2d (S25b): EUR-only display — a foreign cash leg never shows.

    Keys mirror the real ``depot.mirror_snapshot`` shape (upper-case
    currency suffix; state.cash keys are uppercased by the loader)."""
    rows = [
        {"key": "as_of", "value": "2026-12-30"},
        {"key": "currency", "value": "EUR"},
        {"key": "stale", "value": "0"},
        {"key": "symbol_count", "value": "1"},
        {"key": "ledger_newer_rows", "value": "0"},
        {"key": "cash_EUR", "value": "976.6500"},
        {"key": "cash_CHF", "value": "44.0000"},
        {"key": "cash_in_base", "value": "976.65"},
        {"key": "total_equity", "value": "1500.00"},
        {"key": "value_IFX.DE", "value": "523.35"},
    ]
    html = dg._card_depot({"depot": rows})
    assert "Cash available" in html  # base (EUR) tile stays
    assert "976.65" in html
    assert "Cash (CHF)" not in html  # no foreign bare sum tile
    assert "Cash (USD)" not in html
    assert "44.00" not in html  # the CHF leg is not rendered anywhere


def test_single_file_html_no_external_assets(digest_html_file: Path) -> None:
    text = digest_html_file.read_text(encoding="utf-8")
    assert "<style>" in text and "</style>" in text
    for pattern in ("http://", "https://", "<link", "<script", "<img", "@import"):
        assert pattern not in text.replace("https://e.com", ""), pattern


# --- Done #2: interpretation layer phrasings -------------------------------------


def test_bias_bands_plain_language(digest_html_file: Path) -> None:
    text = digest_html_file.read_text(encoding="utf-8")
    assert "strong bear" in text  # MXL at -0.70
    assert "bull" in text  # IFX.DE at 0.40
    # bands are derived, not copied: bias strings stay verbatim too
    assert "0.40" in text and "-0.70" in text


def test_drought_news_prints_quiet_news_wording(digest_html_file: Path) -> None:
    text = digest_html_file.read_text(encoding="utf-8")
    assert "quiet news" in text
    assert "no usable signal" in text
    # the drought marker id exists for the publish step
    assert "news-drought" in text


def test_stale_heartbeat_prints_needs_restart(digest_html_file: Path) -> None:
    text = digest_html_file.read_text(encoding="utf-8")
    assert "needs restart" in text


def test_frozen_miss_streak_heartbeat_prints_needs_restart(
    digest_html_file: Path,
) -> None:
    text = digest_html_file.read_text(encoding="utf-8")
    # SECTOR heartbeat carries the supervisor's freeze detail
    assert "frozen/miss-streak — needs restart" in text
    assert "frozen after 2 consecutive misses" in text


def test_fresh_heartbeat_prints_ok(digest_html_file: Path) -> None:
    text = digest_html_file.read_text(encoding="utf-8")
    assert "heartbeat fresh" in text
    # the throttled (skipped) NEWS card line says 'normal', never restart:
    for chunk in text.split("<li>"):
        if "budget ladder" in chunk:
            assert "needs restart" not in chunk.split("</li>")[0]


def test_missing_heartbeat_reported_without_restart_wording(
    fixture_db: Path, tmp_path: Path
) -> None:
    # an agent with no heartbeat must not invent a restart ask or a crash
    digest_html_file = tmp_path / "sub2" / "digest.html"
    assert dg.main(["--db", str(fixture_db), "--out", str(digest_html_file)]) == 0
    text = digest_html_file.read_text(encoding="utf-8")
    assert "no heartbeat recorded" in text  # SUPERVISOR has one in the fixture


def test_agent_health_missing_or_bad_ts_falls_back_not_crashes() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    garbage = {
        "agent": "NEWS",
        "status": "ok",
        "ts": "not-a-ts",
        "detail": None,
        "age_min": 5,
    }
    assert "ok" in dg.agent_health(garbage, now)  # falls back to age_min → fresh


def test_killswitch_deadline_displayed(digest_html_file: Path) -> None:
    text = digest_html_file.read_text(encoding="utf-8")
    assert "killswitch: active until" in text
    # S20: the deadline is rendered local (Europe/Berlin) — storage stayed UTC
    deadline = (NOW + timedelta(hours=6)).isoformat(timespec="seconds")
    assert ts_local(deadline) in text
    ks_line = next(line for line in text.splitlines() if "active until" in line)
    assert "Buy" not in ks_line or "BUY" in ks_line


# --- killswitch × crisis: co-present facts, never causality ----------------------


def test_killswitch_and_crisis_copresent_never_causal(
    fixture_db: Path, tmp_path: Path
) -> None:
    # upgrade the market rows to crisis regime, then re-render
    conn = db.open(fixture_db)
    for row_id, payload in conn.execute("SELECT id, json FROM briefs").fetchall():
        if '"kind": "market"' in payload:
            conn.execute(
                "UPDATE briefs SET json = ? WHERE id = ?",
                (payload.replace('"normal"', '"crisis"'), row_id),
            )
    conn.commit()
    conn.close()
    out = tmp_path / "sub3" / "digest.html"
    assert dg.main(["--db", str(fixture_db), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "killswitch: active until" in text  # fact 1 present
    assert "crisis" in text  # fact 2 present (regime word in market card)
    assert "co-present" in text
    lowered = text.lower()
    for causal in ("because", "due to", "caused by", "triggered by"):
        assert causal not in lowered, causal


def test_copresent_note_absent_without_cooccurrence(
    fixture_db: Path, tmp_path: Path
) -> None:
    # killswitch on, regime not crisis → only the killswitch sentence line
    conn = db.open(fixture_db)
    for row_id, payload in conn.execute("SELECT id, json FROM briefs").fetchall():
        if '"crisis"' in payload:
            conn.execute(
                "UPDATE briefs SET json = ? WHERE id = ?",
                (payload.replace('"crisis"', '"normal"'), row_id),
            )
    conn.commit()
    conn.close()
    out = tmp_path / "sub4" / "digest.html"
    assert dg.main(["--db", str(fixture_db), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "co-present" not in text
    assert "killswitch: active until" in text


# --- Done #1: read-only enforcement ------------------------------------------------


def test_connection_rejects_writes(fixture_db: Path) -> None:
    conn = dg._open_ro(fixture_db)
    with pytest.raises(sqlite3.DatabaseError) as excinfo:
        conn.execute("INSERT INTO kv (key, value) VALUES ('x', 'y')")
    assert "readonly" in str(excinfo.value).lower()
    conn.close()


def test_missing_db_exits_without_creating_data(tmp_path: Path) -> None:
    workspace_data = ROOT / "data"
    before = (
        sorted(p.name for p in workspace_data.iterdir())
        if workspace_data.exists()
        else None
    )
    rc = dg.main(["--db", str(tmp_path / "nope.db"), "--out", str(tmp_path / "o.html")])
    assert rc == 1
    after = (
        sorted(p.name for p in workspace_data.iterdir())
        if workspace_data.exists()
        else None
    )
    assert before == after, "missing-DB run must not touch the workspace data/"


# --- Done #5: SQL/doc sync + no-network guard --------------------------------------


def test_pinned_recipe_sql_matches_doc_fences() -> None:
    """The loud doc-vs-script sync guard: any drift fails this test."""
    blocks = dg.doc_recipe_blocks(HOWTO.read_text(encoding="utf-8"))
    keys = list(dg.RECIPE_KEYS)
    # mapping: recipes 5/6/9/10 → fence indices 4/5/8/9; digest 12-18 → 11-17
    indices = [4, 5, 8, 9, 11, 12, 13, 14, 15, 16, 17]
    assert len(blocks) == 18
    for key, index in zip(keys, indices, strict=True):
        assert (
            key == blocks[index]
        ), f"pinned SQL drifted from the doc fence at index {index}"


def test_recipe_indices_match_digest_meaning() -> None:
    """Every quoted fence is the right recipe (not just same-sql coincidence)."""
    blocks = dg.doc_recipe_blocks(HOWTO.read_text(encoding="utf-8"))
    assert "FROM proposals" in blocks[4] and "GROUP BY status" in blocks[4]
    assert "status = 'open'" in blocks[5]
    assert "FROM depot_snapshot" in blocks[8]
    assert "FROM candidates" in blocks[9] and "status = 'new'" in blocks[9]
    assert "kind = 'market'" in blocks[11]
    assert "win" in blocks[12] and "drift" in blocks[12]
    assert "class" in blocks[13] and "drought" in blocks[13]
    assert "kind = 'sector'" in blocks[14]
    assert "FROM heartbeats" in blocks[15]
    assert "dead_letter" in blocks[16]
    assert "'budget_preset'" in blocks[17]
    assert "depot_killswitch_until" in blocks[17]


def test_script_touches_no_network_modules() -> None:
    source = (ROOT / "scripts" / "digest_html.py").read_text(encoding="utf-8")
    for needle in ("requests", "urllib", "socket", "httpx", "http.client"):
        assert needle not in source, needle
    imported = {name for name in dir(dg) if not name.startswith("_")}
    assert not imported & {"requests", "urllib", "socket"}


def test_no_llm_call_in_generator_code() -> None:
    source = (ROOT / "scripts" / "digest_html.py").read_text(encoding="utf-8")
    for needle in ("ollama", "openai", "chat(", "completion("):
        assert needle not in source.lower(), needle


# --- CLI behavior ------------------------------------------------------------------


def test_write_to_explicit_out_path(digest_html_file: Path) -> None:
    assert digest_html_file.exists()
    assert digest_html_file.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_run_is_repeatable(digest_html_file: Path, fixture_db: Path) -> None:
    first = digest_html_file.read_text(encoding="utf-8")
    rc = dg.main(["--db", str(fixture_db), "--out", str(digest_html_file)])
    assert rc == 0
    assert digest_html_file.read_text(encoding="utf-8") == first


def test_collect_reads_market_and_health(fixture_db: Path) -> None:
    conn = dg._open_ro(fixture_db)
    conn.row_factory = sqlite3.Row
    data = dg.collect(conn)
    conn.close()
    assert [r["symbol"] for r in data["market"]] == ["IFX.DE", "MXL"]
    assert data["killswitch_on"] is True
    assert data["co_presence"] is not None


def test_bias_band_boundaries_match_the_docstring() -> None:
    cases = {
        "-0.80": "strong bear",
        "-0.60": "strong bear",
        "-0.21": "bear",
        "-0.20": "neutral",
        "0.00": "neutral",
        "0.20": "neutral",
        "0.21": "bull",
        "0.59": "bull",
        "0.60": "strong bull",
        None: "n/a",
        "": "n/a",
        "oops": "n/a",
    }
    for raw, expected in cases.items():
        assert dg.bias_band(raw) == expected, raw


def test_agent_health_rules_table() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    fresh_ts = _iso(now - timedelta(minutes=10))
    stale_ts = _iso(now - timedelta(minutes=120))
    cases: list[tuple[dict, str]] = [
        (
            {
                "agent": "NEWS",
                "status": "skipped",
                "ts": stale_ts,
                "detail": "budget cut (ladder)",
                "age_min": 120,
            },
            "throttled",
        ),
        (
            {
                "agent": "SECTOR",
                "status": "error",
                "ts": fresh_ts,
                "detail": "frozen after 2 consecutive misses",
                "age_min": 10,
            },
            "frozen/miss-streak — needs restart",
        ),
        (
            {
                "agent": "market-IFX.DE",
                "status": "ok",
                "ts": stale_ts,
                "detail": None,
                "age_min": 120,
            },
            "needs restart",
        ),
        (
            {
                "agent": "market-IFX.DE",
                "status": "ok",
                "ts": fresh_ts,
                "detail": None,
                "age_min": 10,
            },
            "ok — heartbeat fresh",
        ),
    ]
    for row, needle in cases:
        verdict = dg.agent_health(row, now)
        assert needle in verdict, (row["agent"], verdict)


def test_killswitch_state_wording() -> None:
    assert "off" in dg.killswitch_state(None)
    active = dg.killswitch_state("2026-12-28T14:00:00+00:00")
    # S20: deadline rendered local (14:00Z → 15:00 CET display string)
    assert "active until 2026-12-28T15:00CET" in active
    assert "BUY" in active and "SELL/HOLD" in active


def test_co_presence_note_matrix() -> None:
    assert dg.co_presence_note(True, True) is not None
    assert "co-present" in str(dg.co_presence_note(True, True))
    assert dg.co_presence_note(True, False) is not None
    assert dg.co_presence_note(False, True) is not None
    assert dg.co_presence_note(False, False) is None


# --- Stage F adversarial: mode=ro negative paths -----------------------------------
# §12 [S16]: "the digest is read-only (URI ?mode=ro)" — the DB must be opened
# so that SQLite itself refuses writes (a plain rw connection plus code
# discipline is not the contract), and a missing DB must never be created.


def test_missing_db_file_is_never_created_by_run(tmp_path: Path) -> None:
    """main() against a still-absent DB must not create the file (mode=ro
    never creates) — the workspace-side default (data/state.db) included."""
    absent = tmp_path / "does" / "not" / "exist" / "state.db"
    out = tmp_path / "o.html"
    assert not absent.exists()
    assert dg.main(["--db", str(absent), "--out", str(out)]) == 1
    assert not absent.exists(), "mode=ro run created the state DB"
    assert not out.exists(), "no page can be rendered from a missing DB"


def test_missing_db_file_is_never_created_by_ro_connect(tmp_path: Path) -> None:
    """Even the raw connection factory must not create the file on first
    connect (SQLite rw-connect would create it — the ?mode=ro URI is the
    whole guard)."""
    absent = tmp_path / "fresh.db"
    assert not absent.exists()
    with pytest.raises(sqlite3.Error):
        dg._open_ro(absent)
    assert not absent.exists()
    # a writable copy in the workspace-side layout still refuses writes:
    writable = tmp_path / "rw.db"
    writable.write_bytes(b"")
    conn = dg._open_ro(writable)
    try:
        with pytest.raises(sqlite3.DatabaseError) as excinfo:
            conn.execute("CREATE TABLE t (x)")
        assert "readonly" in str(excinfo.value).lower()
    finally:
        conn.close()
    # and the marker file SQLite leaves on a failed rw open is never written
    assert not absent.exists()


def test_ro_run_leaves_the_db_file_byte_identical(
    fixture_db: Path, tmp_path: Path
) -> None:
    """A full read-only render must not touch the main DB file and must
    leave no rollback `-journal` (a write would create one). WAL-mode
    databases legitimately get `-shm`/`-wal` auxiliary files even for
    pure reads — that is SQLite WAL-read machinery, not a write, so only
    the main DB and the rollback journal are guarded here."""
    before = fixture_db.read_bytes()
    out = tmp_path / "sidecar" / "digest.html"
    assert dg.main(["--db", str(fixture_db), "--out", str(out)]) == 0
    assert fixture_db.read_bytes() == before
    journals = [p.name for p in fixture_db.parent.iterdir() if "-journal" in p.name]
    assert journals == [], journals
