"""SemiFin news client — S06 RSS tools for the NEWS/SECTOR analysts (§4.2).

Fetches RSS feeds per watchlist symbol plus the sector feeds configured in
``config/watchlist.yaml`` (§7.1), via ``feedparser``. All network errors are
caught into structured result rows — the tools never crash on a live feed.

Tools exposed in :data:`TOOLS` (registry dict[str, Callable]; S05-style):
- ``list_feeds()`` — configured per-symbol + sector feeds
- ``fetch_news(symbol, max_items=20)`` — deduped items for one symbol (its
  own feeds + the Google News RSS query feed built per symbol)
- ``fetch_sector_news(max_items=20)`` — sector feeds only

Dedupe against the last 200 entries per feed (§4.2), deliver-first: guids
live in the ``kv`` table as a JSON list capped at 200 FIFO, written by a
locked read-modify-write (``src/db.py::kv_rmw_json``, serialized on db.py's
``_WRITE_LOCK`` — safe from asyncio.to_thread worker threads). The kv keys
namespace an opaque sha1 digest of the feed URL —
``news_client:<digest>:seen`` plus a stable ``news_client:url:<digest>``
row (digest→URL) for inspection; raw feed URLs never leak into key names
and renaming a feed starts a fresh window. Only guids *actually returned*
are recorded — items beyond ``max_items`` stay fresh for the next call, and
``max_items=0`` records nothing and returns nothing.

Stalled feeds are bounded by ``socket.setdefaulttimeout(FEED_TIMEOUT_S)``,
set at import (feedparser accepts no timeout parameter, so the module-wide
socket default is the enforcement point).

Every returned item carries ``title`` (raw — injection screening happens at
schema validation in S03, never here), ``url``, optional ``published`` and
the ``source`` feed URL; entries with no usable link are skipped at shaping
time (a source-less item would fail NewsBrief.sources validation in S03)
and surfaced in the result's ``skipped`` count. No LLM calls; no secrets;
proposals-only (§8).
"""

from __future__ import annotations

import datetime as dt
import email.utils
import hashlib
import json
import socket
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import feedparser

from skills.semifin.config import (
    WatchlistConfig,
    load_watchlist_config,
    normalize_symbol,
)
from src.db import kv_rmw_json

# §4.2: dedupe window — the most recent 200 guids per feed are remembered.
DEDUPE_WINDOW = 200
# Per-feed network timeout in seconds — a stalled feed must never hang a run.
# feedparser.parse() has no timeout parameter, so the module-wide socket
# default is the enforcement point: set once at import, inherited by the
# sockets this module's fetches open.
FEED_TIMEOUT_S = 10
socket.setdefaulttimeout(FEED_TIMEOUT_S)


# --- audit log: logs/tool_calls.jsonl (S05 style, self-contained) -------------


