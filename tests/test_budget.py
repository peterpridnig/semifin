"""S04b budget-plumbing tests: counters, ladder, presets, jsonl (§6.3/§6.4a)."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest

from src import budget
from src.db import open as open_db
from tests.fakes.fake_clock import BASE, fake_clock


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = open_db(Path(":memory:"))
    yield c
    c.close()


def teardown_function() -> None:
    budget.set_clock(budget._utc_now)


# --- counters ------------------------------------------------------------------------------


def test_counter_defaults_and_cap(conn: sqlite3.Connection) -> None:
    assert budget.llm_calls_used(conn) == 0
    assert budget.max_llm_calls(conn) == 40  # §6.3 default


def test_consume_until_cap(conn: sqlite3.Connection) -> None:
    budget.set_clock(fake_clock())
    conn.execute("INSERT OR REPLACE INTO kv VALUES ('max_llm_calls_per_hour','3')")
    conn.commit()
    assert [budget.try_consume(conn, BASE) for _ in range(3)] == [True, True, True]
    assert budget.try_consume(conn) is False  # cap reached
    assert budget.llm_calls_used(conn) == 3


def test_counter_resets_per_hour_bucket(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT OR REPLACE INTO kv VALUES ('max_llm_calls_per_hour','2')")
    conn.commit()
    t1 = BASE
    budget.try_consume(conn, t1)
    budget.try_consume(conn, t1)
    assert budget.try_consume(conn, t1) is False  # cap hit in hour 14:00
    t2 = BASE.replace(hour=15)  # next bucket ⇒ fresh counter
    assert budget.try_consume(conn, t2) is True
    assert budget.llm_calls_used(conn, t2) == 1
    assert budget.llm_calls_used(conn, t1) == 2  # old bucket intact


def test_concurrent_try_consume_never_overspends() -> None:
    """TOCTOU regression: N threads racing try_consume stop exactly at cap.

    The old get→check→set spanned three lock acquisitions and overspent
    under thread contention (S07 fleet waves); kv_incr_if_below makes the
    check-and-increment a single lock hold.
    """
    c = open_db(Path(":memory:"), check_same_thread=False)
    try:
        budget.set_clock(fake_clock())
        c.execute("INSERT OR REPLACE INTO kv VALUES ('max_llm_calls_per_hour','10')")
        cap = budget.max_llm_calls(c)
        assert cap == 10

        per_thread, threads_n = 20, 4
        allowed: list[bool] = []
        lock = threading.Lock()

        def worker() -> None:
            local = [budget.try_consume(c, BASE) for _ in range(per_thread)]
            with lock:
                allowed.extend(local)

        threads = [threading.Thread(target=worker) for _ in range(threads_n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        granted = allowed.count(True)
        assert threads_n * per_thread >= cap  # contention actually possible
        assert granted == cap == budget.llm_calls_used(c)  # no overspend
    finally:
        budget.set_clock(budget._utc_now)
        c.close()


# --- ladder --------------------------------------------------------------------------------


def test_ladder_states_thresholds(conn: sqlite3.Connection) -> None:
    budget.set_clock(fake_clock())
    conn.execute("INSERT OR REPLACE INTO kv VALUES ('max_llm_calls_per_hour','4')")
    conn.commit()
    assert budget.ladder_state(conn) == budget.FULL
    for kind in ("market", "news", "sector", "proposal", "scout"):
        assert budget.agent_allowed(kind, budget.FULL)
    for _ in range(2):  # ≥ 1/2 ⇒ MARK_ONLY (news/sector/scout cut first)
        budget.try_consume(conn)
    assert budget.ladder_state(conn) == budget.MARK_ONLY
    assert budget.agent_allowed("market", budget.MARK_ONLY)
    assert not budget.agent_allowed("news", budget.MARK_ONLY)
    assert not budget.agent_allowed("sector", budget.MARK_ONLY)
    assert not budget.agent_allowed("scout", budget.MARK_ONLY)
    for _ in range(1):  # ≥ 3/4 ⇒ NO_NEWS (sector allowed again)
        budget.try_consume(conn)
    assert budget.ladder_state(conn) == budget.NO_NEWS
    assert budget.agent_allowed("sector", budget.NO_NEWS)
    budget.try_consume(conn)  # cap ⇒ FLOORS_ONLY, no LLM kinds at all
    assert budget.ladder_state(conn) == budget.FLOORS_ONLY
    assert budget.ladder_state(conn) == budget.FLOORS_ONLY
    assert all(
        not budget.agent_allowed(k, budget.FLOORS_ONLY)
        for k in ("market", "news", "sector", "proposal", "scout")
    )


def test_ladder_zero_cap_hard_stops(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT OR REPLACE INTO kv VALUES ('max_llm_calls_per_hour','0')")
    conn.commit()
    assert budget.ladder_state(conn) == budget.FLOORS_ONLY
    assert budget.try_consume(conn) is False


# --- presets -------------------------------------------------------------------------------


def test_apply_budget_preset_weekly15(conn: sqlite3.Connection) -> None:
    assert budget.apply_budget_preset(conn, "weekly15") == "weekly15"
    assert budget.max_llm_calls(conn) == 6
    assert conn.execute(
        "SELECT value FROM kv WHERE key='budget_preset'"
    ).fetchone()["value"] == "weekly15"


def test_apply_budget_preset_none_is_full(conn: sqlite3.Connection) -> None:
    budget.apply_budget_preset(conn, "weekly15")
    budget.apply_budget_preset(conn, None)
    assert budget.max_llm_calls(conn) == 40
    assert budget.ladder_state(conn) == budget.FULL


def test_unknown_preset_raises(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="unknown budget_preset"):
        budget.apply_budget_preset(conn, "cheap")


# --- jsonl writer --------------------------------------------------------------------------


def test_llm_call_logger_jsonl(tmp_path: Path) -> None:
    budget.set_clock(fake_clock())
    path = tmp_path / "logs" / "llm_calls.jsonl"
    log = budget.LlmCallLogger(path)
    log.log("MARK", "glm-4.7-flash", "tier_B", in_chars=1200, out_chars=300, latency_ms=420)
    log.log("SECTOR", "gpt-oss:20b", "tier_A", in_chars=900, out_chars=200, latency_ms=800)
    log.close()
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    assert rows[0]["agent"] == "MARK"
    assert rows[1]["tier"] == "tier_A"
    assert rows[1]["in_chars"] == 900
    assert rows[0]["ts"].startswith("2026-01-05T14:00:00")  # fake clock honored
    assert all("key" not in r and "token" not in json.dumps(r).lower() for r in rows)


def test_preset_and_consume_together(conn: sqlite3.Connection) -> None:
    budget.set_clock(fake_clock())
    budget.apply_budget_preset(conn, "weekly15")
    assert [budget.try_consume(conn, BASE) for _ in range(6)] == [True] * 6
    assert budget.ladder_state(conn) == budget.FLOORS_ONLY
    assert budget.try_consume(conn) is False


def test_hour_bucket_formatting() -> None:
    assert budget.hour_bucket(BASE) == "20260105T14"


def test_freshness_seconds() -> None:
    assert budget.freshness_seconds(1800) == 2700  # 1.5× cadence
    assert budget.freshness_seconds(0) == 0
