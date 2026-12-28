#!/usr/bin/env python3
"""S12 supervisor CLI (full-proposal.md §5/§5.1/§5.2).

Usage::

    .venv/bin/python scripts/supervisor.py run [--poll 30] [--cfg …] [--db …]

    .venv/bin/python scripts/supervisor.py run-once market|news|sector|proposal|scout
    .venv/bin/python scripts/supervisor.py status
    .venv/bin/python scripts/supervisor.py watchlist
    .venv/bin/python scripts/supervisor.py pause|resume

``run`` is the long-lived §5 loop (tmux-able): due agents fan out
concurrently, the deterministic proposal builder runs post-barrier, the
S12b watchlist file is re-checked every tick. ``run-once`` is one manual
cycle of one kind (scout stays 24 h-cap respecting; proposal stays
deterministic). ``status``/``watchlist`` are read-only introspection.
``pause``/``resume`` flip the kv ``paused`` switch — a paused loop stays
alive but does nothing.

No orders anywhere; LLM transports come from scripts.chat (§6.2 tiers);
config is read-only; DB writes are the runtime bookkeeping tables only.
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skills.semifin.config import load_watchlist_config
from src.db import (
    dead_letter_list,
    default_path,
    heartbeats_recent,
    kv_get,
    kv_get_int,
    kv_set,
)
from src.db import open as open_db
from src.display_time import ts_local
from src.fleet import MarketFleet
from src.supervisor import (
    KEY_LOCK_TS,
    KEY_PAUSED,
    KEY_PUSH_ENABLED,
    KEY_WATCHLIST_HASH,
    RUN_KINDS,
    Supervisor,
    SupervisorWire,
    instance_lock_acquire,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

# §6.2 tier wiring (config models block overrides per-agent models).
MODELS = {
    "market": "glm-5.3-flash:cloud",
    "news": "glm-5.3:cloud",
    "sector": "glm-5.3-flash:cloud",
    "scout": "glm-5.3:cloud",
}


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="S12 runtime supervisor (§5): timers, fan-out, budget, push"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="long-lived §5 loop (tmux-able)")
    run.add_argument(
        "--poll", type=float, default=30.0, help="seconds between ticks (default 30)"
    )
    once = sub.add_parser("run-once", help="one manual cycle of one kind")
    once.add_argument("kind", choices=sorted(RUN_KINDS))
    once.add_argument(
        "--force-stale",
        action="store_true",
        help="proposal: bypass the §4.4 freshness gates",
    )
    status = sub.add_parser(
        "status", help="timers, heartbeats, budget, paused, roster hash"
    )
    watch = sub.add_parser(
        "watchlist", help="roster + per-agent timer state (read-only)"
    )
    pause_p = sub.add_parser("pause", help="pause the loop (kv paused=1)")
    resume_p = sub.add_parser("resume", help="resume the loop (kv paused=0)")
    for child in (run, once, status, watch, pause_p, resume_p):
        child.add_argument(
            "--cfg", help="watchlist.yaml (default config/watchlist.yaml)"
        )
        child.add_argument("--db", help="state DB path (default data/state.db)")
    return parser.parse_args(argv if argv is not None else sys.argv[1:])


def market_tools_for():  # pragma: no cover — live §11-pinned tool wiring
    from skills.semifin.market_client import get_fx_rate, get_history, get_quote

    def tools_for(symbol: str) -> dict:
        def pinned_quote(s: str = "", **_kw) -> dict:
            if s != symbol:
                raise ValueError(f"symbol pin violated: {s!r} != {symbol!r}")
            return get_quote(s)

        def pinned_history(s: str = "", timeframe: str = "1d", limit: int = 30) -> dict:
            if s != symbol:
                raise ValueError(f"symbol pin violated: {s!r} != {symbol!r}")
            return get_history(s, timeframe=timeframe, limit=limit)

        def pinned_fx(pair: str = "", **_kw) -> dict:
            return get_fx_rate(pair)

        return {
            "get_quote": pinned_quote,
            "get_history": pinned_history,
            "get_fx_rate": pinned_fx,
        }

    return tools_for


def build(conn, cfg_path: str | None) -> Supervisor:  # pragma: no cover — live
    """Production supervisor: real fleet + ollama transports (§6.2)."""
    from scripts.chat import make_ollama_transport

    tools_for = market_tools_for()
    ollama = make_ollama_transport()

    def make_fleet(symbols: list[str]):
        return MarketFleet(
            symbols,
            model=MODELS["market"],
            tier="B",
            tools_factory=tools_for,
            llm_factory=lambda _sym: ollama,
            conn=conn,
            timeout_s=300.0,
        )

    async def news_runner(cfg):
        from src.agents.news_analyst import NewsAnalyst

        return await NewsAnalyst(cfg, conn, llm=ollama).run()

    async def sector_runner(cfg):
        from src.agents.sector_analyst import SectorAnalyst

        return await SectorAnalyst(cfg, conn, llm=ollama).run()

    async def scout_runner(cfg):
        from src.agents.scout import ScoutAgent

        return await ScoutAgent(cfg, conn, llm=ollama).run()

    cfg = load_watchlist_config(cfg_path)
    if cfg.models is not None:
        MODELS["market"] = cfg.models.tierB.get("market", MODELS["market"])
    return Supervisor(
        conn,
        cfg_path=Path(cfg_path) if cfg_path else None,
        wire=SupervisorWire(
            market_tools_factory=tools_for,
            market=make_fleet,
            news_runner=news_runner,
            sector_runner=sector_runner,
            scout_runner=scout_runner,
        ),
    )


def _open(db_path: str | None):
    path = Path(db_path) if db_path else default_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return open_db(path, check_same_thread=False)


def _open_ro(db_path: str | None) -> sqlite3.Connection | None:
    """Read-only state-DB open for introspection (status/watchlist).

    Returns None — instead of creating the file — when the DB does not
    exist yet: the read-only CLI must never mkdir ``data/`` (Stage-D
    review MED-1). WAL databases open fine under ``mode=ro`` once their
    ``-wal``/``-shm`` sidecars exist; they are created by the writing
    supervisor, and a clean WAL DB without sidecars still reads.
    """
    path = Path(db_path) if db_path else default_path()
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _run_locked(conn: sqlite3.Connection, args: argparse.Namespace) -> int | None:
    """S18 single-instance gate for the ``run`` command (None → proceed).

    Probe-only (``claim=False``): this pre-check never writes the lock ts.
    ``run_forever`` performs the single claiming acquire itself, so a
    startup probe cannot self-sabotage by writing a fresh ts that
    ``run_forever``'s own acquire then refuses against.
    """
    sup = build(conn, args.cfg)
    if instance_lock_acquire(sup.conn, sup.clock, claim=False):
        return None
    holder = ts_local(kv_get(conn, KEY_LOCK_TS) or "") or kv_get(conn, KEY_LOCK_TS, "")
    print(
        "refusing to start: another supervisor holds the "
        f"instance lock (ts {holder}); stop it first "
        "(tmux semifin / systemctl --user stop semifin).",
        file=sys.stderr,
    )
    return 2


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.cmd == "pause":
        conn = _open(args.db)
        kv_set(conn, KEY_PAUSED, "1")
        conn.close()
        print("paused: kv paused=1 (the loop stays alive but does nothing)")
        return 0
    if args.cmd == "resume":
        conn = _open(args.db)
        kv_set(conn, KEY_PAUSED, "0")
        conn.close()
        print("resumed: kv paused=0")
        return 0
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "watchlist":
        return cmd_watchlist(args)
    conn = _open(args.db)
    try:
        if args.cmd == "run":
            rc = _run_locked(conn, args)
            if rc is None:
                sup = build(conn, args.cfg)
                asyncio.run(sup.run_forever(poll_seconds=args.poll))
                rc = 0
            return rc
        # run-once
        sup = build(conn, args.cfg)
        if args.kind == "proposal" and args.force_stale:
            out = {
                "written": [
                    (s, a, str(p)) for s, a, p in sup.run_proposal_cycle(force=True)
                ]
            }
        else:
            out: dict[str, Any] = asyncio.run(sup.run_once(args.kind))
        for key, value in out.items():
            print(f"{key}: {value}")
        return 0 if "error" not in out else 1
    finally:
        conn.close()


def _bare_supervisor(
    args: argparse.Namespace,
) -> tuple[Supervisor, sqlite3.Connection] | None:
    """Read-only introspection supervisor (no writes, no agents built).

    The DB opens read-only via URI ``mode=ro`` and the supervisor is built
    with ``mirror_hash=False`` so construction writes nothing (Stage-D
    review MED-1). Missing DB ⇒ (None, None) — callers print a polite
    error and exit 1 instead of silently creating data/.
    """
    conn = _open_ro(args.db)
    if conn is None:
        return None
    return (
        Supervisor(
            conn,
            cfg_path=Path(args.cfg) if args.cfg else None,
            wire=SupervisorWire(market_tools_factory=lambda _s: {}),
            mirror_hash=False,
        ),
        conn,
    )


def cmd_status(args: argparse.Namespace) -> int:
    """Read-only §5 state: timers, heartbeats, budget, paused, roster hash."""
    bare = _bare_supervisor(args)
    if bare is None:
        print(f"no state DB at {args.db or default_path()} — run the supervisor first")
        return 1
    sup, conn = bare
    try:
        print(f"paused: {'yes' if sup.paused() else 'no'}")
        print(
            f"push_enabled: {'yes' if sup.push_enabled() else 'no'} "
            f"(cfg PUSH or kv {KEY_PUSH_ENABLED})"
        )
        now = sup.clock()
        cap = kv_get_int(conn, "max_llm_calls_per_hour", 40) or 0
        row = conn.execute(
            "SELECT value FROM kv WHERE key = ?",
            (f"budget_llm_calls_{now:%Y%m%d%H}",),
        ).fetchone()
        print(
            f"budget: used={int(row['value']) if row else 0}/{cap} "
            f"(hour={now:%Y%m%d%H}, key budget_llm_calls_<YYYYMMDDHH>)"
        )
        print(f"watchlist_hash: {kv_get(conn, KEY_WATCHLIST_HASH, '')}")
        scout = kv_get(conn, "scout_last_run", "") or ""
        print("scout_last_run: " + (ts_local(scout) if scout else "-"))
        print("timers:")
        for name, seconds in sup.timers.intervals.items():
            last = sup.timers.last_run.get(name)
            # S20: local display stamp (CET/CEST), zone-aware
            marked = ts_local(last) if last else "never"
            state = "FROZEN" if sup.timers.frozen(name) else "ok"
            due = "due" if sup.timers.due(name, now) else "-"
            print(
                f"  {name:20s} interval={int(seconds):6d}s last={marked} "
                f"misses={sup.timers.miss_count.get(name, 0)} {state} {due}"
            )
        print("heartbeats (latest 5):")
        for row in heartbeats_recent(conn, limit=5):
            print(
                f"  {ts_local(row['ts'])} {row['agent']:14s} {row['status']:8s} "
                f"{(row['detail'] or '')[:60]}"
            )
        warnings = dead_letter_list(conn, agent="supervisor", limit=5)
        if warnings:
            print("supervisor warnings (latest 5):")
            for row in warnings:
                print(f"  {ts_local(row['ts'])} {row['reason']}")
        return 0
    finally:
        conn.close()


def cmd_watchlist(args: argparse.Namespace) -> int:
    """S12b roster introspection: yaml roster + per-agent timer state."""
    bare = _bare_supervisor(args)
    if bare is None:
        print(f"no state DB at {args.db or default_path()} — run the supervisor first")
        return 1
    sup, _conn = bare
    try:
        print(f"sector: {sup.cfg.sector.name}")
        print(f"roster ({len(sup.roster)}):")
        for symbol in sup.roster:
            print(f"  - {symbol}")
        hash_now = sup.config_hash()
        mirrored = kv_get(sup.conn, KEY_WATCHLIST_HASH, "")
        drift = " (kv drift)" if mirrored and mirrored != hash_now else ""
        print(f"watchlist_hash: {hash_now}{drift}")
        print("agents:")
        for name, seconds in sup.timers.intervals.items():
            last = sup.timers.last_run.get(name)
            # S20: last-run stamps are user-facing — local, zone-aware
            last_ts = ts_local(last) if last else "-"
            state = "FROZEN" if sup.timers.frozen(name) else "ok"
            print(
                f"  {name:16s} interval={int(seconds):6d} "
                f"misses={sup.timers.miss_count.get(name, 0)} {state:6s} "
                f"last={last_ts}"
            )
        return 0
    finally:
        sup.conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