class ToolCallAudit:
    """Append-only JSONL logger: one line per tool call with ts/args/latency.

    Self-contained for S06 — mirror of src/budget.py's LlmCallLogger pattern
    (§6.3); kept here instead of importing src/budget.py so the news client
    depends only on db helpers and config. No secrets are ever logged.
    """

    def __init__(self, path: Path, clock: Callable[[], Any] | None = None) -> None:
        self.path = Path(path)
        self._clock = clock  # injectable for tests; default = datetime.now(UTC)

    def log(self, tool: str, args: dict[str, Any], latency_ms: int) -> None:
        ts = self._clock() if self._clock is not None else dt.datetime.now(dt.UTC)
        row = {
            "ts": ts.isoformat(timespec="seconds"),
            "tool": tool,
            "args": json.dumps(args, default=str, sort_keys=True),
            "latency_ms": int(latency_ms),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


# --- kv key namespacing --------------------------------------------------------


def seen_key(feed_url: str) -> str:
    """kv key holding the seen-guid JSON list for one feed (opaque digest).

    The URL itself is never embedded in the key (length/punctuation); the
    sha1 hex digest is stable per URL, so renaming a feed simply starts a
    fresh 200-item window and old state stays inspectable via
    ``url_key``.
    """
    return f"news_client:{hashlib.sha1(feed_url.encode('utf-8')).hexdigest()}:seen"


def url_key(feed_url: str) -> str:
    """kv key mapping a feed digest back to its URL (inspection only)."""
    return f"news_client:url:{hashlib.sha1(feed_url.encode('utf-8')).hexdigest()}"


# --- feed selection ------------------------------------------------------------


def _sector_feeds(cfg: WatchlistConfig) -> list[str]:
    return list(cfg.sector.feeds)


def google_news_feed(symbol: str) -> str:
    """Per-symbol Google News RSS query feed (§4.2)."""
    company = _company_name(symbol)
    query = urllib.parse.quote_plus(company)
    return f"https://news.google.com/rss/search?q={query}"


def yahoo_ticker_feed(symbol: str) -> str:
    """Generated Yahoo per-ticker news feed (§4.2: Yahoo per-ticker news)."""
    return f"https://finance.yahoo.com/rss/headline?s={urllib.parse.quote(str(normalize_symbol(symbol)))}"


# Company display names for the Google News query; watchlist.yaml is
# user-owned and has no name field, so the table lives in code (S06) keyed
# by normalized symbol — unknown tickers use the plain symbol.
_COMPANY_NAMES: dict[str, str] = {
    "IFX.DE": "Infineon",
    "MXL": "MaxLinear",
    "AMS.SW": "ams-OSRAM",
    "INTC": "Intel",
}


def _company_name(symbol: str) -> str:
    normalized = normalize_symbol(symbol)
    return _COMPANY_NAMES.get(str(normalized), str(normalized))


# --- raw fetch (network seam — the single monkeypatch point for tests) ----------


def _parse_feed(url: str) -> feedparser.FeedParserDict:
    """feedparser pass-through (network call; tests monkeypatch this).

    Bounded by FEED_TIMEOUT_S at the socket level via the global default;
    a stalled host surfaces as an exception caught by the structured-error
    path in ``_fetch_filtered``.
    """
    return feedparser.parse(url, etag=None, modified=None)


# --- time keys: cross-format comparable sort (RFC822 vs ISO vs dateless) --------


def _time_sort_key(entry: Any) -> tuple[float, int]:
    """Comparable epoch key for an entry's timestamp; dateless sorts oldest.

    feedparser exposes ``published_parsed``/``updated_parsed`` as
    ``time.struct_time`` — preferred; otherwise the raw string is parsed
    with ``email.utils.parsedate_to_datetime`` (RFC822) and as ISO-8601.
    Unparseable/dateless items get ``-inf`` so they sort first (oldest).
    (field_order, monotonic) keeps RFC-accuracy (field 0) ahead of the
    same-instant tiebreak (field 1).
    """
    parsed = _entry_field(entry, "published_parsed", "updated_parsed")
    epoch: float | None = None
    field_order = 1
    if parsed is not None:
        try:
            epoch = time.mktime(parsed)
            field_order = 0
        except (TypeError, ValueError, OverflowError, OSError):
            epoch = None
    if epoch is None:
        raw = _entry_field(entry, "published", "updated")
        if raw:
            text = str(raw).strip()
            try:
                parsed_dt = email.utils.parsedate_to_datetime(text)
            except (TypeError, ValueError):
                parsed_dt = None
                if text.endswith("Z"):
                    try:
                        parsed_dt = dt.datetime.fromisoformat(text[:-1] + "+00:00")
                    except ValueError:
                        parsed_dt = None
                else:
                    try:
                        parsed_dt = dt.datetime.fromisoformat(text)
                    except ValueError:
                        parsed_dt = None
            if parsed_dt is not None:
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=dt.UTC)
                epoch = parsed_dt.timestamp()
                field_order = 0
    if epoch is None:
        return (float("-inf"), 1)
    return (epoch, field_order)


# --- item shaping -----------------------------------------------------------------


def _entry_field(entry: Any, *names: str) -> Any:
    for name in names:
        value = getattr(entry, name, None)
        if value:
            return value
    return None


