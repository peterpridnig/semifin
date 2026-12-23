"""S06 news-client tests — fully fixture-based, no live network (§12 S06).

feedparser is monkeypatched with a stub (tests/fakes/stub_feedparser.py)
that returns synthetic entries; ``conn`` is an in-memory ``src.db`` handle,
the audit log goes to tmp_path.
"""

from __future__ import annotations

import datetime as dt
import email.utils
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from skills.semifin import news_client as nc
from skills.semifin.config import load_watchlist_config
from src import db
from src.db import kv_all, kv_get_json
from tests.fakes.stub_feedparser import (
    ErrEntry,
    StubEntry,
    set_stub,
    stub_call_count,
)

CONFIG = Path(__file__).resolve().parents[1] / "config" / "watchlist.yaml"


@pytest.fixture()
def conn():
    handle = db.open(":memory:")
    yield handle
    handle.close()


@pytest.fixture()
def shared_conn():
    handle = db.open(":memory:", check_same_thread=False)
    yield handle
    handle.close()


@pytest.fixture()
def cfg():
    return load_watchlist_config(CONFIG)


@pytest.fixture()
def audit_path(tmp_path: Path) -> Path:
    return tmp_path / "logs" / "tool_calls.jsonl"


def _make_stub(monkeypatch, pages: dict):
    set_stub(monkeypatch, nc, pages)
    return pages


GUID_A = "https://example.com/a"
GUID_B = "https://example.com/b"
TITLE_A = "Infineon raises guidance for Q3"
TITLE_B = "Intel cuts capex outlook"


# --- fetch_news: per-symbol feeds + Google News query feed ----------------------


def test_fetch_news_returns_items_and_includes_google_feed(
    monkeypatch, conn, cfg, audit_path
):
    _make_stub(
        monkeypatch,
        {
            "https://www.infineon.com/rss/news": [StubEntry(GUID_A, TITLE_A)],
            nc.google_news_feed("IFX.DE"): [StubEntry(GUID_B, TITLE_B)],
            nc.yahoo_ticker_feed("IFX.DE"): [],
        },
    )
    tools = nc.build_tools(conn, audit_path=audit_path)
    out = tools["fetch_news"]("IFX.DE", max_items=20)
    assert out["symbol"] == "IFX.DE"
    assert out["count"] == 2
    assert out["errors"] == []
    titles = {row["title"] for row in out["items"]}
    assert titles == {TITLE_A, TITLE_B}
    for row in out["items"]:
        assert set(row) >= {"title", "url", "guid", "feed", "published"}
        assert row["feed"] in out["feeds"]


def test_fetch_news_item_fields_carry_raw_text_and_source(
    monkeypatch, conn, cfg, audit_path
):
    _make_stub(
        monkeypatch,
        {
            nc.google_news_feed("INTC"): [
                StubEntry(GUID_A, TITLE_A, "Mon, 30 Nov 2026 09:00:00 +0000")
            ],
            nc.yahoo_ticker_feed("INTC"): [],
        },
    )
    out = nc.fetch_news(cfg, conn, "INTC", parse_feed=nc._parse_feed)
    row = out["items"][0]
    assert row["title"] == TITLE_A  # raw, not stripped (S03 screens later)
    assert row["url"] == GUID_A
    assert row["published"].startswith("Mon, 30 Nov 2026")
    # INTC has no IR feeds: generated google + yahoo feeds only
    assert set(out["feeds"]) == {
        nc.google_news_feed("INTC"),
        nc.yahoo_ticker_feed("INTC"),
    }


def test_fetch_news_max_items_truncates(monkeypatch, conn, cfg):
    entries = [StubEntry(f"https://ex.com/{i}") for i in range(5)]
    _make_stub(monkeypatch, {nc.google_news_feed("INTC"): entries})
    out = nc.fetch_news(cfg, conn, "INTC", max_items=2)
    assert out["count"] == 2
    assert len(out["items"]) == 2


def test_fetch_news_unknown_symbol_rejected(conn, cfg):
    with pytest.raises(ValueError, match="allowlist"):
        nc.fetch_news(cfg, conn, "NOPE.US")


def test_fetch_news_case_insensitive_allowlisted_symbol(monkeypatch, conn, cfg):
    _make_stub(
        monkeypatch, {nc.google_news_feed("IFX.DE"): [StubEntry(GUID_A, TITLE_A)]}
    )
    out = nc.fetch_news(cfg, conn, " ifx.de ")
    assert out["symbol"] == "IFX.DE"
    assert out["count"] == 1


# --- dedupe: kv persistence, second fetch excludes, 200-cap FIFO -----------------


