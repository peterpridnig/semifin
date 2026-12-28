"""SemiFin external-universe screener — S10b ``screen_candidates()`` (§4.5).

The SCOUT agent's one new tool: pull an *external* universe from the
``sector:`` config (§7.1 ``universe_seeds``, default ``["^SOX",
"NASDAQ-100", "DAX/MDAX"]``), map each seed to constituent tickers, fetch
light metadata via yfinance and filter to the sector keywords — returning
``candidates`` for the scout's shortlisting, never as watchlist edits.

!!! GUARD EXEMPTION — READ-ONLY-CONTEXT-ONLY !!! (§11)

    This module is the single additional exemption from the §11 symbol
    guard: the tickers it touches are deliberately OUTSIDE the config
    allowlist — that is the entire point of screening beyond the
    watchlist. The exemption applies ONLY here and ONLY because this
    module is read-only context gathering; it is implemented as a separate
    tool object that market/news tools cannot call. It MUST NOT leak into
    ``market_client`` or ``news_client`` — their tools still gate every
    symbol through ``WatchlistConfig.is_allowed()`` (rejected pre-API;
    pinned by their own suites and by
    ``tests/test_screener.py::test_screened_symbol_still_guarded_for_market_client``).
    A screened symbol is analyzable by no other tool until the user edits
    ``watchlist.yaml`` and the S01 validation gate accepts it (§4.5:
    "candidates are data, not config").

Universe seeds + hard per-run limits (§4.5: ≤ 3 pages, ≤ 100 symbols,
~1 req/s):
- a "page" is one yfinance **batch fetch for a universe seed**
  (``Ticker(seed).constituents`` / ``.info['holdings']``): at most
  :data:`MAX_PAGES_PER_RUN` live seed pages per run; each per-symbol
  metadata fetch is a *symbol* fetch instead (≤ 100/screen, one sleep of
  ~1 s between fetches) — :class:`ScreenerRun` counts both and asserts
  the caps BEFORE each call (abort, not post-hoc);
- live constituent shapes are handled defensively first
  (``.constituents`` property, then ``.info['holdings']``); when both come
  back empty/unavailable the matching embedded snapshot is used — module
  constants, "snapshot 2026-12, user-editable", mirrored (for user edits)
  in ``skills/semifin/_universe_snapshots.json``;
- unknown seed keys: skipped with a ``stats.skipped_seeds`` row — never
  raising the whole run;
- symbols with unusable metadata: dropped silently, counted in
  ``stats.filtered_out``;
- keyword filter: §7.1 ``sector.keywords`` (case-insensitive) over
  name/shortName/sector — plus the seed-independent signal "info industry
  contains 'semiconductor'".

House posture: money crosses the yfinance boundary exactly once and lands
as a decimal-string (``market_cap`` never a float), read-only
``Ticker`` access, no DB/config/watchlist writes, injected sleeper for the
~1 req/s cadence, and the ``set_yfinance`` seam mirroring
``market_client``'s stub pattern. Output is screening context — **not
financial advice**.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from skills.semifin.config import WatchlistConfig
from skills.semifin.market_client import ToolCallLogger

__all__ = [
    "DAX_MDAX_TECH_FALLBACK",
    "MAX_PAGES_PER_RUN",
    "MAX_SYMBOLS_PER_RUN",
    "NASDAQ_100_FALLBACK",
    "RATE_LIMIT_SECONDS",
    "SCREENER_TOOL_NAMES",
    "SOXX_FALLBACK",
    "ScreenerRun",
    "UniversePagesExceeded",
    "UniverseSymbolsExceeded",
    "resolve_universe_seed",
    "screen_candidates",
    "set_clock",
    "set_log_path",
    "set_sleeper",
    "set_yfinance",
]

# --- hard per-run limits (§4.5) ---------------------------------------------------

MAX_PAGES_PER_RUN = 3
MAX_SYMBOLS_PER_RUN = 100
RATE_LIMIT_SECONDS = 1.0


# --- module injectables (tests override; real defaults below) ---------------------

_REPO_TOP = Path(__file__).resolve().parents[2]
LOG_PATH: Path = _REPO_TOP / "logs" / "tool_calls.jsonl"

_PERF: Callable[[], float] = time.perf_counter

_YF: Any = None  # set_yfinance(mod); lazily imported on first real use
_SLEEPER: Callable[[float], None] = time.sleep


def _utc_now() -> datetime:
    return datetime.now(UTC)


_CLOCK: Callable[[], datetime] = _utc_now

# cached audit writer for _timed (invalidated when LOG_PATH/_CLOCK changes;
# ToolCallLogger is imported above — see _timed)
_LOGGER: ToolCallLogger | None = None
_LOGGER_KEY: tuple[Path, int] | None = None


def set_log_path(path: Path) -> None:
    """Point the module audit log at ``path`` (tests: tmp_path)."""
    global LOG_PATH  # noqa: PLW0603 — module injectable, test-only
    LOG_PATH = path


def set_clock(fn: Callable[[], datetime]) -> None:
    """Inject a fake clock for audit timestamps (fake-clock tests)."""
    global _CLOCK  # noqa: PLW0603 — module injectable, test-only
    _CLOCK = fn


def set_yfinance(mod: Any) -> None:
    """Inject the yfinance seam (market_client-style; tests: stub module).

    ``set_yfinance(None)`` restores the lazy-real-import default.
    """
    global _YF  # noqa: PLW0603 — module injectable, test-only
    _YF = mod


def _yf_module() -> Any:
    """The injected seam wins; else sys.modules stub; else a lazy real import.

    Precedence: ``set_yfinance`` (tests) > a stub already in ``sys.modules``
    (market_client-style tests) > the real yfinance, imported lazily so a
    missing package only breaks a screen, never the import.
    """
    if _YF is not None:
        return _YF
    if "yfinance" in sys.modules:
        return sys.modules["yfinance"]
    import yfinance as yf  # lazy: missing package only breaks a screen, not import

    return yf


def set_sleeper(fn: Callable[[float], None]) -> None:
    """Inject the cadence sleeper (tests: no-op / recorder; default ~1 req/s)."""
    global _SLEEPER  # noqa: PLW0603 — module injectable, test-only
    _SLEEPER = fn


# --- fallback static lists (snapshot 2026-12, user-editable) ----------------------
#
# Best-effort embedded mirrors of the user-editable
# ``skills/semifin/_universe_snapshots.json`` — deliberately partial for
# SOXX / DAX / MDAX coverage, never a live index guarantee. These serve the
# §4.5 static fallback when the live yfinance shapes for a seed fail.

# snapshot 2026-12, user-editable — SOXX top ~30 US semis by weight
SOXX_FALLBACK: list[str] = [
    "NVDA",
    "AVGO",
    "AMD",
    "TXN",
    "QCOM",
    "INTC",
    "AMAT",
    "MU",
    "ADI",
    "KLAC",
    "LRCX",
    "MCHP",
    "MPWR",
    "MRVL",
    "ON",
    "NXPI",
    "SWKS",
    "TER",
    "GFS",
    "CDNS",
    "SNPS",
    "COHR",
    "FSLR",
]

# snapshot 2026-12, user-editable — NASDAQ-100 constituents (live index
# snapshot from Wikipedia's "List of NASDAQ-100 companies", 2026-12); the
# index carries 101 names of which 3 were pre-IPO/private at snapshot time
# (ANT, SPCX, MDLN) and HON was mid name-consolidation (HONA) — excluded so
# every fallback name is yfinance-fetchable; GOOG/GOOGL both carried.
NASDAQ_100_FALLBACK: list[str] = [
    "AAPL",
    "ABNB",
    "ADBE",
    "ADI",
    "ADP",
    "ADSK",
    "AEP",
    "ALAB",
    "AMAT",
    "AMD",
    "AMGN",
    "AMZN",
    "APP",
    "ARM",
    "ASML",
    "AVGO",
    "AXON",
    "BKNG",
    "BKR",
    "CCEP",
    "CDNS",
    "CEG",
    "CMCSA",
    "COST",
    "CPRT",
    "CRWD",
    "CSCO",
    "CSX",
    "CTAS",
    "DASH",
    "DDOG",
    "EXC",
    "FANG",
    "FAST",
    "FER",
    "FTNT",
    "GEHC",
    "GILD",
    "GM",
    "GOOG",
    "GOOGL",
    "HLT",
    "HON",
    "IDXX",
    "INTC",
    "INTU",
    "ISRG",
    "KDP",
    "KLAC",
    "KMB",
    "LIN",
    "LITE",
    "LRCX",
    "MAR",
    "MDLZ",
    "MELI",
    "META",
    "MNST",
    "MPWR",
    "MRNA",
    "MRVL",
    "MSFT",
    "MSTR",
    "MU",
    "NBIS",
    "NFLX",
    "NVDA",
    "NXPI",
    "ORLY",
    "PANW",
    "PAYX",
    "PCAR",
    "PDD",
    "PEP",
    "PLTR",
    "PYPL",
    "QCOM",
    "REGN",
    "RKLB",
    "ROP",
    "ROST",
    "SBUX",
    "SHOP",
    "SNDK",
    "SNPS",
    "STX",
    "TER",
    "TMUS",
    "TRI",
    "TSLA",
    "TTWO",
    "TXN",
    "VRTX",
    "WDAY",
    "WDC",
    "WMT",
    "XEL",
]

# snapshot 2026-12, user-editable — DAX/MDAX technology names, a small
# explicit list; the DAX/MDAX are not semis-heavy — the screener's keyword
# filter + "semiconductor"-industry signal pick the tech/semi names out of
# this seed. Every ticker was yfinance-verified in the S10b snapshot probe
# (AF4.DE / OSR.DE shapes were 404 at snapshot time and stayed out).
DAX_MDAX_TECH_FALLBACK: list[str] = [
    "IFX.DE",  # Infineon — Semiconductors
    "SAP.DE",  # SAP — Software - Application
    "SIE.DE",  # Siemens — industrial tech
    "ENR.DE",  # Siemens Energy — power-semis adjacency
    "AIXA.DE",  # Aixtron — Semiconductor Equipment
    "BC8.DE",  # Bechtle — IT services
    "JEN.DE",  # Jenoptik — photonics / Electronic Components
    "NEM.DE",  # Nemetschek — software
    "TMV.DE",  # TeamViewer — software
    "UT8.DE",  # United Internet — software
]

_FALLBACKS_BY_SEED: dict[str, list[str]] = {
    "^SOX": SOXX_FALLBACK,
    "SOXX": SOXX_FALLBACK,
    "SMH": SOXX_FALLBACK,
    "NASDAQ-100": NASDAQ_100_FALLBACK,
    "NDX": NASDAQ_100_FALLBACK,
    "DAX/MDAX": DAX_MDAX_TECH_FALLBACK,
}


# --- ScreenerRun: the per-run counter context (caps asserted BEFORE calls) --------


class UniversePagesExceeded(RuntimeError):
    """The ≤ 3 pages per-run budget (§4.5) would be exceeded by a fetch."""


class UniverseSymbolsExceeded(RuntimeError):
    """The ≤ 100 symbols per-run budget (§4.5) would be exceeded."""


@dataclass
class ScreenerRun:
    """Per-run counter for the §4.5 screener caps; asserted BEFORE each call.

    Every yfinance access (the universe-seed page and each per-symbol
    metadata fetch) goes through :meth:`spend_page` / :meth:`take_symbol`,
    so a too-large universe aborts with the concrete cap error before the
    request is attempted; skipped seed keys are recorded here.
    """

    max_pages: int = MAX_PAGES_PER_RUN
    max_symbols: int = MAX_SYMBOLS_PER_RUN
    pages_used: int = 0
    symbols_fetched: int = 0
    skipped_seeds: list[str] = field(default_factory=list)

    def spend_page(self, what: str) -> None:
        if self.pages_used >= self.max_pages:
            raise UniversePagesExceeded(
                f"page budget exhausted ({self.max_pages} pages/run) — "
                f"refusing yfinance fetch for {what!r} (§4.5 caps)"
            )
        self.pages_used += 1

    def take_symbol(self, symbol: str) -> None:
        if self.symbols_fetched >= self.max_symbols:
            raise UniverseSymbolsExceeded(
                f"symbol budget exhausted ({self.max_symbols}/run) — refusing "
                f"metadata fetch for {symbol!r} (§4.5 caps)"
            )
        self.symbols_fetched += 1


# --- yfinance payload shaping (defensive: both live shapes) ------------------------


def _extract_constituents(constituents: object) -> list[str]:
    """Normalize the live ``Ticker.constituents`` payload shape(s)."""
    if constituents is None:
        return []
    if isinstance(constituents, (list, tuple, set)):
        return [str(item) for item in constituents]
    if isinstance(constituents, dict):
        for key in ("holdings", "constituents", "components", "symbols"):
            inner = constituents.get(key)
            if isinstance(inner, (list, tuple, set)):
                return [str(item) for item in inner]
        if constituents and all(isinstance(k, str) for k in constituents):
            return [str(k) for k in constituents]  # {TICKER: weight, …}
        return []
    df_flag = getattr(constituents, "empty", None)
    if df_flag is False:  # DataFrame-like (real yfinance returns a DataFrame here)
        for col in ("Symbol", "symbol", "Ticker", "ticker", "constituent"):
            if col in getattr(constituents, "columns", ()):
                try:
                    return [str(v) for v in constituents[col].tolist()]
                except Exception:  # broken payload → the fallback path decides
                    return []
    return []


def _extract_holdings(info: object) -> list[str]:
    """Normalize the ``info['holdings']`` payload: list of str/maps or dict."""
    if not isinstance(info, dict):
        return []
    holdings = info.get("holdings")
    if holdings is None:
        return []
    if isinstance(holdings, (list, tuple, set)):
        out: list[str] = []
        for item in holdings:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict):
                for key in ("symbol", "Symbol", "ticker", "Ticker"):
                    v = item.get(key)
                    if isinstance(v, str) and v.strip():
                        out.append(v.strip())
                        break
        return out
    if isinstance(holdings, dict):  # {TICKER: weight, …}
        return [str(k) for k in holdings]
    return []


def _norm_cap(value: object) -> str | None:
    """marketCap value → decimal-string (None when absent/unparseable).

    The single sanctioned bridge to the metadata payload: floats cross as
    ``Decimal(str(v))`` exactly once here; anything unparseable degrades
    to ``None`` (a cap is optional context, never poison for a screen row).
    """
    if value is None or isinstance(value, (bool, bytes)):
        return None
    if isinstance(value, Decimal):
        return str(value) if value.is_finite() else None
    if isinstance(value, (int, float)):
        d = Decimal(str(value))
        if not d.is_finite():  # NaN and Inf both die here
            return None
        return _canonical_cap(d)
    if isinstance(value, str):
        s = value.strip().replace(",", "").replace("$", "")
        if not s:
            return None
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None
        if not d.is_finite():
            return None
        return _canonical_cap(d)
    return None


def _canonical_cap(d: Decimal) -> str:
    """Canonical decimal-string: integral values lose a float-ish trailing ``.0``."""
    if d == d.to_integral_value():
        return str(d.to_integral_value())
    return str(d)


def _norm_name(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


# --- seed → constituents mapping ---------------------------------------------------


def _constituents_from_live_seed(yf: Any, seed: str, run: ScreenerRun) -> list[str]:
    """One yfinance page for a seed: ``.constituents`` first, then
    ``.info['holdings']``.

    Empty/unavailable shapes (both live variants) yield ``[]`` — the caller
    decides between the embedded snapshot and a skip. The live fetch costs
    one of the run's ≤ 3 pages (a page = a seed batch fetch, §4.5) and is
    asserted before the call.
    """
    run.spend_page(f"seed page {seed}")
    ticker = yf.Ticker(seed)
    with suppress(Exception):  # broken shape → holdings fallback below
        symbols = _extract_constituents(getattr(ticker, "constituents", None))
        if symbols:
            return symbols
    try:
        info = ticker.info
        info = info() if callable(info) else info  # yf >=0.2.x shape
    except Exception:  # live payload shape failures degrade to fallback
        info = None
    return _extract_holdings(info)


def resolve_universe_seed(
    seed: str,
    run: ScreenerRun,
    sector: Any = None,  # SectorConfig — seam symmetry; resolver is seed-driven
    cfg: WatchlistConfig | None = None,
) -> tuple[list[str], str]:
    """Map a §7.1 universe seed to constituent tickers (live, else fallback).

    The live try costs one of the ≤ 3 pages (§4.5: a page is a seed batch
    fetch) and is open to every seed key — including unknown ones, whose
    empty result then lands in ``stats.skipped_seeds`` (never fatal).
    Failure, an empty/unavailable shape or a page budget already exhausted
    degrade to the matching embedded snapshot ("snapshot 2026-12,
    user-editable" — costs zero pages) or an empty skip.
    """
    if run.pages_used >= run.max_pages:
        fallback = _FALLBACKS_BY_SEED.get(seed)
        if fallback is not None:
            return list(fallback), "fallback"
        run.skipped_seeds.append(seed)
        return [], "skip"
    try:
        symbols = _constituents_from_live_seed(_yf_module(), seed, run)
    except Exception:  # a broken seed fetch degrades, never raises the run
        symbols = []
    if symbols:
        return symbols, "live"
    fallback = _FALLBACKS_BY_SEED.get(seed)
    if fallback is not None:
        return list(fallback), "fallback"
    run.skipped_seeds.append(seed)
    return [], "skip"


# --- sector keyword filter (§7.1 keywords + industry signal) -----------------------


def _match_keyword(info: dict[str, Any], keywords: list[str]) -> str | None:
    """First matching keyword (case-insensitive) across the metadata strings.

    ``industry`` containing "semiconductor" is the seed-independent signal
    and wins even when no §7.1 keyword matches on name/shortName/sector.
    Accepts both the raw ``Ticker.info`` shape and
    :func:`_fetch_symbol_metadata`'s shaped row (``"name"``).
    """
    industry = _norm_name(info.get("industry"))
    if "semiconductor" in industry.lower():
        return "industry:semiconductor"
    joined = "|".join(
        h
        for h in (
            _norm_name(info.get("longName")),
            _norm_name(info.get("shortName")),
            _norm_name(info.get("name")),
            _norm_name(info.get("sector")),
            industry,
        )
        if h
    ).lower()
    for kw in keywords:
        needle = str(kw).strip().lower()
        if needle and needle in joined:
            return needle
    return None


# --- per-symbol metadata fetch (one page per Ticker call) --------------------------


def _fetch_symbol_metadata(symbol: str, run: ScreenerRun) -> dict[str, Any] | None:
    """One yfinance Ticker metadata fetch → light dict (name/ccy/mcap/industry).

    A symbol fetch (≤ 100/run, asserted pre-call), not counted against the
    ≤ 3 seed-page budget (pages = universe batch fetches, §4.5 design B).
    ``None`` when the payload is unusable (no name) — the caller drops the
    symbol silently but the attempt counts in ``filtered_out``.
    """
    run.take_symbol(symbol)
    ticker = _yf_module().Ticker(symbol)
    info: object = None
    fi: object = None
    try:
        fi = ticker.fast_info
    except Exception:
        fi = None
    try:
        info = ticker.info
        info = info() if callable(info) else info  # yf >=0.2.x may be a method
    except Exception:
        info = None
    info = info if isinstance(info, dict) else {}
    name = _norm_name(info.get("longName")) or _norm_name(info.get("shortName"))
    if not name:
        return None
    currency = (
        fi.get("currency") if isinstance(fi, dict) else getattr(fi, "currency", None)
    )
    currency = _norm_name(currency) or _norm_name(info.get("currency"))
    return {
        "name": name,
        "currency": currency.upper() if currency else None,
        "market_cap": _norm_cap(info.get("marketCap")),
        "industry": _norm_name(info.get("industry")),
        "sector": _norm_name(info.get("sector")),
    }


# --- the tool ----------------------------------------------------------------------


def _timed(tool: str, args: dict[str, Any], fn: Callable[[], Any]) -> Any:
    """Screener-local audit wrapper — one JSONL line, pass or fail.

    Mirrors ``market_client._timed`` (S05) but with the screener's own
    ``LOG_PATH``/``_CLOCK`` so the two modules inject their paths
    independently in tests. ``args`` is secrets-free (§11). The writer is
    cached per (LOG_PATH, _CLOCK) pair — a new fd only opens when the path
    or clock changes, not on every call (B2 nit: an fd per call is pure
    overhead).
    """
    global _LOGGER, _LOGGER_KEY  # noqa: PLW0603 — module-injectable, test-only
    key = (LOG_PATH, id(_CLOCK))
    if _LOGGER is None or key != _LOGGER_KEY:
        _LOGGER = ToolCallLogger(LOG_PATH, _CLOCK)
        _LOGGER_KEY = key
    logger = _LOGGER
    t0 = _PERF()
    ok = True
    try:
        return fn()
    except BaseException:
        ok = False
        raise
    finally:
        logger.log(tool, args, int((_PERF() - t0) * 1000), ok)


# a *new* tool (§4.5), registered next to the §4.1 read tools by the S07 hop
# wiring — declared here so registration is explicit, not accidental
SCREENER_TOOL_NAMES: tuple[str, ...] = ("screen_candidates",)


def screen_candidates(
    cfg: WatchlistConfig,
    run: ScreenerRun | None = None,
) -> dict[str, Any]:
    """External-universe screening for SCOUT (§4.5) — propose, never trade.

    Steps: fold ``cfg.sector.universe_seeds`` into deduped constituent
    tickers (live pages first, embedded snapshots as fallback; unknown
    seeds skipped), fetch per-symbol metadata within the caps (≤ 3 pages,
    ≤ 100 symbols, ~1 req/s), filter on the §7.1 keyword list (plus the
    "semiconductor"-industry signal), and return max 100 ``candidates``
    with ``market_cap`` as a decimal-string (never a float) plus run
    ``stats`` and an ISO ``run_ts``.

    Pure function of ``cfg`` + the yfinance seam: no config/watchlist/DB
    writes; every screened symbol is deliberately outside the §11
    allowlist (GUARD EXEMPTION — read-only-context-only, see module
    docstring). Screening context only — **not financial advice**.

    Cap exhaustion is not fatal: the run stops fetching and truncates to
    whatever was collected inside the budget (visible in ``stats``).
    """
    return _timed(
        "screen_candidates",
        {"seeds": list(cfg.sector.universe_seeds)},
        lambda: _screen_impl(cfg, run or ScreenerRun()),
    )


def _screen_impl(cfg: WatchlistConfig, run: ScreenerRun) -> dict[str, Any]:
    # 1 — resolve every seed (live one-page try, then fallback / skip) and
    # fold into a deduped universe; first seed wins on overlaps.
    order: list[str] = []
    seen_symbols: dict[str, str] = {}  # symbol → first source seed
    for seed in cfg.sector.universe_seeds:
        symbols, _how = resolve_universe_seed(seed, run, cfg.sector)
        for symbol in symbols:
            if symbol not in seen_symbols:
                seen_symbols[symbol] = seed
                order.append(symbol)

    # 2 — per-symbol metadata fetches (~1 req/s: a sleep between consecutive
    # fetches), stopping at a cap rather than failing the run.
    candidates: list[dict[str, Any]] = []
    filtered_out = 0
    keywords = list(cfg.sector.keywords)
    slept_between = False
    for symbol in order:
        if len(candidates) >= MAX_SYMBOLS_PER_RUN:
            break
        if run.symbols_fetched >= run.max_symbols:
            break  # symbol budget spent — no further fetch is possible
        if slept_between:
            _SLEEPER(RATE_LIMIT_SECONDS)  # ~1 req/s cadence (§4.5)
        try:
            meta = _fetch_symbol_metadata(symbol, run)
        except (UniversePagesExceeded, UniverseSymbolsExceeded):
            break  # caps are asserted pre-call; stop fetching, keep what we have
        slept_between = True
        if meta is None:
            filtered_out += 1
            continue
        matched = _match_keyword(
            {
                "longName": meta["name"],
                "industry": meta["industry"],
                "sector": meta["sector"],
            },
            keywords,
        )
        if matched is None:
            filtered_out += 1
            continue
        candidates.append(
            {
                "symbol": symbol,
                "name": meta["name"],
                "currency": meta["currency"],
                "market_cap": meta["market_cap"],
                "source_seed": seen_symbols[symbol],
                "matched_keyword": matched,
            }
        )
    return {
        "candidates": candidates[:MAX_SYMBOLS_PER_RUN],
        "stats": {
            "seeds_queried": len(cfg.sector.universe_seeds),
            "pages_used": run.pages_used,
            "symbols_fetched": run.symbols_fetched,
            "filtered_out": filtered_out,
            "skipped_seeds": list(run.skipped_seeds),
        },
        "run_ts": _CLOCK().isoformat(timespec="seconds"),
    }