def _entry_guid(entry: Any, index: int) -> str:
    guid = (
        _entry_field(entry, "id", "guid")
        or _entry_field(entry, "link", "url")
        or _entry_field(entry, "title")
        or ""
    )
    if not guid:
        guid = f"index:{index}"
    return str(guid)


def _shape_item(entry: Any, feed_url: str, index: int) -> dict[str, Any] | None:
    """Shaped item, or None for a linkless entry (source-less ⇒ skip).

    A missing link would surface as ``"url": ""`` and fail NewsBrief
    ``sources`` validation downstream (S03), so the entry is dropped here;
    callers count skips.
    """
    link = str(_entry_field(entry, "link", "url") or "")
    if not link:
        return None
    title = str(_entry_field(entry, "title") or "")
    published = _entry_field(entry, "published", "updated")
    return {
        "feed": feed_url,
        "guid": _entry_guid(entry, index),
        "title": title,
        "url": link,
        "published": str(published) if published else None,
        "_time_key": _time_sort_key(entry),
    }


# --- dedupe record (kv, JSON list capped FIFO at DEDUPE_WINDOW) ---------------


def _seen_guids(conn: Any, feed_url: str) -> list[str]:
    raw = kv_rmw_json(conn, seen_key(feed_url), list, default=[])
    return list(raw)


def _append_seen(conn: Any, feed_url: str, guids: list[str]) -> None:
    """Locked rmw: append guids, cap FIFO at DEDUPE_WINDOW, map digest→URL.

    The read-modify-write runs under db.py's ``_WRITE_LOCK``, so concurrent
    asyncio.to_thread workers cannot interleave or open a nested
    transaction — no ``OperationalError`` escapes (FIX-B)."""

    def _update(current: Any) -> list[str]:
        seen = list(current) if isinstance(current, list) else []
        seen.extend(guids)
        if len(seen) > DEDUPE_WINDOW:
            seen = seen[-DEDUPE_WINDOW:]
        return seen

    kv_rmw_json(conn, seen_key(feed_url), _update, default=[])
    kv_rmw_json(conn, url_key(feed_url), lambda _: feed_url, default=feed_url)


# --- filtered fetch (core, testable without network) ----------------------------


