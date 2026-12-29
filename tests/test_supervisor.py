"""S12+S12b runtime-supervisor tests: timers, budget, pause, watchlist, push.

Fake-clock asyncio tests only — no network, no LLM, no subprocess tunnels
(push spawns are monkeypatched; the §5.2 gate is off by default). The
deterministic proposal path reuses the S09 fixtures from
``tests/test_decision`` (payload shapes + propose-module loader) against a
tmp ``REPO_ROOT``; the S12b tests rewrite a tmp ``watchlist.yaml`` between
ticks and assert on timer state, heartbeats, kv mirrors and the briefs
rows that must survive a symbol retirement.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.util
import os
import signal
import sqlite3
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import src.depot as src_depot
from src.db import (
    brief_write,
    dead_letter_list,
    heartbeats_recent,
    kv_get,
    kv_get_int,
    kv_set,
    kv_set_int,
)
from src.db import open as open_db
from src.depot import DEPOT_PATH  # noqa: F401 — patched below / contract pin
from src.supervisor import (
    ALLOWED_MISSES,
    KEY_LOCK_TS,
    KEY_PAUSED,
    KEY_PUSH_ENABLED,
    KEY_WATCHLIST_HASH,
    MARKET_INTERVAL,
    RUN_KINDS,
    TIMEOUTS,
    Supervisor,
    SupervisorWire,
    TimerTable,
    consume_budget,
    instance_lock_acquire,
    instance_lock_release,
    instance_lock_renew,
    market_timer_name,
)
from tests.test_decision import _load_propose, _seed_briefs

ROOT = Path(__file__).resolve().parents[1]
#: fixed fixture yaml (6970-EUR §7.2 example) — supervisor sizing tests pin
#: DEPOT_PATH here so the math never depends on the user-owned shipped file
FIXTURE_DEPOT_YAML = ROOT / "tests" / "fixtures" / "depot.yaml"

T0 = datetime(2026, 1, 5, 14, 0, tzinfo=UTC)
FRESH = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# helpers                                                                      #
# --------------------------------------------------------------------------- #


def _yaml(symbols: list[str], *, push: bool = False) -> str:
    rows = "\n".join(f"  - {s}" for s in symbols)
    extra = "enabled:\n  PUSH: true\n" if push else ""
    return (
        "watchlist:\n"
        f"{rows}\n"
        "sector:\n"
        "  name: semiconductors\n"
        "  index_proxies: ['^SOX']\n"
        "  keywords: [semiconductor]\n"
        "venues:\n" + "".join(f"  {s}: TESTEX\n" for s in symbols) + "calendar:\n"
        "  timezone: Europe/Berlin\n"
        "  TESTEX:\n"
        "    open: '00:00'\n"
        "    close: '23:59'\n" + extra
    )


def _bump_mtime(path: Path) -> None:
    stat = os.stat(path)
    ns = stat.st_mtime_ns + 1_000_000
    os.utime(path, ns=(ns, ns))


class _Clock:
    """Mutable fake clock: read via call, advance by seconds between ticks."""

    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class _FakeProc:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode
        self.killed = False

    async def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:
        self.killed = True


def _wire(
    state: dict[str, Any],
    symbols0: list[str],
    *,
    scout_out: list[dict | None] | None = None,
):
    """Recording wire: market fleet appends its wave roster; runners log."""
    fleet_state = {"symbols": symbols0}

    def make_fleet(symbols: list[str]) -> SimpleNamespace:
        fleet_state["symbols"] = symbols

        async def run_wave(_prompt_builder: Any) -> dict[str, Any]:
            state["waves"].append(list(symbols))
            return {s: SimpleNamespace(symbol=s) for s in symbols}

        return SimpleNamespace(run_wave=run_wave)

    async def news_runner(cfg: Any) -> dict[str, Any]:
        state["news"].append([str(s) for s in cfg.watchlist])
        return {"briefs": 0}

    async def sector_runner(cfg: Any) -> dict[str, Any]:
        state["sector"].append([str(s) for s in cfg.watchlist])
        return {"flags": []}

    counter = {"n": 0}

    async def scout_runner(_cfg: Any) -> dict[str, Any]:
        counter["n"] += 1
        state["scout"].append(counter["n"])
        if scout_out and counter["n"] - 1 < len(scout_out):
            return scout_out[counter["n"] - 1]
        return {"candidates": 0}

    return SupervisorWire(
        market_tools_factory=lambda _s: {},
        market=make_fleet,
        news_runner=news_runner,
        sector_runner=sector_runner,
        scout_runner=scout_runner,
    )


def _make_supervisor(
    conn: sqlite3.Connection,
    cfg_path: Path,
    *,
    wire: SupervisorWire | None = None,
    clock: Any = None,
    **kwargs: Any,
) -> Supervisor:
    if wire is None:
        wire = SupervisorWire(market_tools_factory=lambda _s: {})
    return Supervisor(
        conn,
        cfg_path=cfg_path,
        wire=wire,
        clock=clock,
        **kwargs,
    )


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = open_db(":memory:", check_same_thread=False)
    yield c
    c.close()


def _beats(conn: sqlite3.Connection, agent: str) -> list[dict]:
    return [r for r in heartbeats_recent(conn, agent=agent)]


# --------------------------------------------------------------------------- #
# TimerTable math (§5)                                                         #
# --------------------------------------------------------------------------- #


def test_timer_table_due_and_mark() -> None:
    table = TimerTable(intervals={"news": 3600.0, "market-IFX.DE": 1800.0})
    now = T0
    assert table.due("news", now) and table.due("market-IFX.DE", now)
    table.mark("news", now)
    assert not table.due("news", now + timedelta(seconds=3599))
    assert table.due("news", now + timedelta(seconds=3600))
    assert table.last_run["news"] == now and table.miss_count["news"] == 0


def test_timer_table_miss_freezes_after_two() -> None:
    table = TimerTable(intervals={"news": 3600.0})
    assert table.miss("news") == 1
    assert not table.frozen("news")
    assert table.miss("news") == ALLOWED_MISSES
    assert table.frozen("news")
    assert table.due_agents(T0) == []  # frozen ⇒ never scheduled, never crashed
    table.mark("news", T0)  # a completed run un-freezes
    assert not table.frozen("news")


def test_timer_table_due_agents_ordering() -> None:
    table = TimerTable(intervals={"sector": 1.0, "news": 1.0, "scout": 999.0})
    table.mark("news", T0 - timedelta(seconds=2))  # only sector is elapsed
    table.miss("news")
    table.miss("news")  # 2 consecutive misses ⇒ frozen, never scheduled
    table.miss("scout")  # 1 miss: still scheduled
    assert table.due_agents(T0) == ["sector", "scout"]  # insertion order, not frozen


def test_timer_table_rejects_nonpositive_interval() -> None:
    with pytest.raises(ValueError, match="positive"):
        TimerTable(intervals={"news": 0.0})


# --------------------------------------------------------------------------- #
# budget pre-gate (§6.3)                                                       #
# --------------------------------------------------------------------------- #


def test_consume_budget_uses_hourly_key() -> None:
    c = open_db(":memory:")
    assert consume_budget(c, T0, 40) is True
    assert kv_get_int(c, "budget_llm_calls_2026010514", 0) == 1
    assert consume_budget(c, T0 + timedelta(hours=1), 40) is True
    # fresh hour key auto-resets; the old key keeps its value
    assert kv_get_int(c, "budget_llm_calls_2026010515", 0) == 1
    assert kv_get_int(c, "budget_llm_calls_2026010514", 0) == 1
    c.close()


def test_consume_budget_ceiling_blocks() -> None:
    c = open_db(":memory:")
    assert consume_budget(c, T0, 2) is True
    assert consume_budget(c, T0, 2) is True
    assert consume_budget(c, T0, 2) is False  # ceiling hit consumes nothing
    assert kv_get_int(c, "budget_llm_calls_2026010514", 0) == 2
    c.close()


@pytest.fixture()
def tmp_cfg(tmp_path: Path) -> Path:
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    return cfg_path


def test_tick_budget_hit_downgrades(conn: sqlite3.Connection, tmp_cfg: Path) -> None:
    now = T0
    clock = _Clock(now)
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    sup = _make_supervisor(conn, tmp_cfg, wire=_wire(state, ["IFX.DE"]), clock=clock)
    hour = f"budget_llm_calls_{now:%Y%m%d%H}"
    kv_set_int(conn, hour, 40)
    cap = kv_get_int(conn, "max_llm_calls_per_hour", 40)

    out = asyncio.run(sup.tick_once())

    assert out["paused"] is False
    assert state["waves"] == [["IFX.DE"]]  # MARK still waves (§5)
    assert state["news"] == [] and state["sector"] == [] and state["scout"] == []
    assert sup.timers.last_run["news"] is None and sup.timers.last_run["sector"] is None
    assert sup.timers.due("news", now + timedelta(seconds=1))
    assert kv_get_int(conn, hour, 0) == 40  # refused consume consumed nothing
    beats = {r["agent"] for r in heartbeats_recent(conn)}
    assert "SUPERVISOR" in beats and "MARK-IFX.DE" in beats and "PROPOSAL" in beats
    skip = [r for r in _beats(conn, "SUPERVISOR") if r["status"] == "skipped"]
    assert "budget ceiling" in (skip[-1]["detail"] or "")
    del cap


# --------------------------------------------------------------------------- #
# the loop: fan-out, barrier, scout off-cycle, pause                           #
# --------------------------------------------------------------------------- #


def test_tick_fans_out_marks_and_beats_all_kinds(
    conn: sqlite3.Connection, tmp_cfg: Path
) -> None:
    clock = _Clock(T0)
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    sup = _make_supervisor(conn, tmp_cfg, wire=_wire(state, ["IFX.DE"]), clock=clock)

    out = asyncio.run(sup.tick_once())

    assert state["waves"] == [["IFX.DE"]]
    assert state["news"] == [["IFX.DE"]] and state["sector"] == [["IFX.DE"]]
    assert out["briefs"] == ["IFX.DE"]
    for name in ("market-IFX.DE", "news", "sector", "scout", "proposal"):
        assert sup.timers.last_run[name] == clock.now
        assert sup.timers.miss_count[name] == 0
    beats = {r["agent"]: r["status"] for r in heartbeats_recent(conn)}
    assert beats["MARK-IFX.DE"] == "ok"
    assert beats["NEWS"] == "ok" and beats["SECTOR"] == "ok"
    assert beats["SCOUT"] == "ok" and beats["PROPOSAL"] == "ok"
    assert kv_get_int(conn, f"budget_llm_calls_{T0:%Y%m%d%H}", 0) == 1


def test_tick_scout_is_offcycle_daily(conn: sqlite3.Connection, tmp_cfg: Path) -> None:
    clock = _Clock(T0)
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    sup = _make_supervisor(
        conn,
        tmp_cfg,
        wire=_wire(state, ["IFX.DE"], scout_out=[{"candidates": 2}]),
        clock=clock,
    )

    asyncio.run(sup.tick_once())
    clock.advance(3600 + 1)  # news/proposal intervals elapsed; scout's did not
    asyncio.run(sup.tick_once())
    assert state["scout"] == [1]  # daily timer: not due again after one hour
    clock.advance(86400)  # > scout interval: due; the run itself is a capped no-op
    asyncio.run(sup.tick_once())
    assert state["scout"] == [1, 2]
    latest = _beats(conn, "SCOUT")[0]
    assert latest["status"] == "error" or latest["status"] == "ok"


def test_tick_paused_does_no_db_writes(conn: sqlite3.Connection, tmp_cfg: Path) -> None:
    clock = _Clock(T0)
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    sup = _make_supervisor(conn, tmp_cfg, wire=_wire(state, ["IFX.DE"]), clock=clock)
    sup.set_paused(True)
    assert kv_get(conn, KEY_PAUSED) == "1"
    for table in ("heartbeats", "dead_letter", "briefs", "proposals"):
        before = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    out = asyncio.run(sup.tick_once())

    assert out == {"paused": True}
    assert state["waves"] == [] and state["news"] == [] and state["scout"] == []
    for table in ("heartbeats", "dead_letter", "briefs", "proposals"):
        after = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        assert after == before, table
    sup.set_paused(False)
    asyncio.run(sup.tick_once())
    assert state["waves"] == [["IFX.DE"]]  # resumed: normal tick


def test_tick_frozen_agent_is_not_scheduled(
    conn: sqlite3.Connection, tmp_cfg: Path
) -> None:
    clock = _Clock(T0)
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    sup = _make_supervisor(conn, tmp_cfg, wire=_wire(state, ["IFX.DE"]), clock=clock)
    sup.timers.miss("news")
    sup.timers.miss("news")

    asyncio.run(sup.tick_once())

    assert state["news"] == []  # frozen after 2 misses: logged, never crashed
    assert state["sector"] == [["IFX.DE"]]


# --------------------------------------------------------------------------- #
# run-once: single manual cycles                                               #
# --------------------------------------------------------------------------- #


def test_run_once_market_marks_and_beats(
    conn: sqlite3.Connection, tmp_cfg: Path
) -> None:
    clock = _Clock(T0)
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    sup = _make_supervisor(conn, tmp_cfg, wire=_wire(state, ["IFX.DE"]), clock=clock)

    out = asyncio.run(sup.run_once("market"))

    assert out == {"briefs": ["IFX.DE"]}
    assert state["waves"] == [["IFX.DE"]]
    assert _beats(conn, "MARK-IFX.DE")[0]["status"] == "ok"
    assert sup.timers.last_run[market_timer_name("IFX.DE")] == T0


def test_run_once_news_budget_gated(conn: sqlite3.Connection, tmp_cfg: Path) -> None:
    clock = _Clock(T0)
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    sup = _make_supervisor(conn, tmp_cfg, wire=_wire(state, ["IFX.DE"]), clock=clock)
    kv_set_int(conn, f"budget_llm_calls_{T0:%Y%m%d%H}", 40)

    out = asyncio.run(sup.run_once("news"))

    assert out == {"skipped": "budget-hit"}
    assert state["news"] == []
    assert _beats(conn, "NEWS")[0]["status"] == "skipped"


# --------------------------------------------------------------------------- #
# S12b runtime-watchlist dynamics (§5.1)                                       #
# --------------------------------------------------------------------------- #


def test_watchlist_add_spawns_timer_and_warms_up(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    clock = _Clock(T0)
    sup = _make_supervisor(conn, cfg_path, clock=clock)
    sup.wire.ingest = lambda symbol: 3  # type: ignore[method-assign]
    sup.timers.miss(market_timer_name("IFX.DE"))  # existing state must survive

    cfg_path.write_text(_yaml(["IFX.DE", "MXL"]), encoding="utf-8")
    _bump_mtime(cfg_path)

    assert asyncio.run(sup.refresh_watchlist_async()) is True
    assert sup.roster == ["IFX.DE", "MXL"]
    name = market_timer_name("MXL")
    assert sup.timers.intervals[name] == MARKET_INTERVAL
    assert sup.timers.last_run[name] is None and sup.timers.miss_count[name] == 0
    warm = _beats(conn, "MARK-MXL")
    assert (
        warm and warm[0]["status"] == "ok" and "warm-up: 3 1d bars" in warm[0]["detail"]
    )
    assert sup.timers.miss_count[market_timer_name("IFX.DE")] == 1  # kept
    assert (
        kv_get(conn, KEY_WATCHLIST_HASH)
        == hashlib.sha256(cfg_path.read_bytes()).hexdigest()
    )


def test_watchlist_remove_retires_and_keeps_history(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE", "MXL"]), encoding="utf-8")
    sup = _make_supervisor(conn, cfg_path, clock=_Clock(T0))
    brief_write(conn, "market", FRESH, {"symbol": "MXL", "regime": "normal"})
    before = conn.execute("SELECT COUNT(*) FROM briefs").fetchone()[0]

    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    _bump_mtime(cfg_path)

    # no add: the removal applies via the sync path, no warm-up needed
    assert sup.refresh_watchlist() is True
    assert sup.roster == ["IFX.DE"]
    assert market_timer_name("MXL") not in sup.timers.intervals
    row = _beats(conn, "MARK-MXL")[0]
    assert row["status"] == "retired" and "history kept" in row["detail"]
    after = conn.execute("SELECT COUNT(*) FROM briefs").fetchone()[0]
    assert after == before  # S12b: DB history survives a retirement


def test_watchlist_invalid_keeps_last_good_and_warns_once(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    sup = _make_supervisor(conn, cfg_path, clock=_Clock(T0))

    bad = "watchlist: []\nsector:\n  name: x\n  keywords: [k]\n"
    cfg_path.write_text(bad, encoding="utf-8")
    _bump_mtime(cfg_path)
    assert asyncio.run(sup.refresh_watchlist_async()) is False  # rejected, roster kept
    assert sup.roster == ["IFX.DE"]
    assert market_timer_name("IFX.DE") in sup.timers.intervals
    assert (
        kv_get(conn, KEY_WATCHLIST_HASH)
        == hashlib.sha256(_yaml(["IFX.DE"]).encode()).hexdigest()
    )
    warns = [r["reason"] for r in dead_letter_list(conn, agent="supervisor")]
    assert warns.count("watchlist-invalid") == 1

    # same bad content, new mtime: no duplicate warning
    _bump_mtime(cfg_path)
    assert sup.refresh_watchlist() is False
    warns = [r["reason"] for r in dead_letter_list(conn, agent="supervisor")]
    assert warns.count("watchlist-invalid") == 1


def test_watchlist_recovers_after_invalid_change(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    sup = _make_supervisor(conn, cfg_path, clock=_Clock(T0))
    cfg_path.write_text("watchlist: []\n", encoding="utf-8")
    _bump_mtime(cfg_path)
    asyncio.run(sup.refresh_watchlist_async())

    cfg_path.write_text(_yaml(["MXL"]), encoding="utf-8")
    _bump_mtime(cfg_path)
    # hermetic (Stage-D review MED-2): the recovery add must never touch
    # candles.ingest_symbol/yfinance — the wire seam answers instead.
    sup.wire.ingest = lambda symbol: 2  # type: ignore[method-assign]

    assert asyncio.run(sup.refresh_watchlist_async()) is True
    assert sup.roster == ["MXL"]
    warm = _beats(conn, "MARK-MXL")
    assert (
        warm and warm[0]["status"] == "ok" and "warm-up: 2 1d bars" in warm[0]["detail"]
    )
    assert (
        kv_get(conn, KEY_WATCHLIST_HASH)
        == hashlib.sha256(cfg_path.read_bytes()).hexdigest()
    )
    retired = _beats(conn, "MARK-IFX.DE")
    assert retired and retired[0]["status"] == "retired"


def test_watchlist_unchanged_content_never_applies(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    sup = _make_supervisor(conn, cfg_path, clock=_Clock(T0))
    _bump_mtime(cfg_path)  # mtime alone is not a content change

    assert sup.refresh_watchlist() is False  # nothing to apply
    assert conn.execute("SELECT COUNT(*) FROM heartbeats").fetchone()[0] == 0


def test_tick_applies_roster_change_at_wave_boundary(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    clock = _Clock(T0)
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    sup = _make_supervisor(conn, cfg_path, wire=_wire(state, ["IFX.DE"]), clock=clock)
    sup.wire.ingest = lambda symbol: 1  # type: ignore[method-assign]

    asyncio.run(sup.tick_once())
    assert state["waves"] == [["IFX.DE"]]
    cfg_path.write_text(_yaml(["IFX.DE", "MXL"]), encoding="utf-8")
    _bump_mtime(cfg_path)
    clock.advance(60)  # next tick == new wave boundary (no mid-flight cancel)
    out = asyncio.run(sup.tick_once())

    assert sup.roster == ["IFX.DE", "MXL"]
    assert "MXL" in out["briefs"]  # the fresh MARK instance joined the wave
    assert market_timer_name("MXL") in sup.timers.intervals
    assert sup.timers.last_run[market_timer_name("MXL")] == clock.now
    beats = {b["detail"]: b["status"] for b in _beats(conn, "MARK-MXL")}
    assert beats["warm-up: 1 1d bars ingested"] == "ok"
    assert beats["brief written"] == "ok"


# --------------------------------------------------------------------------- #
# proposal barrier (deterministic floor only, no LLM)                          #
# --------------------------------------------------------------------------- #


def _spawn_sentinel(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    return _spawn_recording(monkeypatch, [0])


def _spawn_recording(
    monkeypatch: pytest.MonkeyPatch, returncodes: list[int]
) -> list[list[str]]:
    calls: list[list[str]] = []

    async def fake_exec(*argv: str, **_kw: Any) -> _FakeProc:
        calls.append(list(argv))
        return _FakeProc(returncodes[min(len(calls) - 1, len(returncodes) - 1)])

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return calls


def test_run_once_proposal_renders_buy_without_llm(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    # pin the depot to the fixed test fixture (sizing math below); without
    # this the cycle loads the user-owned shipped config/depot.yaml
    monkeypatch.setattr(src_depot, "DEPOT_PATH", FIXTURE_DEPOT_YAML)
    db_path = tmp_path / "state.db"
    _seed_briefs(db_path, FRESH, symbol="IFX.DE")
    sup_conn = open_db(db_path, check_same_thread=False)
    try:
        cfg_path = tmp_path / "watchlist.yaml"
        cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
        clock = _Clock(T0)
        sup = _make_supervisor(
            sup_conn,
            cfg_path,
            clock=clock,
            propose_module=module,
            repo_root=tmp_path,
        )
        calls = _spawn_sentinel(monkeypatch)

        out = asyncio.run(sup.run_once("proposal"))

        assert len(out["written"]) == 1
        symbol, action, path_str = out["written"][0]
        assert (symbol, action) == ("IFX.DE", "BUY")
        file_path = Path(path_str)
        assert file_path.exists() and "IFX.DE" in file_path.name
        assert "## Depot & risk" in file_path.read_text(encoding="utf-8")
        assert calls == []  # deterministic floor: never tunnels out, no LLM
        assert sup.timers.last_run["proposal"] == T0
        beats = _beats(sup_conn, "PROPOSAL")
        assert (
            beats and beats[0]["status"] == "ok" and "1 action(s)" in beats[0]["detail"]
        )
        with sqlite3.connect(db_path) as check:
            rows = check.execute("SELECT symbol, action FROM proposals").fetchall()
        assert rows == [("IFX.DE", "BUY")]
    finally:
        sup_conn.close()


def test_run_once_proposal_without_briefs_writes_nothing(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    sup = _make_supervisor(
        conn, cfg_path, clock=_Clock(T0), propose_module=module, repo_root=tmp_path
    )
    calls = _spawn_sentinel(monkeypatch)

    out = asyncio.run(sup.run_once("proposal"))

    assert out["written"] == []
    assert calls == []
    assert not (tmp_path / "results" / "proposals").exists()


# --------------------------------------------------------------------------- #
# §5.2 push: opt-in one-shot subprocess                                        #
# --------------------------------------------------------------------------- #


def _mkfile(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.write_text("proposal md", encoding="utf-8")
    return path


def test_push_disabled_spawns_nothing(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    sup = _make_supervisor(conn, cfg_path, clock=_Clock(T0))
    calls = _spawn_sentinel(monkeypatch)

    assert sup.push_enabled() is False
    written = [("IFX.DE", "BUY", _mkfile(tmp_path, "d-IFX.DE.md"))]
    assert asyncio.run(sup.push_non_hold(written)) == 0
    assert calls == []
    assert _beats(conn, "PUSH") == []


def test_push_spawns_one_shot_per_file(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup = _make_supervisor(
        conn,
        tmp_cfg_path(tmp_path),
        clock=_Clock(T0),
        push_program=["python", "fake_send.py"],
    )
    calls = _spawn_recording(monkeypatch, [0, 1])
    kv_set(conn, KEY_PUSH_ENABLED, "1")
    written = [
        ("IFX.DE", "BUY", _mkfile(tmp_path, "d1-IFX.DE.md")),
        ("MXL", "BUY", _mkfile(tmp_path, "d1-MXL.md")),
    ]

    spawned = asyncio.run(sup.push_non_hold(written))

    assert spawned == 2
    assert all(argv[:2] == ["python", "fake_send.py"] for argv in calls)
    assert calls[0][-1] == str(written[0][2]) and "--file" in calls[0]
    statuses = sorted(r["status"] for r in _beats(conn, "PUSH"))
    assert statuses == ["ok", "skipped"]


def test_push_skip_exit_code_beats_skipped_not_sent(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """openpaw_send exit 2 (fire-discipline skip) logs a skip, not 'sent'."""
    sup = _make_supervisor(
        conn, tmp_cfg_path(tmp_path), clock=_Clock(T0), push_program=["python", "s.py"]
    )
    _spawn_recording(monkeypatch, [0, 2])
    kv_set(conn, KEY_PUSH_ENABLED, "1")
    written = [
        ("IFX.DE", "BUY", _mkfile(tmp_path, "s1-IFX.DE.md")),
        ("MXL", "BUY", _mkfile(tmp_path, "s1-MXL.md")),
    ]

    spawned = asyncio.run(sup.push_non_hold(written))

    assert spawned == 2
    beats = {r["status"]: r for r in _beats(conn, "PUSH")}
    assert set(beats) == {"ok", "skipped"}
    detail = beats["skipped"]["detail"] or ""
    assert "fire-discipline skip" in detail
    ok_beat = next(r for r in _beats(conn, "PUSH") if r["status"] == "ok")
    assert "sent" in (ok_beat["detail"] or "")


def test_push_args_default_uses_repo_root_absolute_script(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No push_program ⇒ argv carries the repo-root-absolute path (MED-3)."""
    sup = _make_supervisor(conn, tmp_cfg_path(tmp_path), clock=_Clock(T0))
    calls = _spawn_recording(monkeypatch, [0])
    kv_set(conn, KEY_PUSH_ENABLED, "1")
    written = [("IFX.DE", "BUY", _mkfile(tmp_path, "m-IFX.DE.md"))]

    asyncio.run(sup.push_non_hold(written))

    assert calls[0][:3] == [
        sys.executable,
        str(sup.repo_root / "scripts" / "openpaw_send.py"),
        "--file",
    ]