def test_dedupe_persists_second_fetch_returns_zero(monkeypatch, conn, cfg, audit_path):
    _make_stub(
        monkeypatch,
        {
            nc.google_news_feed("MXL"): [StubEntry(GUID_A, TITLE_A)],
            nc.yahoo_ticker_feed("MXL"): [],
        },
    )
    tools = nc.build_tools(conn, audit_path=audit_path)
    first = tools["fetch_news"]("MXL")
    assert first["count"] == 1
    second = tools["fetch_news"]("MXL")
    assert second["count"] == 0
    assert second["errors"] == []


def test_dedupe_state_namespaced_per_feed(monkeypatch, conn, cfg):
    _make_stub(
        monkeypatch,
        {
            "https://www.infineon.com/rss/news": [StubEntry(GUID_A, TITLE_A)],
            nc.google_news_feed("IFX.DE"): [StubEntry(GUID_A, TITLE_A)],
            nc.yahoo_ticker_feed("IFX.DE"): [],
        },
    )
    nc.fetch_news(cfg, conn, "IFX.DE")
    keys = set(kv_all(conn))
    assert nc.seen_key("https://www.infineon.com/rss/news") in keys
    assert nc.seen_key(nc.google_news_feed("IFX.DE")) in keys  # same guid, other feed
    seen = kv_get_json(conn, nc.seen_key(nc.google_news_feed("IFX.DE")))
    assert seen == [GUID_A]


def test_dedupe_200_cap_fifo(monkeypatch, conn, cfg):
    _make_stub(monkeypatch, {nc.google_news_feed("INTC"): []})
    for batch_start in range(0, 230, 10):
        entries = [
            StubEntry(f"https://ex.com/{i}")
            for i in range(batch_start, batch_start + 10)
        ]
        set_stub(monkeypatch, nc, {nc.google_news_feed("INTC"): entries})
        nc.fetch_news(cfg, conn, "INTC")
    seen = kv_get_json(conn, nc.seen_key(nc.google_news_feed("INTC")))
    assert len(seen) == nc.DEDUPE_WINDOW
    assert seen[0] == "https://ex.com/30"  # 0..29 evicted FIFO
    assert seen[-1] == "https://ex.com/229"
    # evicted guid comes back as "new" again — window semantics, not blackhole
    set_stub(
        monkeypatch, nc, {nc.google_news_feed("INTC"): [StubEntry("https://ex.com/5")]}
    )
    out = nc.fetch_news(cfg, conn, "INTC")
    assert out["count"] == 1


def test_dedupe_guid_falls_back_to_link_then_title(monkeypatch, conn, cfg):
    _make_stub(
        monkeypatch,
        {
            nc.google_news_feed("INTC"): [
                StubEntry(
                    None, title=None, published=None, link="https://fallback.link"
                ),
                StubEntry(None, TITLE_B, link="https://title.based.link"),
            ],
            nc.yahoo_ticker_feed("INTC"): [],
        },
    )
    nc.fetch_news(cfg, conn, "INTC")
    # guid → link → title fallback: entry 1 has link but no guid; entry 2 has
    # a link, so guid falls back to link — never to a title that would
    # collide with the deliver-first truncation semantics.
    seen = kv_get_json(conn, nc.seen_key(nc.google_news_feed("INTC")))
    assert seen == ["https://fallback.link", "https://title.based.link"]


def test_seen_and_url_keys_recorded(monkeypatch, conn, cfg):
    _make_stub(monkeypatch, {nc.google_news_feed("INTC"): [StubEntry(GUID_A, TITLE_A)]})
    nc.fetch_news(cfg, conn, "INTC")
    digest_key = nc.url_key(nc.google_news_feed("INTC"))
    assert kv_get_json(conn, digest_key) == nc.google_news_feed("INTC")


# --- fetch_sector_news -------------------------------------------------------------


def test_fetch_sector_news_returns_sector_items(monkeypatch, conn, cfg):
    _make_stub(
        monkeypatch,
        {"https://feeds.a.dj.com/rss/RSSMarketsMain.xml": [StubEntry(GUID_B, TITLE_B)]},
    )
    out = nc.fetch_sector_news(cfg, conn)
    assert out["count"] == 1
    assert out["items"][0]["feed"] == "https://feeds.a.dj.com/rss/RSSMarketsMain.xml"
    assert out["errors"] == []


def test_sector_symbols_not_fetched_by_fetch_news(monkeypatch, conn, cfg):
    # fetch_news must not include the sector feed in a symbol's set.
    stub = _make_stub(
        monkeypatch,
        {
            nc.google_news_feed("INTC"): [StubEntry(GUID_A, TITLE_A)],
            nc.yahoo_ticker_feed("INTC"): [],
        },
    )
    out = nc.fetch_news(cfg, conn, "INTC")
    assert stub.get("https://feeds.a.dj.com/rss/RSSMarketsMain.xml") is None
    assert set(out["feeds"]) == {
        nc.google_news_feed("INTC"),
        nc.yahoo_ticker_feed("INTC"),
    }  # google + yahoo generated; no sector feed