def _fetch_filtered(
    conn: Any,
    feed_urls: list[str],
    max_items: int,
    parse_feed: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Fetch feeds, drop guid-dupes from the kv window, record the rest.

    Never raises: each feed with a network/parse problem yields an
    ``{"feed": ..., "error": ..., "items": []}`` row instead (§4.2).
    """
    # resolve at call time — monkeypatching nc._parse_feed must take effect
    parser = _parse_feed if parse_feed is None else parse_feed
    if max_items < 0:
        raise ValueError("max_items must be >= 0")
    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skipped = 0
    for url in feed_urls:
        try:
            parsed = parser(url)
            entries = list(getattr(parsed, "entries", None) or [])
        except Exception as exc:  # network errors are data here, never crashes
            errors.append(
                {"feed": url, "error": f"{type(exc).__name__}: {exc}", "items": []}
            )
            continue
        seen = set(_seen_guids(conn, url))
        feed_items: list[dict[str, Any]] = []
        for idx, entry in enumerate(entries):
            shaped = _shape_item(entry, url, idx)
            if shaped is None:  # linkless — cannot be a valid source
                skipped += 1
                continue
            if shaped["guid"] in seen:
                continue
            feed_items.append(shaped)
        # deliver-first dedupe: truncate before recording, so items beyond
        # max_items stay fresh for the next call; max_items=0 records nothing.
        feed_items.sort(key=lambda row: row["_time_key"], reverse=True)
        returned = feed_items[:max_items] if max_items else []
        _append_seen(conn, url, [row["guid"] for row in returned])
        for row in returned:
            row.pop("_time_key", None)
        items.extend(returned)
    items.sort(key=lambda row: row.pop("_time_key", (float("-inf"), 1)), reverse=True)
    items = items[:max_items] if max_items else []
    return {"items": items, "errors": errors, "skipped": skipped}


# --- public tools ----------------------------------------------------------------


def list_feeds(cfg: WatchlistConfig) -> dict[str, Any]:
    """Configured feeds per symbol plus the sector feed list (§4.2)."""
    per_symbol: dict[str, list[str]] = {}
    for symbol in cfg.symbols:
        per_symbol[str(symbol)] = list(cfg.feeds_for(str(symbol)))
    return {
        "per_symbol": per_symbol,
        "sector": _sector_feeds(cfg),
        "google_news_generated": True,
    }


def fetch_news(
    cfg: WatchlistConfig,
    conn: Any,
    symbol: str,
    max_items: int = 20,
    audit: ToolCallAudit | None = None,
    parse_feed: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Deduped news items for one symbol: its feeds + Google News query feed.

    Unknown/allowlist-out symbol ⇒ ValueError (§11). Network failures become
    structured ``errors`` rows; linkless entries are counted in ``skipped``.
    """
    normalized = normalize_symbol(symbol)
    if not cfg.is_allowed(str(normalized)):
        raise ValueError(f"symbol not in config allowlist: {symbol!r}")
    started = time.monotonic()
    own = list(cfg.feeds_for(str(normalized)))
    feeds = [
        *own,
        google_news_feed(str(normalized)),
        yahoo_ticker_feed(str(normalized)),
    ]
    result = _fetch_filtered(conn, feeds, max_items, parse_feed=parse_feed)
    if audit is not None:
        audit.log(
            "fetch_news",
            {"symbol": str(normalized), "max_items": max_items},
            int((time.monotonic() - started) * 1000),
        )
    return {
        "symbol": str(normalized),
        "feeds": feeds,
        "count": len(result["items"]),
        "errors": result["errors"],
        "items": result["items"],
        "skipped": result["skipped"],
    }


def fetch_sector_news(
    cfg: WatchlistConfig,
    conn: Any,
    max_items: int = 20,
    audit: ToolCallAudit | None = None,
    parse_feed: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Deduped items from the sector feeds only (SECTOR analyst, §4.3)."""
    started = time.monotonic()
    feeds = _sector_feeds(cfg)
    result = _fetch_filtered(conn, feeds, max_items, parse_feed=parse_feed)
    if audit is not None:
        audit.log(
            "fetch_sector_news",
            {"max_items": max_items},
            int((time.monotonic() - started) * 1000),
        )
    return {
        "feeds": feeds,
        "count": len(result["items"]),
        "errors": result["errors"],
        "items": result["items"],
        "skipped": result["skipped"],
    }


# Registry (S05-style dict[str, Callable]) — tools passed to the runtime
# tool layer; the bound-args section wires cfg/conn/audit per process.
TOOLS: dict[str, Callable[..., Any]] = {
    "list_feeds": list_feeds,
    "fetch_news": fetch_news,
    "fetch_sector_news": fetch_sector_news,
}


def build_tools(
    conn: Any,
    audit_path: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Callable[..., Any]]:
    """Wire TOOLS with process state (cfg, kv conn, audit logger)."""
    cfg = load_watchlist_config(config_path)
    audit = ToolCallAudit(Path(audit_path)) if audit_path else None

    def bound_list_feeds() -> dict[str, Any]:
        started = time.monotonic()
        result = list_feeds(cfg)
        if audit is not None:
            audit.log("list_feeds", {}, int((time.monotonic() - started) * 1000))
        return result

    def bound_fetch_news(symbol: str, max_items: int = 20) -> dict[str, Any]:
        return fetch_news(cfg, conn, symbol, max_items=max_items, audit=audit)

    def bound_fetch_sector_news(max_items: int = 20) -> dict[str, Any]:
        return fetch_sector_news(cfg, conn, max_items=max_items, audit=audit)

    return {
        "list_feeds": bound_list_feeds,
        "fetch_news": bound_fetch_news,
        "fetch_sector_news": bound_fetch_sector_news,
    }