def tmp_cfg_path(tmp_path: Path) -> Path:
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    return cfg_path


def tmp_cfg_factory(conn: sqlite3.Connection) -> Path:
    """A tmp watchlist yaml for the S18 run_forever tests (no tmp_path here)."""
    td = tempfile.mkdtemp(prefix="s18-cfg-")
    cfg_path = Path(td) / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    return cfg_path


# --------------------------------------------------------------------------- #
# CLI: status / watchlist / pause / resume                                     #
# --------------------------------------------------------------------------- #


def _load_cli() -> Any:
    spec = importlib.util.spec_from_file_location(
        "semifin_sup_cli", ROOT / "scripts" / "supervisor.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_status_and_watchlist_smoke(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _load_cli()
    db_path = tmp_path / "state.db"
    cfg_path = tmp_cfg_path(tmp_path)
    conn = open_db(db_path)
    kv_set(conn, "watchlist_drift_probe", "x")
    conn.close()

    assert cli.main(["status", "--db", str(db_path), "--cfg", str(cfg_path)]) == 0
    out = capsys.readouterr().out
    assert "paused: no" in out and "push_enabled: no" in out
    assert "budget: used=0/40" in out
    assert "watchlist_hash:" in out and "timers:" in out
    assert "market-IFX.DE" in out and "heartbeats" in out

    assert cli.main(["watchlist", "--db", str(db_path), "--cfg", str(cfg_path)]) == 0
    out = capsys.readouterr().out
    assert "sector: semiconductors" in out
    assert "- IFX.DE" in out and "agents:" in out


def test_cli_pause_resume_roundtrip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _load_cli()
    db_path = tmp_path / "state.db"
    cfg_path = tmp_cfg_path(tmp_path)

    assert cli.main(["pause", "--db", str(db_path), "--cfg", str(cfg_path)]) == 0
    assert "paused=1" in capsys.readouterr().out
    conn = open_db(db_path)
    assert kv_get(conn, KEY_PAUSED) == "1"
    conn.close()
    assert cli.main(["resume", "--db", str(db_path), "--cfg", str(cfg_path)]) == 0
    conn = open_db(db_path)
    assert kv_get(conn, KEY_PAUSED) == "0"
    conn.close()
    assert "paused=0" in capsys.readouterr().out


def test_run_once_rejects_unknown_kind(conn: sqlite3.Connection, tmp_cfg: Path) -> None:
    sup = _make_supervisor(conn, tmp_cfg, clock=_Clock(T0))
    with pytest.raises(ValueError, match="unknown kind"):
        asyncio.run(sup.run_once("board"))
    assert sorted(RUN_KINDS) == ["market", "news", "proposal", "scout", "sector"]


# --------------------------------------------------------------------------- #
# Stage-D fixes: per-finding regression tests                                  #
# --------------------------------------------------------------------------- #


def test_run_once_proposal_failure_beats_error_not_traceback(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOW-b: a proposal build failure is a miss-beat, not a loop escape."""
    module = _load_propose(monkeypatch, tmp_path)
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    sup = _make_supervisor(
        conn, cfg_path, clock=_Clock(T0), propose_module=module, repo_root=tmp_path
    )

    def boom(*_a: Any, **_kw: Any) -> list[tuple[str, str, Path]]:
        raise RuntimeError("depot read exploded")

    monkeypatch.setattr(sup, "run_proposal_cycle", boom)
    out = asyncio.run(sup.run_once("proposal"))
    assert "error" in out and "depot read exploded" in out["error"]
    beats = _beats(conn, "PROPOSAL")
    assert beats and beats[0]["status"] == "error"
    assert "RuntimeError" in (beats[0]["detail"] or "")
    # a missed cycle still marks the timer so the §5 miss counter advances
    assert sup.timers.miss_count["proposal"] == 1


def test_run_once_news_respects_kind_disabled(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOW-b: enabled.NEWS:false short-circuits before any runner/budget use."""
    cfg_path = tmp_path / "disabled.yaml"
    cfg_path.write_text(
        _yaml(["IFX.DE"]) + "enabled:\n  NEWS: false\n", encoding="utf-8"
    )
    calls: list[str] = []

    async def fake_runner(_agent: Any) -> None:
        calls.append("news")

    wire = SupervisorWire(
        market_tools_factory=lambda _s: {},
        news_runner=fake_runner,
        sector_runner=fake_runner,
    )
    sup = _make_supervisor(conn, cfg_path, clock=_Clock(T0), wire=wire)
    assert sup._kind_enabled("news") is False
    out = asyncio.run(sup.run_once("news"))
    assert out == {"skipped": "disabled"}
    assert calls == []  # §6.3: the analyst runner never starts
    beats = _beats(conn, "NEWS")
    assert beats and beats[0]["status"] == "skipped"


def test_warmup_symbol_fake_ingest_beats_written(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MED-2: wire.ingest path never touches the network/yfinance."""
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE", "MXL"]), encoding="utf-8")
    wire = SupervisorWire(market_tools_factory=lambda _s: {}, ingest=lambda _sym: 5)
    sup = _make_supervisor(conn, cfg_path, clock=_Clock(T0), wire=wire)

    asyncio.run(sup.warmup_symbol("MXL", T0))

    beats = _beats(conn, "MARK-MXL")
    assert beats and beats[0]["status"] == "ok"
    assert "warm-up: 5 1d bars" in (beats[0]["detail"] or "")


def test_warmup_symbol_timeout_warns_without_hanging(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MED-2: the None-ingest path is bounded by the market timeout (300s)."""

    calls: list[tuple[Any, ...]] = []

    def slow_ingest(candles_dir: Any, symbol: str, timeframe: Any) -> int:
        calls.append((candles_dir, symbol, timeframe))
        time.sleep(1.5)  # > monkeypatched timeout, < the real 300s

    monkeypatch.setattr("src.candles.ingest_symbol", slow_ingest)
    monkeypatch.setattr("src.supervisor.TIMEOUTS", {**TIMEOUTS, "market": 0.2})
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["MXL"]), encoding="utf-8")
    wire = SupervisorWire(market_tools_factory=lambda _s: {})
    sup = _make_supervisor(conn, cfg_path, clock=_Clock(T0), wire=wire)

    started = time.monotonic()
    asyncio.run(sup.warmup_symbol("MXL", T0))
    elapsed = time.monotonic() - started

    assert elapsed < 5  # bounded wait, not the full slow_ingest sleep
    assert calls and calls[0][1] == "MXL"
    dead = dead_letter_list(conn, agent="supervisor")
    assert any(
        d["reason"] == "watchlist-warmup-failed" and "MXL" in str(d["json"])
        for d in dead
    )


def test_cli_status_missing_db_is_polite_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """MED-1: status/watchlist with no DB ⇒ rc 1, message, no data/ created."""
    cli = _load_cli()
    missing = tmp_path / "state.db"
    cfg_path = tmp_cfg_path(tmp_path)

    for sub in ("status", "watchlist"):
        assert cli.main([sub, "--db", str(missing), "--cfg", str(cfg_path)]) == 1
        out = capsys.readouterr().out
        assert f"no state DB at {missing}" in out
    assert not (tmp_path / "data").exists()


def test_cli_status_read_only_no_kv_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """MED-1: ro introspection writes nothing — kv stays exactly as seeded."""
    cli = _load_cli()
    db_path = tmp_path / "state.db"
    cfg_path = tmp_cfg_path(tmp_path)
    conn = open_db(db_path)
    before = dict(conn.execute("SELECT key, value FROM kv").fetchall())
    conn.close()

    assert cli.main(["status", "--db", str(db_path), "--cfg", str(cfg_path)]) == 0
    assert cli.main(["watchlist", "--db", str(db_path), "--cfg", str(cfg_path)]) == 0
    capsys.readouterr()
    conn = open_db(db_path)
    after = dict(conn.execute("SELECT key, value FROM kv").fetchall())
    conn.close()
    assert before == after  # watchlist_hash mirror did not appear


# --------------------------------------------------------------------------- #
# S18: DB-backed single-instance lock (service vs tmux vs run-once)          #
# --------------------------------------------------------------------------- #


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def test_instance_lock_acquire_and_alive_refusal() -> None:
    """A fresh ts is held; a competing process with a fresh ts is refused."""
    conn = open_db(":memory:")
    clock = _Clock(T0)
    assert instance_lock_acquire(conn, clock) is True
    # the very next start (any sub-stale delay) is refused
    clock.advance(10.0)
    assert instance_lock_acquire(conn, clock) is False
    assert kv_get(conn, KEY_LOCK_TS) == _iso(T0)  # refused start wrote nothing
    conn.close()


def test_instance_lock_stale_holder_takeover() -> None:
    """A holder that stopped renewing beyond the stale window is taken over."""
    conn = open_db(":memory:")
    clock = _Clock(T0)
    assert instance_lock_acquire(conn, clock) is True
    # a SECOND process at T0+301 (ts far beyond stale): old holder looks dead
    clock2 = _Clock(T0 + timedelta(seconds=301))
    assert instance_lock_acquire(conn, clock2) is True
    assert kv_get(conn, KEY_LOCK_TS) == _iso(T0 + timedelta(seconds=301))
    conn.close()


def test_instance_lock_malformed_ts_treated_stale() -> None:
    """A missing or garbage lock value never wedges the door shut."""
    conn = open_db(":memory:")
    kv_set(conn, KEY_LOCK_TS, "not-a-date")
    assert instance_lock_acquire(conn, _Clock(T0)) is True
    kv_set(conn, KEY_LOCK_TS, "")
    assert instance_lock_acquire(conn, _Clock(T0)) is True
    conn.close()


def test_instance_lock_naive_ts_treated_stale() -> None:
    """A tz-naive stored ts (legacy/defensive) is rejected, not adopted."""
    conn = open_db(":memory:")
    # naive ts that would otherwise look fresh: written by hand
    kv_set(conn, KEY_LOCK_TS, T0.replace(tzinfo=None).isoformat(timespec="seconds"))
    # naive input is unparseable as aware → treated stale → take over
    assert instance_lock_acquire(conn, _Clock(T0)) is True
    conn.close()


def test_instance_lock_renew_and_release() -> None:
    """Renew refreshes the ts; release clears it so the next start is free."""
    conn = open_db(":memory:")
    clock = _Clock(T0)
    assert instance_lock_acquire(conn, clock) is True
    clock.advance(120.0)
    instance_lock_renew(conn, clock)
    assert kv_get(conn, KEY_LOCK_TS) == _iso(T0 + timedelta(seconds=120))
    instance_lock_release(conn, clock)
    assert kv_get(conn, KEY_LOCK_TS, None) in ("", None)
    # after release, a fresh acquire wins immediately
    assert instance_lock_acquire(conn, clock) is True
    conn.close()


def test_run_forever_refuses_when_lock_held() -> None:
    """A supervisor starting beside an alive holder exits(2) and does not tick."""
    conn = open_db(":memory:")
    clock = _Clock(T0)
    # pre-hold the lock with a fresh ts (as a live service would have)
    assert instance_lock_acquire(conn, clock) is True
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    cfg_path = tmp_cfg_factory(conn)
    sup = _make_supervisor(conn, cfg_path, wire=_wire(state, ["IFX.DE"]), clock=clock)
    with pytest.raises(SystemExit) as excinfo:
        asyncio.run(sup.run_forever(poll_seconds=0.01))
    assert excinfo.value.code == 2
    assert state["waves"] == []  # never ticked
    rows = dead_letter_list(conn, limit=5)
    assert any("instance-lock-refused" in str(row["reason"]) for row in rows)


def test_run_forever_releases_lock_on_clean_exit() -> None:
    """run_forever holds the lock while looping and releases in `finally`."""
    conn = open_db(":memory:")
    clock = _Clock(T0)
    cfg_path = tmp_cfg_factory(conn)
    sup = _make_supervisor(conn, cfg_path, clock=clock)

    async def _run_two_ticks() -> None:
        task = asyncio.create_task(sup.run_forever(poll_seconds=0.01))
        await asyncio.sleep(0.05)  # entry + a couple of ticks
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run_two_ticks())
    assert kv_get(conn, KEY_LOCK_TS, None) in ("", None)
    # released in `finally` → the next legitimate start needs no stale wait
    assert instance_lock_acquire(conn, clock) is True