# --- list_feeds ----------------------------------------------------------------


def test_list_feeds_shape(cfg, audit_path, conn):
    tools = nc.build_tools(conn, audit_path=audit_path, config_path=CONFIG)
    out = tools["list_feeds"]()
    assert out["per_symbol"]["IFX.DE"] == ["https://www.infineon.com/rss/news"]
    assert out["per_symbol"]["INTC"] == []
    assert out["sector"] == ["https://feeds.a.dj.com/rss/RSSMarketsMain.xml"]


# --- network errors → structured rows ---------------------------------------------


def test_network_error_becomes_structured_error_row(monkeypatch, conn, cfg):
    _make_stub(
        monkeypatch,
        {
            "https://www.infineon.com/rss/news": [ErrEntry()],
            nc.google_news_feed("IFX.DE"): [StubEntry(GUID_A, TITLE_A)],
            nc.yahoo_ticker_feed("IFX.DE"): [],
        },
    )
    out = nc.fetch_news(cfg, conn, "IFX.DE")
    assert out["count"] == 1
    assert len(out["errors"]) == 1
    assert "URLError" in out["errors"][0]["error"]
    assert out["errors"][0]["feed"] == "https://www.infineon.com/rss/news"
    # and the audit/db state still recorded the good feed's item
    seen = kv_get_json(conn, nc.seen_key(nc.google_news_feed("IFX.DE")))
    assert seen == [GUID_A]


def test_every_feed_erroring_still_returns_structured_result(monkeypatch, conn, cfg):
    _make_stub(
        monkeypatch,
        {
            "https://feeds.a.dj.com/rss/RSSMarketsMain.xml": [ErrEntry()],
        },
    )
    out = nc.fetch_sector_news(cfg, conn)
    assert out["count"] == 0
    assert len(out["errors"]) == 1
    assert out["items"] == []


# --- audit log: one line per tool call -----------------------------------------------


def test_audit_line_per_call(monkeypatch, conn, cfg, audit_path):
    _make_stub(monkeypatch, {nc.google_news_feed("MXL"): [StubEntry(GUID_A, TITLE_A)]})
    tools = nc.build_tools(conn, audit_path=audit_path)
    tools["fetch_news"]("MXL", max_items=5)
    tools["fetch_sector_news"](max_items=5)
    tools["list_feeds"]()
    lines = [json.loads(line) for line in audit_path.read_text().splitlines()]
    assert [row["tool"] for row in lines] == [
        "fetch_news",
        "fetch_sector_news",
        "list_feeds",
    ]
    for row in lines:
        assert "ts" in row and "args" in row and "latency_ms" in row
    assert json.loads(lines[0]["args"]) == {"symbol": "MXL", "max_items": 5}


def test_registry_tools_dict_keys():
    assert set(nc.TOOLS) == {"list_feeds", "fetch_news", "fetch_sector_news"}
    assert all(callable(fn) for fn in nc.TOOLS.values())


def test_stub_was_actually_used(monkeypatch, conn, cfg):
    _make_stub(monkeypatch, {nc.google_news_feed("INTC"): []})
    nc.fetch_news(cfg, conn, "INTC")
    assert stub_call_count() == 2  # google + yahoo generated feeds


# --- FIX-A: deliver-first dedupe (truncate before recording) ----------------------


def test_deliver_first_truncation_does_not_withhold(monkeypatch, conn, cfg):
    """50-entry feed, max_items=5 → next call must deliver the other 45."""
    entries = [StubEntry(f"https://ex.com/{i}", f"Item {i}") for i in range(50)]
    _make_stub(monkeypatch, {nc.google_news_feed("INTC"): entries})
    first = nc.fetch_news(cfg, conn, "INTC", max_items=5)
    assert first["count"] == 5
    second = nc.fetch_news(cfg, conn, "INTC", max_items=50)
    guids_second = {row["guid"] for row in second["items"]}
    guids_first = {row["guid"] for row in first["items"]}
    assert not guids_second & guids_first  # no re-delivery
    assert second["count"] == 45  # exactly the withheld remainder
    assert len(guids_second | guids_first) == 50


def test_max_items_zero_records_nothing(monkeypatch, conn, cfg):
    _make_stub(
        monkeypatch,
        {
            nc.google_news_feed("INTC"): [StubEntry(GUID_A, TITLE_A)],
        },
    )
    out = nc.fetch_news(cfg, conn, "INTC", max_items=0)
    assert out["count"] == 0
    assert out["items"] == []
    assert kv_get_json(conn, nc.seen_key(nc.google_news_feed("INTC"))) == []


# --- FIX-B: locked kv rmw (thread-safe, no nested transaction) --------------------


