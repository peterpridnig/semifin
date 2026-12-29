"""Runtime supervisor core (§5, §5.1, §5.2, S12/S12b): timers, fan-out, budget.

``src/supervisor.py`` holds all supervisor logic, free of argparse; the
``scripts/supervisor.py`` CLI wraps it. The loop per tick:

1. paused? (``kv paused`` = "1") ⇒ do nothing, stay alive (no timers,
   no LLM, no push, no DB writes);
2. S12b runtime-watchlist: ``config/watchlist.yaml`` mtime + sha256 are
   checked each tick; a validated change is applied at the next wave
   boundary only (§5.1: no mid-flight cancel of running gather members);
3. a budget pre-gate (§6.3): before any LLM-agent cycle one token is
   consumed via ``kv_incr_if_below(budget_llm_calls_<YYYYMMDDHH>, …)``
   (a fresh key each hour auto-resets); ceiling hit ⇒ the cycle downgrades
   to market-only (news/sector/scout skipped and stay due);
4. due agents from the :class:`TimerTable` fan out concurrently
   (``asyncio.gather``, ``return_exceptions=True``) with per-kind
   ``asyncio.wait_for`` timeouts — MARK runs its whole symbol wave inside
   one fleet task (src/fleet.py);
5. after the gather completes (merge barrier) the deterministic proposal
   builder runs — never concurrent with the agents — reusing
   ``scripts/propose.py`` internals through an imported module (no LLM);
6. SCOUT is off-cycle: its own daily timer and ScoutAgent's built-in
   24 h kv cap (``scout_last_run``) make extra runs no-ops;
7. §5.2 push: each newly rendered non-HOLD proposal optionally spawns
   ``scripts/openpaw_send.py`` once, as a bounded one-shot subprocess
   (opt-in: ``cfg.enabled["PUSH"]`` or ``kv push_enabled``).

Heartbeats land in ``heartbeats`` after every completed run
(ok/skipped/error/retired); two consecutive misses freeze an agent (it
stops being scheduled, never crashing the loop). Budget ceiling and the
inner budget ladder coexist: the supervisor's pre-gate key
``budget_llm_calls_<YYYYMMDDHH>`` gates whole cycles while every real
hop still consumes ``llm_calls_used_<YYYYMMDDT%H>`` (src/budget.py) —
deterministic floors (the proposal builder) always run.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.util
import signal
import sqlite3
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from src import budget
from src.agent import BudgetCutError
from src.db import (
    dead_letter_write,
    heartbeat_write,
    kv_get,
    kv_incr_if_below,
    kv_set,
)
from src.depot import _mirror_fx_rates
from src.fleet import MarketFleet, market_prompt

JsonDict = dict[str, Any]
Clock = Callable[[], datetime]

# §5 cadences (seconds).
INTERVALS: Final[dict[str, float]] = {
    "news": 3600.0,
    "sector": 7200.0,
    "proposal": 3600.0,
    "scout": 86400.0,
}
MARKET_INTERVAL: Final[float] = 1800.0  # per symbol

# §5 one-cycle bound per kind; a slow agent misses its tick, never hangs the loop.
TIMEOUTS: Final[dict[str, float]] = {
    "market": 300.0,
    "news": 300.0,
    "sector": 300.0,
    "proposal": 600.0,
    "scout": 600.0,
}

ALLOWED_MISSES: Final[int] = 2
# §5 one-shot push hop can take minutes (bounded reply wait inside the hop);
# the in-flight kv attempt marker in scripts/openpaw_send.py keeps the
# fire-discipline caps armed even if this kill-on-timeout lands mid-hop.
PUSH_TIMEOUT_S: Final[float] = 600.0

KEY_PAUSED: Final[str] = "paused"  # "1"/"0"
KEY_WATCHLIST_HASH: Final[str] = "watchlist_hash"
KEY_PUSH_ENABLED: Final[str] = "push_enabled"  # kv-side opt-in override

# --- S18 single-instance lock (kv-backed; service vs tmux vs run-once) ---
KEY_LOCK_TS: Final[str] = "instance_lock_ts"  # RFC-3339 UTC ts of last renewal
LOCK_STALE_SECONDS: Final[float] = 180.0  # 3x the 60 s service renewal period
LOCK_RENEW_INTERVAL: Final[float] = 60.0  # run_forever renewal cadence
RUN_KINDS: Final[tuple[str, ...]] = ("market", "news", "sector", "proposal", "scout")

DEFAULT_MARKET_MODEL: Final[str] = "glm-5.3-flash:cloud"


def _parse_lock_ts(raw: str | None) -> datetime | None:
    """Parse a stored lock ts; None (→ stale) for absent/malformed values."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def instance_lock_acquire(
    conn: sqlite3.Connection,
    clock: Clock,
    *,
    stale_seconds: float = LOCK_STALE_SECONDS,
    claim: bool = True,
) -> bool:
    """Acquire or probe the DB-backed single-instance lock (S18).

    kv ``instance_lock_ts`` + stale-ts takeover: an alive holder keeps the ts
    fresh (``run_forever`` renews every ``LOCK_RENEW_INTERVAL`` s), so a
    second process finds a recent ts and is refused; a holder that died
    leaves an old ts, which the next process takes over. Lock-free races
    (two cold starts within one write) collapse to one winner by last-write
    semantics + re-read; both-lose is impossible because the writer's own
    ts always satisfies staleness. Returns True when the lock is held.

    ``claim=False`` runs a read-only probe (no kv write): True iff the lock
    is free or stale. Used by the CLI pre-check in ``scripts/supervisor.py``
    so the *only* write happens in ``run_forever``'s single acquire — a
    probe-claim by the pre-check would be renewed-and-then-refused by
    ``run_forever``'s own acquire against itself.
    """
    holder_ts = _parse_lock_ts(kv_get(conn, KEY_LOCK_TS))
    now = clock()
    if holder_ts is not None and holder_ts.tzinfo is None:
        # unparseable-tz legacy value: treat as stale (defensive; ours are UTC)
        holder_ts = None
    if holder_ts is not None and (now - holder_ts).total_seconds() < stale_seconds:
        return False
    if not claim:
        return True
    kv_set(conn, KEY_LOCK_TS, now.isoformat(timespec="seconds"))
    return True