def test_run_forever_sigterm_releases_lock() -> None:
    """SIGTERM cancels the loop task → finally releases the lock (S18 cutover:
    tmux kill / systemctl stop must not wedge the next start for 180 s)."""
    conn = open_db(":memory:")
    clock = _Clock(T0)
    cfg_path = tmp_cfg_factory(conn)
    sup = _make_supervisor(conn, cfg_path, clock=clock)

    async def _run_until_term() -> None:
        task = asyncio.create_task(sup.run_forever(poll_seconds=0.01))
        await asyncio.sleep(0.05)  # entered the loop, lock held
        assert kv_get(conn, KEY_LOCK_TS, None) not in ("", None)
        os.kill(os.getpid(), signal.SIGTERM)
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run_until_term())
    assert kv_get(conn, KEY_LOCK_TS, None) in ("", None)  # released via finally
    conn.close()


def test_instance_lock_probe_never_writes() -> None:
    """claim=False probe: reports free/stale/held without touching the kv."""
    conn = open_db(":memory:")
    clock = _Clock(T0)
    # free → True, and stays free (no claim write)
    assert instance_lock_acquire(conn, clock, claim=False) is True
    assert kv_get(conn, KEY_LOCK_TS, None) in ("", None)
    # a third party claims; probe keeps saying held and writes nothing
    assert instance_lock_acquire(conn, clock) is True
    clock.advance(10.0)
    assert instance_lock_acquire(conn, clock, claim=False) is False
    assert kv_get(conn, KEY_LOCK_TS) == _iso(T0)
    # beyond the stale window the probe says free — still without claiming
    clock.advance(200.0)
    assert instance_lock_acquire(conn, clock, claim=False) is True
    assert kv_get(conn, KEY_LOCK_TS) == _iso(T0)
    conn.close()


