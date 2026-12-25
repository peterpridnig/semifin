"""[S12c] docs/pull-howto.md recipe verification (§5.3).

Builds a seeded fixture `state.db` (same helper calls the runtime uses),
extracts every `` ```sqlite recipe `` fenced block from docs/pull-howto.md,
and executes each one **read-only** (URI `?mode=ro`, the doc's own opening
instruction) against the fixture, asserting the documented row shapes.
Also guards the doc's boundaries: no credentials, `mode=ro` present, and
no write keywords inside the machine-verified recipe fences.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from src import db
from src.db import (
    brief_write,
    candidate_write,
    depot_snapshot_replace,
    heartbeat_write,
    proposal_write,
)
from src.schemas import CandidateBrief

ROOT = Path(__file__).resolve().parents[1]
HOWTO = ROOT / "docs" / "pull-howto.md"

RECIPE_FENCE = re.compile(r"```sqlite recipe\n(.*?)```", re.DOTALL)

# Relative-seed convention (Stage-D review HIGH-1): the fixture timestamps
# are derived from the *real* clock at test runtime (never a pinned
# wall-clock date), so the freshness-gate recipes (julianday('now')) and
# the recipe-4 'today' filter stay valid on any day the suite runs. The
# one absolute value kept is the depot payload's ``as_of`` string — it is
# asserted verbatim as data, not compared against the clock.
NOW = datetime.now(UTC).replace(microsecond=0)
# ≥ today's UTC midnight so recipe 4 (ts >= strftime('%Y-%m-%dT00:00:00',
# 'now')) matches it on the real run date regardless of the run time.
TODAY_START = NOW.replace(hour=0, minute=0, second=1, microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _market_payload(symbol: str, ts: str) -> dict:
    return {
        "schema_version": 2,
        "kind": "market",
        "created_ts": ts[:10],
        "symbol": symbol,
        "regime": "range",
        "direction": "up",
        "bias": "long",
        "confidence": "0.60",
        "levels": {"support": ["34.50"], "resistance": ["36.90"]},
        "flags": [],
        "quote": {"last": "36.10", "ts": ts, "currency": "EUR"},
        "close": "35.35",
        "sources": [],
    }


def _news_payload(ts: str, affected: list[str]) -> dict:
    return {
        "schema_version": 2,
        "kind": "news",
        "created_ts": ts[:10],
        "headline": "Sector: SOX up on foundry orders",
        "rationale": "Orders up, margin pressure for smaller players.",
        "affected_symbols": affected,
        "sentiment": "0.3",
        "sources": ["https://example.com/news"],
    }


def _sector_payload(ts: str) -> dict:
    return {
        "schema_version": 2,
        "kind": "sector",
        "created_ts": ts[:10],
        "theme": "Capex cycle",
        "stance": "constructive",
        "confidence": "0.55",
        "rationale": "Wafers, HBM and advanced packaging lead capex.",
        "winners": ["IFX.DE", "MXL"],
        "laggards": ["INTC"],
        "citations": [],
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
    """Seeded state.db: one fresh row per §5.3 recipe shape (S02 helpers)."""
    db_path = tmp_path / "state.db"
    conn = db.open(db_path)
    fresh = _iso(NOW - timedelta(minutes=10))
    older = _iso(NOW - timedelta(minutes=70))
    brief_write(conn, "market", fresh, _market_payload("IFX.DE", fresh))
    brief_write(conn, "market", older, _market_payload("MXL", older))
    brief_write(conn, "news", fresh, _news_payload(fresh, ["IFX.DE", "MXL"]))
    brief_write(conn, "sector", fresh, _sector_payload(fresh))
    proposal_write(
        conn,
        ts=_iso(TODAY_START),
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
        payload={"proposal": {"symbol": "IFX.DE", "action": "BUY", "_score": 6.5}},
    )
    proposal_write(
        conn,
        ts=_iso(NOW - timedelta(days=2)),
        symbol="MXL",
        action="HOLD",
        horizon="1w",
        confidence=0.4,
        risk_flags=[],
        payload={"proposal": {"symbol": "MXL", "action": "HOLD", "_score": 0.2}},
    )
    db.proposal_set_status(conn, 2, "acted")
    heartbeat_write(conn, agent="market-IFX.DE", ts=_iso(NOW), status="ok")
    heartbeat_write(conn, agent="news", ts=_iso(NOW), status="ok")
    conn.execute("INSERT INTO kv (key, value) VALUES ('budget_preset', 'balanced')")
    conn.execute("INSERT INTO kv (key, value) VALUES ('max_llm_calls_per_hour', '40')")
    conn.commit()
    candidate_write(conn, _iso(NOW - timedelta(hours=5)), _candidate_brief("NVDA"))
    depot_snapshot_replace(
        conn,
        {
            "equity_eur": Decimal("2500.00"),
            "cash_eur": Decimal("1200.50"),
            "as_of": "2026-12-20",
        },
        computed_at=_iso(NOW - timedelta(hours=1)),
    )
    conn.commit()
    conn.close()
    return db_path


def _recipe_blocks(document: str) -> list[str]:
    return [block.strip() for block in RECIPE_FENCE.findall(document)]


def _open_ro(db_path: Path) -> sqlite3.Connection:
    # The doc's own opening instruction: URI mode=ro (enforces read-only).
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


# --- document shape ----------------------------------------------------------------


def test_howto_documents_the_recipe_fence_convention() -> None:
    text = HOWTO.read_text(encoding="utf-8")
    assert "```sqlite recipe" in text
    assert "tests/test_pull_howto.py" in text


def test_howto_has_no_credentials() -> None:
    text = HOWTO.read_text(encoding="utf-8")
    assert "API_KEY" not in text
    assert "API_SECRET" not in text
    assert "password" not in text.lower()


def test_recipes_declare_no_writes() -> None:
    for block in _recipe_blocks(HOWTO.read_text(encoding="utf-8")):
        head = block.upper()
        assert not re.search(
            r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|REPLACE)\b", head
        ), block[:60]


def test_howto_mentions_ro_uri_and_every_schema_table() -> None:
    text = HOWTO.read_text(encoding="utf-8")
    assert "mode=ro" in text
    for table in (
        "briefs",
        "proposals",
        "candidates",
        "heartbeats",
        "kv",
        "dead_letter",
        "holdings",
        "depot_snapshot",
    ):
        assert table in text


# --- recipe execution against the fixture (read-only URI) --------------------------


def test_recipe_1_latest_brief_per_kind(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[0]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert [r[0] for r in rows] == ["market", "news", "sector"]
    for _kind, ts, json_text in rows:
        assert isinstance(ts, str) and datetime.fromisoformat(ts)  # ISO text, §10
        assert json.loads(json_text)["schema_version"] == 2
    # Newest-ts-per-kind contract (Stage-D review MED-4): the fixture seeds
    # the fresh IFX.DE market brief *before* the older MXL one (id order
    # ≠ ts order), so a GROUP BY kind + MAX(id) recipe would return the
    # stale MXL row — the scoped max must return the newest ts.
    market = next(r for r in rows if r[0] == "market")
    assert json.loads(market[2])["symbol"] == "IFX.DE"
    assert market[1] == _iso(NOW - timedelta(minutes=10))  # fresh ts wins
    # every kind resolves to its newest seeded ts (10 min old, not 70)
    by_kind = {r[0]: r[1] for r in rows}
    for kind in ("news", "sector"):
        assert by_kind[kind] == _iso(NOW - timedelta(minutes=10))


def test_recipe_2_latest_market_brief_per_symbol(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[1]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert len(rows) == 1  # one market brief for IFX.DE is seeded
    assert json.loads(rows[0][1])["symbol"] == "IFX.DE"


def test_recipe_3_freshness_gates(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[2]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    by_kind = {r[0]: r for r in rows}
    # news seeded 10 min old (gate 90) and market 10/70 min old (gate 45)
    for kind, gate in (("market", 45), ("news", 90), ("sector", 180)):
        assert by_kind[kind][4] == gate
    assert by_kind["news"][3] <= 90  # 10 min old → fresh
    assert by_kind["sector"][3] <= 180
    fresh_market = next(r for r in rows if r[1] == "IFX.DE")
    assert fresh_market[3] <= 45  # IFX.DE market brief is 10 min old
    stale_market = next(r for r in rows if r[1] == "MXL")
    assert stale_market[3] > 45  # MXL market brief is 70 min old → stale
    # the per-symbol scope split proves the correlated subquery grouping
    assert {r[1] for r in rows} >= {"IFX.DE", "MXL", "(portfolio)"}


def test_recipe_4_todays_proposals_with_status(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[3]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert len(rows) == 1  # the older MXL row was written 2 days ago
    assert rows[0][2] == "IFX.DE" and rows[0][4] == "open"


def test_recipe_5_lifecycle_counts(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[4]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert dict(rows) == {"open": 1, "acted": 1}


def test_recipe_6_open_proposals_in_detail(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[5]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert len(rows) == 1
    row = dict(
        zip(
            (
                "id",
                "ts",
                "symbol",
                "action",
                "entry_zone",
                "stop",
                "target_1",
                "target_2",
                "horizon",
                "size_hint",
                "confidence",
                "status",
            ),
            rows[0],
            strict=True,
        )
    )
    assert row["action"] == "BUY"
    assert row["entry_zone"] == "35.00-36.00"  # decimal-string, printed verbatim
    assert row["confidence"] == "0.62"  # TEXT round-trip, §11 (never float)


def test_recipe_7_heartbeats_per_agent(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[6]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert {r[0] for r in rows} == {"market-IFX.DE", "news"}
    assert all(r[2] == "ok" for r in rows)


def test_recipe_8_kv_mode_budget_flags(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[7]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    have = dict(rows)
    assert have["budget_preset"] == "balanced"
    assert have["max_llm_calls_per_hour"] == "40"
    assert have["schema_version"] == "2"  # base 1 + S10c candidates migration
    assert "depot_killswitch_until" not in have  # unset when trading unpaused


def test_recipe_9_depot_snapshot(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[8]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    have = dict((r[0], r[1]) for r in rows)
    assert have["equity_eur"] == "2500.00"  # decimal-string money, §11
    assert have["cash_eur"] == "1200.50"
    assert have["as_of"] == "2026-12-20"
    assert all("." in v for k, v in have.items() if k.endswith("_eur"))


def test_recipe_10_open_candidates(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[9]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0][2] == "NVDA"
    assert rows[0][4] == "0.4"  # momentum as stored decimal-string
    assert rows[0][7] == "new"


def test_recipe_11_dead_letter_recent(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[10]
    conn = _open_ro(fixture_db)
    assert conn.execute(sql).fetchall() == []  # nothing rejected in the fixture
    conn.close()


# --- digest runlist blocks (appended section, S12c digest runlist) ---------


def test_recipe_12_digest_market_panel(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[11]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert [r[0] for r in rows] == ["IFX.DE", "MXL"]  # one row per symbol
    for _symbol, _ts, age_min, regime, direction, bias, confidence in rows:
        assert direction == "up"
        assert bias == "long"  # verbatim decimal-string, §11
        assert confidence == "0.60"
        assert regime == "range"
        assert age_min >= 10  # seeded 10/70 min ago; only grows


def test_recipe_13_digest_bias_drift_24h(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[12]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert {r[0] for r in rows} == {"IFX.DE", "MXL"}
    for _symbol, briefs_24h, _first_ts, first_bias, _last_ts, last_bias, drift in rows:
        assert briefs_24h == 1  # one brief per symbol seeded in the window
        assert first_bias == last_bias == "long"
        assert drift == "flat"  # 0.40 == 0.4 numerically, shown verbatim


def test_recipe_14_digest_news_panel(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[13]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert len(rows) == 1
    _ts, headline, affected, direction, confidence, n_sources, cls = rows[0]
    assert headline.startswith("Sector: SOX")
    assert affected == '["IFX.DE","MXL"]'  # printed as stored JSON array text
    assert direction is None and confidence is None  # legacy payload → n/a
    assert n_sources == 1
    assert cls == "signal"  # drought only when sources AND symbols are empty


def test_recipe_15_digest_sector_view(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[14]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert len(rows) == 1
    row = dict(
        zip(
            (
                "ts",
                "scope",
                "stance",
                "regime",
                "bias",
                "confidence",
                "fx_impact",
                "correlation_flags",
            ),
            rows[0],
            strict=True,
        )
    )
    assert row["scope"] == "Capex cycle"  # COALESCE legacy `$theme`
    assert row["stance"] == "constructive"  # COALESCE legacy `$stance`
    assert row["confidence"] == "0.55"
    assert row["regime"] is None  # live-schema extras NULL on legacy rows
    assert row["fx_impact"] is None
    assert row["correlation_flags"] is None


def test_recipe_16_digest_agent_freshness(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[15]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert {r[0] for r in rows} == {"market-IFX.DE", "news"}
    assert all(r[2] == "ok" for r in rows)
    for _agent, _ts, _status, _detail, age_min in rows:
        assert 0 <= age_min <= 15  # seeded at NOW; fresh, not frozen


def test_recipe_17_digest_activity_last_24h(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[16]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert dict(rows) == {
        "briefs:market": 2,
        "briefs:news": 1,
        "briefs:sector": 1,
        "dead_letter": 0,
    }


def test_recipe_18_digest_mode_budget_panel(fixture_db: Path) -> None:
    sql = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))[17]
    conn = _open_ro(fixture_db)
    rows = conn.execute(sql).fetchall()
    conn.close()
    assert len(rows) == 1
    row = dict(
        zip(
            (
                "budget_preset",
                "max_llm_calls_per_hour",
                "paused",
                "depot_killswitch_until",
                "llm_calls_used_this_hour",
                "scout_last_run",
            ),
            rows[0],
            strict=True,
        )
    )
    assert row["budget_preset"] == "balanced"
    assert row["max_llm_calls_per_hour"] == "40"
    assert row["paused"] == "0"  # COALESCE: absent key = not paused
    assert row["depot_killswitch_until"] == ""  # empty = killswitch off
    assert row["llm_calls_used_this_hour"] == "0"  # neither key family set
    assert row["scout_last_run"] is None


def test_every_recipe_runs_read_only(fixture_db: Path) -> None:
    """The connection genuinely refuses writes (the doc's mode=ro claim)."""
    conn = _open_ro(fixture_db)
    with pytest.raises(sqlite3.DatabaseError) as excinfo:
        conn.execute("INSERT INTO kv (key, value) VALUES ('x', 'y')")
    assert "readonly" in str(excinfo.value).lower()
    conn.close()


def test_every_recipe_block_is_indexed_in_order() -> None:
    blocks = _recipe_blocks(HOWTO.read_text(encoding="utf-8"))
    assert len(blocks) == 18  # 11 per-recipe sections + 7 digest runlist blocks