def instance_lock_renew(conn: sqlite3.Connection, clock: Clock) -> None:
    """Refresh the lock ts (run_forever cadence); ownership is unconditional."""
    kv_set(conn, KEY_LOCK_TS, clock().isoformat(timespec="seconds"))


def instance_lock_release(conn: sqlite3.Connection, clock: Clock) -> None:
    """Drop the lock so the next legitimate start needs no stale wait."""
    holder_ts = _parse_lock_ts(kv_get(conn, KEY_LOCK_TS))
    if holder_ts is not None:
        kv_set(conn, KEY_LOCK_TS, "")
    _ = clock  # (kept for signature symmetry with acquire/renew)


def market_timer_name(symbol: str) -> str:
    """Timer name for one per-symbol MARK cadence (§5: market 1800 s)."""
    return f"market-{symbol}"


def timer_names_for(symbols: list[str]) -> dict[str, float]:
    """Full initial timer table: the four kind timers + one per symbol."""
    intervals = dict(INTERVALS)
    for symbol in symbols:
        intervals[market_timer_name(symbol)] = MARKET_INTERVAL
    return intervals


@dataclass
class TimerTable:
    """§5 timer math: due, mark, miss, freeze — pure dataclass scheduling.

    Ported from the kraken workspace supervisor pattern, re-implemented in
    this repo's style (no cross-workspace import): ``intervals`` seeds the
    table, ``last_run`` stays None until an agent first completes, and
    ``ALLOWED_MISSES`` consecutive failures freeze an agent instead of
    crashing the loop. ``due_agents`` iterates dict insertion order.
    """

    intervals: dict[str, float]
    last_run: dict[str, datetime | None] = field(default_factory=dict)
    miss_count: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name, seconds in self.intervals.items():
            if seconds <= 0:
                raise ValueError(f"interval for {name!r} must be positive")
            self.last_run.setdefault(name, None)
            self.miss_count.setdefault(name, 0)

    def due(self, name: str, now: datetime) -> bool:
        """Never-run or interval-elapsed ⇒ due."""
        last = self.last_run.get(name)
        if last is None:
            return True
        return (now - last).total_seconds() >= self.intervals[name]

    def mark(self, name: str, now: datetime) -> None:
        """Record a completed run; consecutive-miss state resets."""
        self.last_run[name] = now
        self.miss_count[name] = 0

    def miss(self, name: str) -> int:
        """Tally one consecutive failure after a run; returns the count."""
        self.miss_count[name] = self.miss_count.get(name, 0) + 1
        return self.miss_count[name]

    def frozen(self, name: str, allowed_misses: int = ALLOWED_MISSES) -> bool:
        """Two consecutive misses ⇒ frozen (§5: logged, not crashed)."""
        return self.miss_count.get(name, 0) >= allowed_misses

    def due_agents(self, now: datetime) -> list[str]:
        """Due, not-frozen names in table order (dict insertion order)."""
        return [
            name
            for name in self.intervals
            if self.due(name, now) and not self.frozen(name)
        ]


def consume_budget(conn: sqlite3.Connection, now: datetime, ceiling: int) -> bool:
    """Consume one budget token before an LLM-agent cycle (§6.3 pre-gate).

    Hourly key ``budget_llm_calls_<YYYYMMDDHH>`` — a fresh key each hour
    auto-resets the counter, and a failed consume consumes nothing.
    False ⇒ ceiling hit; the cycle downgrades to market-only (§5).
    """
    return (
        kv_incr_if_below(conn, f"budget_llm_calls_{now:%Y%m%d%H}", ceiling) is not None
    )