def test_concurrent_fetches_share_connection_without_lock_error(
    monkeypatch,
    shared_conn,
    cfg,
):
    """Two threads fetching the same feed must not raise OperationalError."""
    entries = [StubEntry(f"https://thr.com/{i}", f"T{i}") for i in range(20)]
    _make_stub(
        monkeypatch,
        {
            nc.google_news_feed("INTC"): entries,
            nc.yahoo_ticker_feed("INTC"): [],
        },
    )
    errors: list[Exception] = []

    def run() -> None:
        try:
            out = nc.fetch_news(cfg, shared_conn, "INTC", max_items=50)
            assert out["errors"] == []
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    # Overlapping fetches may both deliver before either records, so the
    # window can hold duplicates — the FIX-F/B contract is: no foreign
    # guids recorded and neither call escaped with OperationalError.
    seen = kv_get_json(shared_conn, nc.seen_key(nc.google_news_feed("INTC")))
    assert set(seen) == {f"https://thr.com/{i}" for i in range(20)}


# --- FIX-C: real-time sort across mixed formats -------------------------------------


def _dt_entry(guid: str, published: str | None, parsed: Any = None) -> Any:
    entry = StubEntry(guid, f"title {guid}", published=published)
    if parsed is not None:
        entry.published_parsed = parsed
    return entry


def test_mixed_date_formats_sort_by_real_time(monkeypatch, conn, cfg):
    old = email.utils.format_datetime(dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC))
    newer_iso = "2026-06-01T08:00:00Z"
    newest = email.utils.format_datetime(dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC))
    dateless = StubEntry("https://nolink.dateless")  # no published at all
    dateless.published = None
    entries = [
        _dt_entry("https://old.rfc", old),
        _dt_entry("https://new.iso", newer_iso),
        _dt_entry("https://newest.rfc", newest),
        dateless,
    ]
    _make_stub(monkeypatch, {nc.google_news_feed("INTC"): entries})
    out = nc.fetch_news(cfg, conn, "INTC", max_items=10)
    order = [row["guid"] for row in out["items"]]
    # newest first; dateless sorts oldest (last)
    assert order == [
        "https://newest.rfc",
        "https://new.iso",
        "https://old.rfc",
        "https://nolink.dateless",
    ]


def test_published_parsed_preferred_when_present(monkeypatch, conn, cfg):
    newer = time.gmtime(time.time() - 100)
    stale_string = "Mon, 01 Jan 2001 00:00:00 +0000"  # lies vs parsed
    entries = [
        _dt_entry("https://stale.string", stale_string),
        _dt_entry("https://fresh.parsed", None, parsed=newer),
    ]
    _make_stub(monkeypatch, {nc.google_news_feed("INTC"): entries})
    out = nc.fetch_news(cfg, conn, "INTC", max_items=10)
    assert [row["guid"] for row in out["items"]] == [
        "https://fresh.parsed",
        "https://stale.string",
    ]


# --- FIX-E: linkless entries skipped and counted -------------------------------------


def test_linkless_entry_skipped_and_counted(monkeypatch, conn, cfg):
    entry = StubEntry(GUID_A, TITLE_A)
    entry.link = ""  # guid present but no link → not a valid source
    linkless = StubEntry("https://ok.link", "has link")
    _make_stub(
        monkeypatch,
        {nc.google_news_feed("INTC"): [entry, linkless]},
    )
    out = nc.fetch_news(cfg, conn, "INTC", max_items=10)
    assert out["skipped"] == 1
    assert [row["guid"] for row in out["items"]] == ["https://ok.link"]
    assert all(row["url"] for row in out["items"])


# --- FIX-F: Yahoo per-ticker feed in per-symbol set -----------------------------------


def test_fetch_news_intc_has_generated_google_and_yahoo_feeds(monkeypatch, conn, cfg):
    _make_stub(
        monkeypatch,
        {
            nc.google_news_feed("INTC"): [],
            nc.yahoo_ticker_feed("INTC"): [StubEntry(GUID_A, TITLE_A)],
        },
    )
    out = nc.fetch_news(cfg, conn, "INTC")
    assert set(out["feeds"]) >= {
        nc.google_news_feed("INTC"),
        nc.yahoo_ticker_feed("INTC"),
    }
    assert len(out["feeds"]) >= 2
    assert out["items"][0]["url"] == GUID_A


def test_yahoo_ticker_feed_url_shape():
    assert nc.yahoo_ticker_feed("INTC") == (
        "https://finance.yahoo.com/rss/headline?s=INTC"
    )


# --- FIX-D: socket timeout enforcement ------------------------------------------------


def test_socket_default_timeout_is_enforced():
    """FEED_TIMEOUT_S is the effective socket default (module enforces it)."""
    assert nc.FEED_TIMEOUT_S == 10
    assert socket.getdefaulttimeout() == nc.FEED_TIMEOUT_S
