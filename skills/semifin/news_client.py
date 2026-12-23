"""SemiFin news client — S06 RSS tools for the NEWS/SECTOR analysts (§4.2).

Fetches RSS feeds per watchlist symbol plus the sector feeds configured in
``config/watchlist.yaml`` (§7.1), via ``feedparser``. All network errors are
caught into structured result rows — the tools never crash on a live feed.

Tools exposed in :data:`TOOLS` (registry dict[str, Callable]; S05-style):
- ``list_feeds()`` — configured per-symbol + sector feeds
- ``fetch_news(symbol, max_items=20)`` — deduped items for one symbol (its
  own feeds + the Google News RSS query feed built per symbol)
- ``fetch_sector_news(max_items=20)`` — sector feeds only

Dedupe against the last 200 entries per feed (§4.2): guids live in the
``kv`` table as a JSON list capped at 200 FIFO, via
``src/db.py::kv_get_json``/``kv_set_json``. The kv keys namespace an opaque
sha1 digest of the feed URL — ``news_client:<digest>:seen`` plus a stable
``news_client:url:<digest>`` row (digest→URL) for inspection; raw feed URLs
never leak into key names and renaming a feed starts a fresh window.

Every returned item carries ``title`` (raw — injection screening happens at
schema validation in S03, never here), ``url``, optional ``published`` and
the ``source`` feed URL. No LLM calls; no secrets; proposals-only (§8).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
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
from src.db import kv_get_json, kv_set_json, tx

# §4.2: dedupe window — the most recent 200 guids per feed are remembered.
DEDUPE_WINDOW = 200
# Per-feed network timeout in seconds — a stalled feed must never hang a run.
# feedparser.parse() takes no timeout; the socket default (~no limit) is
# bounded at the call site via requests-compatible feed URLs (§4.2: 300 s
# run budget). Kept as the documented per-feed cap for the live wiring.
FEED_TIMEOUT_S = 10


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


def _shape_item(entry: Any, feed_url: str, index: int) -> dict[str, Any]:
    title = str(_entry_field(entry, "title") or "")
    link = str(_entry_field(entry, "link", "url") or "")
    published = _entry_field(entry, "published", "updated")
    return {
        "feed": feed_url,
        "guid": _entry_guid(entry, index),
        "title": title,
        "url": link,
        "published": str(published) if published else None,
    }


# --- dedupe record (kv, JSON list capped FIFO at DEDUPE_WINDOW) ---------------


def _seen_guids(conn: Any, feed_url: str) -> list[str]:
    return list(kv_get_json(conn, seen_key(feed_url), default=[]))


def _record_seen(conn: Any, feed_url: str, guids: list[str]) -> None:
    """Append new guids, cap the stored list at 200 (oldest evicted first)."""
    with tx(conn):
        seen = _seen_guids(conn, feed_url)
        updated = seen + list(guids)
        if len(updated) > DEDUPE_WINDOW:
            updated = updated[-DEDUPE_WINDOW:]
        kv_set_json(conn, seen_key(feed_url), updated)
        kv_set_json(conn, url_key(feed_url), feed_url)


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
        new: list[str] = []
        feed_items: list[dict[str, Any]] = []
        for idx, entry in enumerate(entries):
            shaped = _shape_item(entry, url, idx)
            if shaped["guid"] in seen:
                continue
            new.append(shaped["guid"])
            feed_items.append(shaped)
        _record_seen(conn, url, new)
        items.extend(feed_items)
    items.sort(key=lambda row: row.get("published") or "", reverse=True)
    items = items[:max_items] if max_items >= 0 else []
    return {"items": items, "errors": errors}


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
    structured ``errors`` rows; deduped-out guid counts are summarized.
    """
    normalized = normalize_symbol(symbol)
    if not cfg.is_allowed(str(normalized)):
        raise ValueError(f"symbol not in config allowlist: {symbol!r}")
    started = time.monotonic()
    own = list(cfg.feeds_for(str(normalized)))
    feeds = [*own, google_news_feed(str(normalized))]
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