def load_propose_module(path: Path | None = None) -> Any:
    """Import ``scripts/propose.py`` as a reusable deterministic module.

    The supervisor never shells out to the CLI: it reuses the builder's
    internals (brief loading, assembly, row writing, supersede) through
    this module — the §5 merge barrier plus the §6.3 deterministic floor
    (no LLM anywhere in this code path).
    """
    propose_path = (
        path or Path(__file__).resolve().parents[1] / "scripts" / "propose.py"
    )
    if not propose_path.exists():
        raise FileNotFoundError(f"propose module not found: {propose_path}")
    spec = importlib.util.spec_from_file_location("semifin_propose", propose_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load propose module from {propose_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("semifin_propose", module)
    spec.loader.exec_module(module)
    return module


@dataclass
class SupervisorWire:
    """Injection points for tests (no network, no LLM in tests).

    ``market_tools_factory(sym)``/``llm_factory(sym)`` build the fleet
    agents (pinned tools, fake transports); ``market`` overrides the whole
    fleet construction; the ``*_runner`` overrides replace a whole agent
    kind (``async (cfg) -> Any``); ``ingest`` replaces the MARK warm-up
    backfill (sync ``(symbol) -> bars written`` — it runs at the wave
    boundary, including inside tick_once, so it must not start a loop).
    """

    market_tools_factory: Callable[[str], JsonDict]
    llm_factory: Callable[[str], Any] | None = None
    market: Callable[[list[str]], MarketFleet] | None = None
    news_runner: Callable[[Any], Awaitable[Any]] | None = None
    sector_runner: Callable[[Any], Awaitable[Any]] | None = None
    scout_runner: Callable[[Any], Awaitable[JsonDict]] | None = None
    ingest: Callable[[str], int] | None = None


def _default_cfg_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "watchlist.yaml"


def _config_sig(path: Path) -> tuple[int, bytes]:
    """Watchlist change signal: (mtime ns, sha256 of the raw bytes)."""
    raw = path.read_bytes()
    return path.stat().st_mtime_ns, hashlib.sha256(raw).digest()


def _beat(
    conn: sqlite3.Connection,
    agent: str,
    clock: Clock,
    status: str,
    detail: str | None = None,
) -> None:
    heartbeat_write(
        conn,
        agent=agent,
        ts=clock().isoformat(timespec="seconds"),
        status=status,
        detail=detail,
    )


class Supervisor:
    """§5 loop core: timers → concurrent fan-out → proposal barrier → push."""

    def __init__(  # noqa: PLR0913
        self,
        conn: sqlite3.Connection,
        *,
        cfg_path: Path | None = None,
        load_config: Callable[[Path], Any] | None = None,
        wire: SupervisorWire,
        clock: Clock | None = None,
        market_model: str = DEFAULT_MARKET_MODEL,
        propose_module: Any | None = None,
        repo_root: Path | None = None,
        push_program: list[str] | None = None,
        mirror_hash: bool = True,
    ) -> None:
        self.conn = conn
        self.clock: Clock = clock or (lambda: datetime.now(UTC))
        self.wire = wire
        self.market_model = market_model
        self.cfg_path = cfg_path or _default_cfg_path()
        self._load_config = load_config or self._default_loader()
        self.cfg = self._load_config(self.cfg_path)
        self.propose = propose_module or load_propose_module()
        self.repo_root = repo_root or self.propose.REPO_ROOT
        self.push_program = push_program
        # Read-only introspection supervisors (status/watchlist CLI)
        # construct with mirror_hash=False: they must not write kv (the
        # bare DB may not even exist yet — Stage-D review MED-1).
        self.mirror_hash = mirror_hash
        self.warmup_done = not mirror_hash
        self.roster: list[str] = [str(s) for s in self.cfg.watchlist]
        self.timers = TimerTable(intervals=timer_names_for(self.roster))
        self._last_config_sig = _config_sig(self.cfg_path)
        self._rejected_hash: bytes | None = None
        if mirror_hash:
            kv_set(
                self.conn,
                KEY_WATCHLIST_HASH,
                hashlib.sha256(self.cfg_path.read_bytes()).hexdigest(),
            )

    def _default_loader(self) -> Callable[[Path], Any]:
        from skills.semifin.config import load_watchlist_config  # CLI-only import

        def loader(path: Path) -> Any:
            return load_watchlist_config(path)

        return loader

    # --- S12b runtime-watchlist (§5.1) ----------------------------------

    def _warn(self, reason: str, payload: JsonDict) -> None:
        dead_letter_write(
            self.conn,
            ts=self.clock().isoformat(timespec="seconds"),
            agent="supervisor",
            reason=reason,
            payload=payload,
        )

    def config_hash(self) -> str:
        """sha256 of the running watchlist.yaml (mirrored into kv)."""
        return hashlib.sha256(self.cfg_path.read_bytes()).hexdigest()

    def refresh_watchlist(self) -> bool:
        """S12b watch: apply validated ``watchlist.yaml`` changes (roster-only).

        Returns True when the running roster changed. Unreadable or
        invalid content keeps the last-good roster and logs a supervisor
        warning row (visible via the status CLI's dead-letter table); the
        rejected content hash is remembered so one bad file warns once,
        not on every tick. Removals and metadata reloads apply here; a
        *new symbol* raises — warming it up is a network call that must
        go through :meth:`refresh_watchlist_async` (the loop's path,
        Stage-D review MED-2). Tests that add symbols via wires should
        call the async form; the CLI's mirror_hash=False supervisors
        never warm up at all.
        """
        applied = self._detect_cfg_change()
        if applied is None:
            return False
        cfg, roster, added, removed, sig = applied
        self._apply_roster_change(cfg, roster, added, removed, self.clock(), sig)
        return bool(added or removed)

    async def refresh_watchlist_async(self) -> bool:
        """S12b watch, awaiting the new-symbol warm-up (§5.1; MED-2).

        Same as :meth:`refresh_watchlist` but roster *adds* register their
        timer and await the (possibly network) warm-up, bounded by the
        market timeout off the event loop — the form the running loop
        calls every tick.
        """
        applied = self._detect_cfg_change()
        if applied is None:
            return False
        cfg, roster, added, removed, sig = applied
        now = self.clock()
        for symbol in removed:
            self._retire_symbol(symbol, now)
        for symbol in added:
            self._register_symbol(symbol, now)
            await self.warmup_symbol(symbol, now)
        self.cfg = cfg
        self.roster = roster
        self._last_config_sig = sig
        self._rejected_hash = None
        kv_set(self.conn, KEY_WATCHLIST_HASH, self.config_hash())
        return True

    def _register_symbol(self, symbol: str, now: datetime) -> None:
        """Timer registration half of a roster add (no warm-up here)."""
        name = market_timer_name(symbol)
        self.timers.intervals[name] = MARKET_INTERVAL
        self.timers.last_run[name] = None  # fresh: first due at the next wave
        self.timers.miss_count[name] = 0

    def _detect_cfg_change(
        self,
    ) -> tuple[Any, list[str], list[str], list[str], tuple[int, bytes]] | None:
        """Shared S12b gate of refresh_watchlist / refresh_watchlist_async.

        Returns None when nothing applies (unreadable/unchanged/invalid
        content — warnings already logged); otherwise the parsed change
        for the caller to apply (sync: no adds with warm-up; async:
        registers timers + awaits warm-ups).
        """
        try:
            sig = _config_sig(self.cfg_path)
        except OSError as exc:
            self._warn("watchlist-unreadable", {"error": str(exc)[:200]})
            return None
        if sig == self._last_config_sig:
            return None
        if sig[1] == self._rejected_hash:
            self._last_config_sig = sig  # unchanged bad file: don't re-warn
            return None
        try:
            cfg = self._load_config(self.cfg_path)
        except Exception as exc:
            self._rejected_hash = sig[1]
            self._last_config_sig = sig
            self._warn("watchlist-invalid", {"error": str(exc)[:300]})
            return None
        new_order = [str(s) for s in cfg.watchlist]
        added = [s for s in new_order if s not in self.roster]
        removed = [s for s in self.roster if s not in new_order]
        # running roster = surviving agents in their order, then the additions
        roster = [s for s in self.roster if s not in removed] + added
        return cfg, roster, added, removed, sig

    def _apply_roster_change(
        self,
        cfg: Any,
        roster: list[str],
        added: list[str],
        removed: list[str],
        now: datetime,
        sig: tuple[int, bytes],
    ) -> None:
        for symbol in removed:
            self._retire_symbol(symbol, now)
        for symbol in added:
            name = market_timer_name(symbol)
            self.timers.intervals[name] = MARKET_INTERVAL
            self.timers.last_run[name] = None  # fresh: first due at the next wave
            self.timers.miss_count[name] = 0
            if self.warmup_done:
                # Stage-D review MED-2: the real ingest is a network call —
                # only the async path may wait on it; introspection
                # supervisors (mirror_hash=False) never warm up at all.
                raise RuntimeError(
                    "sync refresh_watchlist cannot add symbols; use the "
                    "async loop path (refresh_watchlist_async)"
                )
        self.cfg = cfg
        self.roster = roster
        self._last_config_sig = sig
        self._rejected_hash = None
        if self.mirror_hash:
            kv_set(self.conn, KEY_WATCHLIST_HASH, self.config_hash())

    def _retire_symbol(self, symbol: str, now: datetime) -> None:
        """Roster removal half: retire the timer, keep the DB history."""
        name = market_timer_name(symbol)
        self.timers.intervals.pop(name, None)
        self.timers.last_run.pop(name, None)
        self.timers.miss_count.pop(name, None)
        heartbeat_write(
            self.conn,
            agent=f"MARK-{symbol}",
            ts=now.isoformat(timespec="seconds"),
            status="retired",
            detail="removed from watchlist.yaml (history kept)",
        )

    async def warmup_symbol(self, symbol: str, now: datetime) -> None:
        """New-symbol warm-up: backfill candles before its first MARK brief.

        In production this runs the S04 ingest (``candles.ingest_symbol``,
        network) off the event loop via ``to_thread`` and bounded by the
        market timeout (§5: a slow ingest must not hang the tick); tests
        inject a fake via ``SupervisorWire.ingest``. A failure is a logged
        warning, never a roster-change failure.
        """
        try:
            if self.wire.ingest is not None:
                written = self.wire.ingest(symbol)
            else:
                from skills.semifin import market_client
                from src import candles

                written = await asyncio.wait_for(
                    asyncio.to_thread(
                        candles.ingest_symbol,
                        market_client.CANDLES_DIR,
                        symbol,
                        "1d",
                    ),
                    TIMEOUTS["market"],
                )
            if written > 0:
                heartbeat_write(
                    self.conn,
                    agent=f"MARK-{symbol}",
                    ts=now.isoformat(timespec="seconds"),
                    status="ok",
                    detail=f"warm-up: {written} 1d bars ingested",
                )
            else:
                self._warn(
                    "watchlist-warmup-failed", {"symbol": symbol, "written": written}
                )
        except Exception as exc:
            self._warn(
                "watchlist-warmup-failed",
                {"symbol": symbol, "error": str(exc)[:200]},
            )

    # --- pause / budget / push switches ----------------------------------

    def paused(self) -> bool:
        """True while kv ``paused`` == "1": ticks do nothing, loop stays alive."""
        return kv_get(self.conn, KEY_PAUSED, "0") == "1"

    def set_paused(self, value: bool) -> None:
        kv_set(self.conn, KEY_PAUSED, "1" if value else "0")

    def budget_left(self, now: datetime) -> bool:
        """Hourly LLM pre-gate (§6.3): ceiling from kv max_llm_calls_per_hour."""
        return consume_budget(self.conn, now, budget.max_llm_calls(self.conn))

    def push_enabled(self) -> bool:
        """§5.2 push is opt-in: cfg ``enabled.PUSH`` or kv ``push_enabled``."""
        cfg_flag = bool(self.cfg.enabled.get("PUSH", False))
        kv_flag = (kv_get(self.conn, KEY_PUSH_ENABLED) or "").lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        return cfg_flag or kv_flag

    def _push_args(self, file: Path) -> list[str]:
        """One-shot push argv; ``push_program`` is the test/CLI seam."""
        if self.push_program is not None:
            return [*self.push_program, "--file", str(file)]
        return [
            sys.executable,
            str(self.repo_root / "scripts" / "openpaw_send.py"),
            "--file",
            str(file),
        ]

    async def push_non_hold(self, written: list[tuple[str, str, Path]]) -> int:
        """§5.2: one bounded subprocess spawn per rendered non-HOLD file.

        The bot is never conversed with (exit 0/2/1 contract); a spawn
        failure or timeout is a logged skip — never a loop crash. The
        fire-discipline caps (1/h, 3/day per symbol, per-proposal once)
        live inside scripts/openpaw_send.py's kv state, whose in-flight
        attempt marker is persisted before the transport runs — a kill
        on timeout here cannot re-arm the caps (Stage-D review HIGH-2).
        Push defaults OFF (``push_enabled()`` gate) so tests and demos
        stay hermetic.
        """
        if not self.push_enabled() or not written:
            return 0
        spawned = 0
        for _, _, file in written:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *self._push_args(file),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except Exception as exc:
                _beat(
                    self.conn,
                    "PUSH",
                    self.clock,
                    "error",
                    f"spawn failed: {str(exc)[:120]}",
                )
                continue
            spawned += 1
            try:
                code = await asyncio.wait_for(proc.wait(), PUSH_TIMEOUT_S)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                _beat(self.conn, "PUSH", self.clock, "error", "push timeout")
                continue
            if code == 0:
                _beat(self.conn, "PUSH", self.clock, "ok", f"sent {file.name}")
            elif code in (1, 2):
                _beat(
                    self.conn,
                    "PUSH",
                    self.clock,
                    "skipped",
                    (
                        f"{file.name} (bot down/transport)"
                        if code == 1
                        else f"{file.name} (fire-discipline skip)"
                    ),
                )
            else:
                _beat(
                    self.conn, "PUSH", self.clock, "error", f"{file.name} exit {code}"
                )
        return spawned

    # --- agent kinds --------------------------------------------------------

    def _market_fleet(self, symbols: list[str]) -> MarketFleet:
        if self.wire.market is not None:
            return self.wire.market(symbols)
        return MarketFleet(
            symbols,
            model=self.market_model,
            tier="B",
            tools_factory=self.wire.market_tools_factory,
            llm_factory=self.wire.llm_factory,
            conn=self.conn,
            clock=self.clock,
            timeout_s=TIMEOUTS["market"],
        )

    def _market_prompt_builder(self) -> Callable[[str], JsonDict]:
        from skills.semifin import market_client  # lazy: only in real runs

        def builder(symbol: str) -> JsonDict:
            quote = market_client.get_quote(symbol)
            history = market_client.get_history(symbol, timeframe="1d", limit=30)
            bars = list(history.get("bars") or [])[-30:]
            fx = market_client.get_fx_rate("EURUSD=X")
            rate = fx.get("rate")
            return market_prompt(
                symbol,
                quote,
                bars,
                str(rate) if rate else None,
                self.clock().isoformat(timespec="seconds"),
            )

        return builder

    async def _run_market_and_beat(self, symbols: list[str]) -> Any:
        """Whole MARK wave under one wait_for; per-symbol bookkeeping.

        A symbol with a brief this wave is marked; without one (or on a
        wave timeout) it tallies a miss. Ladder FLOORS_ONLY ⇒ the wave is
        a recorded no-op skip (briefs would burn hops the ladder forbids).
        """
        if not symbols:
            return {}
        if budget.ladder_state(self.conn, self.clock()) == budget.FLOORS_ONLY:
            now = self.clock()
            for symbol in symbols:
                self.timers.mark(market_timer_name(symbol), now)
                _beat(
                    self.conn,
                    f"MARK-{symbol}",
                    self.clock,
                    "skipped",
                    "budget cut (ladder)",
                )
            return {}
        fleet = self._market_fleet(symbols)
        try:
            briefs = await asyncio.wait_for(
                fleet.run_wave(self._market_prompt_builder()), TIMEOUTS["market"]
            )
        except asyncio.TimeoutError:
            for symbol in symbols:
                self.timers.miss(market_timer_name(symbol))
                _beat(self.conn, f"MARK-{symbol}", self.clock, "error", "wave timeout")
            return {}
        now = self.clock()
        for symbol in symbols:
            name = market_timer_name(symbol)
            if symbol in briefs:
                self.timers.mark(name, now)
                _beat(self.conn, f"MARK-{symbol}", self.clock, "ok", "brief written")
            else:
                self.timers.miss(name)
                _beat(
                    self.conn,
                    f"MARK-{symbol}",
                    self.clock,
                    "error",
                    "no brief this wave (dead-lettered)",
                )
        return briefs

    async def _run_analyst(self, kind: str) -> Any:
        """NEWS/SECTOR single-agent run; a wire runner overrides the class."""
        runner = self.wire.news_runner if kind == "news" else self.wire.sector_runner
        if runner is not None:
            return await runner(self.cfg)
        if kind == "news":
            from src.agents.news_analyst import NewsAnalyst

            agent: Any = NewsAnalyst(self.cfg, self.conn, clock=self.clock)
        else:
            from src.agents.sector_analyst import SectorAnalyst

            agent = SectorAnalyst(self.cfg, self.conn, clock=self.clock)
        return await asyncio.wait_for(agent.run(), TIMEOUTS[kind])

    async def _run_scout(self) -> JsonDict:
        if self.wire.scout_runner is not None:
            return await self.wire.scout_runner(self.cfg)
        from src.agents.scout import ScoutAgent

        agent = ScoutAgent(self.cfg, self.conn, clock=self.clock)
        return await asyncio.wait_for(agent.run(), TIMEOUTS["scout"])

    # --- the proposal barrier (deterministic, no LLM) ------------------------

    def run_proposal_cycle(
        self, *, symbols: list[str] | None = None, force: bool = False
    ) -> list[tuple[str, str, Path]]:
        """§5 merge barrier: one deterministic builder pass over the roster.

        Reuses scripts/propose.py internals (no LLM); non-HOLD proposals
        render to ``results/proposals/…`` plus one row each (older open
        rows supersede). Runs AFTER the analyst gather completes, never
        concurrently with it.
        """
        propose = self.propose
        # §7.2 mirror marks: the cycle's depot load ALSO mirrors the merged
        # state (previously supervisor-internal only) and enriches it with
        # offline candle marks (value_/total_equity) for the §5.3 digest.
        # FX pairs come from the watchlist config (held ccy → pair, may be
        # absent); missing offline data just omits mark keys (§11).
        fx = self.cfg.fx
        fx_mark_dir = self.repo_root / "data" / "candles"
        try:
            depot = propose.load_depot_state(
                self.conn,
                mirror=True,
                marks_dir=fx_mark_dir,
                fx_pairs=dict(fx.pairs) if fx is not None else None,
            )
        except (OSError, ValueError, TypeError):
            depot = propose.empty_depot_state()  # documented §12 fallback
        # §7.2 sizing: non-base cash converts only via caller-injected
        # offline rates (decision.cash_in_currency) — without them every
        # USD/CHF-quoted symbol is capped at zero cash ("buy:no-cash")
        # while EUR (the depot base) symbols trade normally. Same offline
        # store + pairs as the §7.2 mirror above; missing closes are
        # skipped (never invented).
        fx_rates = (
            _mirror_fx_rates(
                fx_mark_dir,
                dict(fx.pairs) if fx is not None else {},
                (depot.currency or "EUR").strip().upper(),
            )
            if fx is not None
            else {}
        )
        risk_cfg = propose.load_risk_config()
        now = self.clock()
        symbols = symbols if symbols is not None else list(self.roster)
        written: list[tuple[str, str, Path]] = []
        for symbol in symbols:
            # S23b PROPOSAL window gate: outside the venue's emission window
            # ⇒ no LLM-level work, no row, no file, no push; the §8
            # deterministic floor is suppressed too (overnight rows must not
            # re-appear as tradable levels the next morning). force=True
            # (CLI run-once --force-stale) bypasses the gate by design.
            if not force and self.cfg.calendar is not None:
                ok, reason = self.cfg.calendar.venue_window(
                    self.cfg.venue_for(symbol), now, symbol
                )
                if not ok:
                    _beat(
                        self.conn,
                        f"PROPOSAL-{symbol}",
                        self.clock,
                        "skipped",
                        f"venue-window-closed: {reason}",
                    )
                    continue
            try:
                briefs = propose._load_briefs(self.conn, symbol)
                outcome = propose.assemble(
                    symbol,
                    briefs,
                    now=now,
                    depot=depot,
                    risk_cfg=risk_cfg,
                    conn=self.conn,
                    quote_currency=propose._quote_currency(symbol, self.cfg),
                    fx_rates=dict(fx_rates),
                    force=force,
                )
            except Exception as exc:
                self._warn(
                    "proposal-symbol-failed",
                    {"symbol": symbol, "error": str(exc)[:200]},
                )
                continue
            if outcome is None:
                continue  # no/stale briefs for this symbol: skip
            proposal, gate_results = outcome
            if proposal["action"] in ("HOLD", "WATCH"):
                continue
            file_path = (
                self.repo_root
                / "results"
                / "proposals"
                / f"{str(proposal['created_ts'])[:10]}-{symbol}.md"
            )
            file_path.parent.mkdir(parents=True, exist_ok=True)
            row_id = propose._write_proposal_row(self.conn, proposal, gate_results)
            # The §5.2 push key: write after the row insert so the rendered
            # file carries PROPOSAL-ID (per-proposal fire-discipline dedupe).
            file_path.write_text(
                propose.render(proposal, gate_results, briefs, proposal_id=row_id),
                encoding="utf-8",
            )
            propose.supersede_open_proposals(self.conn, symbol, row_id)
            written.append((symbol, str(proposal["action"]), file_path))
        return written

    # --- bookkeeping -----------------------------------------------------------

    def _record_skip(self, name: str, detail: str) -> None:
        self.timers.mark(name, self.clock())
        _beat(self.conn, name.upper(), self.clock, "skipped", detail)

    def _record_miss(self, name: str, exc: BaseException | None = None) -> None:
        count = self.timers.miss(name)
        if self.timers.frozen(name):
            detail = f"frozen after {count} consecutive misses"
        elif exc is not None:
            detail = f"{type(exc).__name__}: {str(exc)[:180]}"
        else:
            detail = "failed"
        _beat(self.conn, name.upper(), self.clock, "error", detail)

    def _kind_enabled(self, kind: str) -> bool:
        """§6.3 manual per-kind switch; an absent flag ⇒ enabled."""
        return self.cfg.enabled.get(kind.upper(), True)

    # --- the loop ----------------------------------------------------------------

    async def tick_once(self) -> JsonDict:
        """One tick: pause → watchlist → budget → fan-out → barrier → scout.

        Paused ⇒ no DB writes, no timers, no LLM, no push. Always returns
        a small JSON-friendly summary dict.
        """
        if self.paused():
            return {"paused": True}
        await self.refresh_watchlist_async()
        now = self.clock()
        due = self.timers.due_agents(now)
        market_dues = [
            n.removeprefix("market-") for n in due if n.startswith("market-")
        ]
        kind_dues = [n for n in due if n in RUN_KINDS]

        # S23a MARK venue gate: symbols of closed venues skip the wave and
        # go through _record_skip (which re-marks the timer ⇒ the §5 miss
        # counter never advances, closed hours can never freeze the agent).
        market_open: list[str] = []
        if self.cfg.calendar is None:
            market_open = market_dues
        else:
            for symbol in market_dues:
                ok, reason = self.cfg.calendar.venue_open(
                    self.cfg.venue_for(symbol), now, symbol
                )
                if ok:
                    market_open.append(symbol)
                else:
                    self._record_skip(
                        market_timer_name(symbol), f"venue-closed: {reason}"
                    )

        # Budget pre-gate: whole-cycle admission for LLM kinds (§6.3). The
        # deterministic-floor proposal builder is exempt from the pre-gate.
        llm_dues = [k for k in kind_dues if k != "proposal"]
        run_kinds = set(kind_dues)
        if llm_dues and not self.budget_left(now):
            run_kinds -= {"news", "sector", "scout"}
            _beat(
                self.conn,
                "SUPERVISOR",
                self.clock,
                "skipped",
                "budget ceiling hit: news/sector/scout skipped this cycle",
            )
        run_kinds = {k for k in run_kinds if self._kind_enabled(k)}

        tasks: list[tuple[str, Awaitable[Any]]] = []
        if market_open:
            tasks.append(("market", self._run_market_and_beat(market_open)))
        if "news" in run_kinds:
            tasks.append(("news", self._run_analyst("news")))
        if "sector" in run_kinds:
            tasks.append(("sector", self._run_analyst("sector")))
        results = await asyncio.gather(
            *(fut for _, fut in tasks), return_exceptions=True
        )
        briefs: dict[str, Any] = {}
        for (kind, _), res in zip(tasks, results, strict=True):
            if kind == "market":
                if isinstance(res, BaseException):
                    self._warn("market-wave-failed", {"error": str(res)[:200]})
                    for symbol in market_dues:
                        self.timers.miss(market_timer_name(symbol))
                else:
                    briefs = dict(res or {})
            else:
                self._absorb_kind(kind, res)

        # SCOUT: off-cycle daily timer (24 h cap enforced inside ScoutAgent).
        if "scout" in run_kinds:
            await self._run_and_beat_scout()

        # PROPOSAL: deterministic floor, always allowed, strictly post-barrier.
        if self.timers.due("proposal", now) and not self.timers.frozen("proposal"):
            await self._run_and_beat_proposal()

        return {"paused": False, "due": due, "briefs": list(briefs)}

    def _absorb_kind(self, kind: str, res: Any) -> None:
        if isinstance(res, BaseException):
            if isinstance(res, BudgetCutError):
                self._record_skip(kind, "budget cut (ladder)")
            else:
                self._record_miss(kind, res)
            return
        self.timers.mark(kind, self.clock())
        _beat(self.conn, kind.upper(), self.clock, "ok")

    async def _run_and_beat_scout(self) -> None:
        try:
            out = await asyncio.wait_for(self._run_scout(), TIMEOUTS["scout"])
        except asyncio.TimeoutError:
            self._record_miss("scout", TimeoutError("scout timeout"))
            return
        except BudgetCutError:
            self._record_skip("scout", "budget cut (ladder)")
            return
        except Exception as exc:
            self._record_miss("scout", exc)
            return
        if out.get("skipped"):
            self._record_skip("scout", str(out.get("reason", "skipped")))
        else:
            self.timers.mark("scout", self.clock())
            _beat(
                self.conn,
                "SCOUT",
                self.clock,
                "ok",
                f"{int(out.get('candidates') or 0)} candidate(s)",
            )

    async def _run_and_beat_proposal(self) -> None:
        try:
            written = await asyncio.wait_for(
                asyncio.to_thread(self.run_proposal_cycle), TIMEOUTS["proposal"]
            )
        except Exception as exc:  # TimeoutError is an Exception subclass here
            self._record_miss("proposal", exc)
            return
        self.timers.mark("proposal", self.clock())
        _beat(
            self.conn, "PROPOSAL", self.clock, "ok", f"cycle: {len(written)} action(s)"
        )
        await self.push_non_hold(written)

    async def run_forever(self, poll_seconds: float = 30.0) -> None:
        """§5 loop: tick → sleep(poll) — long-running, tmux-able.

        A tick exception is dead-lettered (``tick-error``) and the loop
        continues; paused ticks are no-ops (tick_once returns early).
        S18 single-instance lock: acquired once before the loop, renewed
        every ``LOCK_RENEW_INTERVAL`` s, released on clean exit. SIGTERM /
        SIGHUP cancel the loop task so the ``finally`` releases the lock
        (a SIGKILL skips it; the next start waits out the stale window).
        """
        if not instance_lock_acquire(self.conn, self.clock):
            self._warn("instance-lock-refused", {"reason": "another live holder"})
            raise SystemExit(2)
        last_renew = self.clock()
        instance_lock_renew(self.conn, self.clock)
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        installed_sigs: list[int] = []
        if task is not None:
            for sig in (signal.SIGTERM, signal.SIGHUP):
                try:
                    loop.add_signal_handler(sig, task.cancel)
                    installed_sigs.append(sig)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass  # non-main-thread / exotic loop: fall back to default
        try:
            while True:
                try:
                    await self.tick_once()
                except Exception as exc:
                    self._warn("tick-error", {"error": str(exc)[:200]})
                await asyncio.sleep(poll_seconds)
                if (self.clock() - last_renew).total_seconds() >= LOCK_RENEW_INTERVAL:
                    instance_lock_renew(self.conn, self.clock)
                    last_renew = self.clock()
        finally:
            for sig in installed_sigs:
                with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                    loop.remove_signal_handler(sig)
            instance_lock_release(self.conn, self.clock)

    async def run_once(self, kind: str) -> JsonDict:
        """Manual single cycle of one kind (CLI ``run-once``)."""
        if kind not in RUN_KINDS:
            raise ValueError(f"unknown kind {kind!r}; expected one of {RUN_KINDS}")
        now = self.clock()
        if kind == "market":
            out = await self._run_market_and_beat(list(self.roster))
            return {"briefs": list(dict(out or {}))}
        if kind == "scout":
            await self._run_and_beat_scout()
            return {"last_run": kv_get(self.conn, "scout_last_run")}
        if kind == "proposal":
            try:
                written = self.run_proposal_cycle()
            except Exception as exc:
                self._record_miss("proposal", exc)
                return {"error": str(exc)[:200]}
            self.timers.mark("proposal", now)
            _beat(
                self.conn,
                "PROPOSAL",
                self.clock,
                "ok",
                f"cycle: {len(written)} action(s)",
            )
            await self.push_non_hold(written)
            return {"written": [(s, a, str(p)) for s, a, p in written]}
        # news / sector: §6.3 manual cycle — per-kind switch first, then
        # the budget pre-gate.
        if not self._kind_enabled(kind):
            self._record_skip(kind, "disabled by config")
            return {"skipped": "disabled"}
        if not self.budget_left(now):
            self._record_skip(kind, "budget ceiling hit (pre-gate)")
            return {"skipped": "budget-hit"}
        try:
            await self._run_analyst(kind)
        except BudgetCutError:
            self._record_skip(kind, "budget cut (ladder)")
            return {"skipped": "budget-cut"}
        except Exception as exc:
            self._record_miss(kind, exc)
            return {"error": str(exc)[:200]}
        self.timers.mark(kind, now)
        _beat(self.conn, kind.upper(), self.clock, "ok")
        return {"ok": True}