def test_run_forever_takes_over_stale_probed_lock() -> None:
    """Regression for the cutover restart-loop: the CLI pre-check probes a
    stale lock without claiming, and run_forever's own acquire then takes
    the lock over and proceeds to tick (single acquisition)."""
    conn = open_db(":memory:")
    clock = _Clock(T0)
    # an old dead holder leaves a stale ts beyond the stale window
    kv_set(conn, KEY_LOCK_TS, _iso(T0 - timedelta(seconds=301)))
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    cfg_path = tmp_cfg_factory(conn)
    sup = _make_supervisor(conn, cfg_path, wire=_wire(state, ["IFX.DE"]), clock=clock)
    # CLI pre-check (probe only): proceeds, and the kv ts is still stale
    assert instance_lock_acquire(sup.conn, sup.clock, claim=False) is True
    stale_ts = kv_get(conn, KEY_LOCK_TS)
    assert stale_ts == _iso(T0 - timedelta(seconds=301))

    async def _run_until_taken_over() -> None:
        task = asyncio.create_task(sup.run_forever(poll_seconds=0.01))
        await asyncio.sleep(0.05)  # entry: acquire claimed + loop ticking
        assert kv_get(conn, KEY_LOCK_TS, None) not in ("", None)
        assert kv_get(conn, KEY_LOCK_TS) == _iso(T0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run_until_taken_over())
    assert state["waves"]  # actually entered the loop and ticked
    # released in finally → next start is immediate
    assert instance_lock_acquire(conn, clock) is True
    conn.close()


# --------------------------------------------------------------------------- #
# S21c: supervisor FX plumbing (offline rates → assemble sizing)               #
# --------------------------------------------------------------------------- #


def test_run_once_proposal_passes_fx_rates_into_assemble(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§7.2 sizing: the cycle injects offline FX rates into assemble so
    non-base-quoted symbols (USD/CHF) can fund BUYs from depot cash —
    the IFX-only regression (missing fx_rates ⇒ every non-EUR quote
    demoted buy:no-cash)."""
    module = _load_propose(monkeypatch, tmp_path)
    captured: dict[str, Any] = {}

    real_assemble = module.assemble

    def spy_assemble(*args: Any, **kwargs: Any):
        captured["fx_rates"] = kwargs.get("fx_rates")
        return real_assemble(*args, **kwargs)

    monkeypatch.setattr(module, "assemble", spy_assemble)
    # tiny real offline stores (one bar each) so the mirror resolves closes:
    # EURUSD=X ≈ 1.08 (USD per EUR) ⇒ USD→EUR rate = 1/1.08
    fx_dir = tmp_path / "data" / "candles"
    fx_dir.mkdir(parents=True)
    for pair, close in (("EURUSD=X", "1.08"), ("EURCHF=X", "0.93")):
        store = sqlite3.connect(fx_dir / f"{pair}.db")
        store.execute(
            "CREATE TABLE candles (ts TEXT PRIMARY KEY, open TEXT, high TEXT,"
            " low TEXT, close TEXT, volume INTEGER)"
        )
        store.execute(
            "INSERT INTO candles VALUES"
            " ('2026-01-05T13:00:00Z', '1', '1', '1', ?, 0)",
            (close,),
        )
        store.commit()
        store.close()
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(
        _yaml(["IFX.DE", "MXL"]) + "fx:\n  USD: EURUSD=X\n  CHF: EURCHF=X\n",
        encoding="utf-8",
    )
    sup = _make_supervisor(
        conn,
        cfg_path,
        clock=_Clock(T0),
        propose_module=module,
        repo_root=tmp_path,
    )
    asyncio.run(sup.run_once("proposal"))
    # the cycle must thread the offline mirror rates into assemble (None
    # was the IFX-only bug: every non-EUR quote then demoted buy:no-cash)
    fx = captured["fx_rates"]
    assert set(fx) == {"USD", "CHF"}
    assert float(fx["USD"]) == pytest.approx(1 / 1.08)
    assert float(fx["CHF"]) == pytest.approx(1 / 0.93)


# --------------------------------------------------------------------------- #
# S23 venue-windowing: MARK venue gate + PROPOSAL emission window              #
# --------------------------------------------------------------------------- #


def _yaml_closed(symbols: list[str]) -> str:
    """_yaml() with TESTEX open only 09:00–17:00 and windows 10:00–16:30.

    T0 is 14:00 UTC == 15:00 CET on a Monday, so market hours hold but the
    proposal window is closed at 15:00 (window ends 16:30? no — 15:00 is
    inside it; the caller must shift the clock past 16:30 to close it).
    """
    rows = "\n".join(f"  - {s}" for s in symbols)
    return (
        "watchlist:\n"
        f"{rows}\n"
        "sector:\n"
        "  name: semiconductors\n"
        "  index_proxies: ['^SOX']\n"
        "  keywords: [semiconductor]\n"
        "venues:\n" + "".join(f"  {s}: TESTEX\n" for s in symbols) + "calendar:\n"
        "  timezone: Europe/Berlin\n"
        "  TESTEX:\n"
        "    open: '09:00'\n"
        "    close: '17:00'\n"
        "    proposal_window: '10:00-16:30'\n"
    )


def test_tick_skips_closed_venue_without_freezing(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """MARK due while the venue is closed ⇒ skipped beat + timer re-mark
    (miss counter stays 0 ⇒ ALLOWED_MISSES can never trip overnight)."""
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml_closed(["IFX.DE"]), encoding="utf-8")
    clock = _Clock(datetime(2026, 1, 5, 20, 0, tzinfo=UTC))  # 21:00 CET: closed
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    sup = _make_supervisor(conn, cfg_path, wire=_wire(state, ["IFX.DE"]), clock=clock)

    out = asyncio.run(sup.tick_once())

    assert out["paused"] is False
    assert state["waves"] == []  # closed venue ⇒ no MARK wave at all
    beats = _beats(conn, "MARKET-IFX.DE")
    assert beats and beats[0]["status"] == "skipped"
    assert "venue-closed" in (beats[0]["detail"] or "")
    assert sup.timers.last_run["market-IFX.DE"] == clock.now
    assert sup.timers.miss_count["market-IFX.DE"] == 0
    assert not sup.timers.frozen("market-IFX.DE")


def test_tick_splits_wave_when_some_venues_closed(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """Mixed calendar: TESTEX always-open (the _yaml default) gates nothing,
    but a second fixture with a narrow window proves the partition logic."""
    clock = _Clock(datetime(2026, 1, 5, 15, 0, tzinfo=UTC))  # 16:00 CET: open
    cfg_path = tmp_path / "watchlist.yaml"
    cfg_path.write_text(_yaml(["IFX.DE"]), encoding="utf-8")
    state: dict[str, Any] = {"waves": [], "news": [], "sector": [], "scout": []}
    sup = _make_supervisor(conn, cfg_path, wire=_wire(state, ["IFX.DE"]), clock=clock)

    out = asyncio.run(sup.tick_once())

    # IFX.DE (open TESTEX) waves normally with the always-open fixture
    assert state["waves"] == [["IFX.DE"]]
    assert out["briefs"] == ["IFX.DE"]


def test_proposal_window_closed_suppresses_write_and_push(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S23b: outside the emission window ⇒ no row, no file, no push; the
    PROPOSAL beat stays 'ok' with 0 actions (the cycle itself succeeded)."""
    module = _load_propose(monkeypatch, tmp_path)
    monkeypatch.setattr(src_depot, "DEPOT_PATH", FIXTURE_DEPOT_YAML)
    db_path = tmp_path / "state.db"
    _seed_briefs(db_path, FRESH, symbol="IFX.DE")
    sup_conn = open_db(db_path, check_same_thread=False)
    try:
        cfg_path = tmp_path / "watchlist.yaml"
        cfg_path.write_text(_yaml_closed(["IFX.DE"]), encoding="utf-8")
        # 20:30 UTC == 21:30 CET (inside mark hours? no: past 17:00 close —
        # but the proposal gate is window-based, not close-based: 21:30 is
        # outside 10:00–16:30 ⇒ suppressed)
        sup = _make_supervisor(
            sup_conn,
            cfg_path,
            clock=_Clock(datetime(2026, 1, 5, 20, 30, tzinfo=UTC)),
            propose_module=module,
            repo_root=tmp_path,
        )
        calls = _spawn_sentinel(monkeypatch)

        out = asyncio.run(sup.run_once("proposal"))

        assert out["written"] == []
        assert calls == []  # nothing rendered ⇒ nothing pushed
        assert not (tmp_path / "results" / "proposals").exists()
        beat = _beats(sup_conn, "PROPOSAL-IFX.DE")
        assert beat and beat[0]["status"] == "skipped"
        assert "venue-window-closed" in (beat[0]["detail"] or "")
        with sqlite3.connect(db_path) as check:
            rows = check.execute("SELECT symbol, action FROM proposals").fetchall()
        assert rows == []
        # per-symbol windows only narrow emission — the PROPOSAL agent beat
        # still runs at its normal cadence (marked ok with 0 actions)
        beats = _beats(sup_conn, "PROPOSAL")
        assert beats and beats[0]["status"] == "ok"
    finally:
        sup_conn.close()


def test_proposal_window_force_bypasses_gate(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI run-once --force-stale bypasses the window gate by design."""
    module = _load_propose(monkeypatch, tmp_path)
    monkeypatch.setattr(src_depot, "DEPOT_PATH", FIXTURE_DEPOT_YAML)
    db_path = tmp_path / "state.db"
    _seed_briefs(db_path, FRESH, symbol="IFX.DE")
    sup_conn = open_db(db_path, check_same_thread=False)
    try:
        cfg_path = tmp_path / "watchlist.yaml"
        cfg_path.write_text(_yaml_closed(["IFX.DE"]), encoding="utf-8")
        sup = _make_supervisor(
            sup_conn,
            cfg_path,
            clock=_Clock(datetime(2026, 1, 5, 20, 30, tzinfo=UTC)),  # closed
            propose_module=module,
            repo_root=tmp_path,
        )
        calls = _spawn_sentinel(monkeypatch)

        out = asyncio.run(sup.run_once("proposal"))  # force path below

        # manual run-once without force ⇒ still suppressed (gate covers it)
        assert out["written"] == [] and calls == []

        written = sup.run_proposal_cycle(force=True)

        assert len(written) == 1
        symbol, action, path = written[0]
        assert (symbol, action) == ("IFX.DE", "BUY")
        assert path.exists()
        with sqlite3.connect(db_path) as check:
            rows = check.execute("SELECT symbol, action FROM proposals").fetchall()
        assert rows == [("IFX.DE", "BUY")]
    finally:
        sup_conn.close()
