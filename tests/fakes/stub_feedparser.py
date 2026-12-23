"""Stub feedparser for S06 news-client tests — no live network.

``set_stub`` monkeypatches ``news_client._parse_feed`` (the module's single
network seam) so each feed URL resolves to an already-built parser-like
object with ``.entries`` (the shape ``feedparser.parse`` returns). Shapes:

- ``StubEntry(guid, title, published)`` — a normal RSS entry (guid may be
  ``None`` to exercise the guid→link→title fallback);
- ``ErrEntry()`` — a feed whose fetch raises URLError (network-error path),
  also usable as a malformed entry (``title=None``).

``stub_call_count()`` lets tests assert the stub was actually used.
"""

from __future__ import annotations

import urllib.error
from typing import Any


class StubEntry:
    def __init__(
        self,
        guid: str | None,
        title: str | None = "stub headline",
        published: str | None = None,
        link: str | None = None,
    ) -> None:
        self.id = guid
        self.title = title
        self.published = published
        self.link = link if link is not None else (guid or "")


class ErrEntry(StubEntry):
    """Marker for a feed whose fetch must fail."""

    def __init__(
        self,
        link: str | None = None,
        title: str | None = None,
        published: str | None = None,
    ) -> None:
        super().__init__(guid=None, title=title, published=published, link=link)
        self.error = True


def _build_result(page: Any, url: str) -> Any:
    """Feed-like object: real entries, or raise URLError for an ErrEntry page."""
    for entry in page:
        if getattr(entry, "error", False):
            raise urllib.error.URLError(f"stub: simulated network error for {url!r}")
    return type("FeedParserResult", (), {"entries": page})()


_state: dict[str, Any] = {"pages": {}}
_request_count: dict[str, int] = {"n": 0}


def fake_parse_factory() -> Any:
    """The fake ``parse(url)`` (monkeypatched over ``_parse_feed``)."""

    def _parse(url: str, *args: Any, **kwargs: Any) -> Any:
        _request_count["n"] += 1
        pages: dict = _state["pages"]
        if url not in pages:
            raise urllib.error.URLError(f"stub: unknown feed url {url!r}")
        return _build_result(pages[url], url)

    return _parse


def set_stub(monkeypatch: Any, news_client_module: Any, pages: dict) -> None:
    """Install the fake parser into *news_client_module* for one test."""
    _state["pages"] = dict(pages)
    _request_count["n"] = 0
    monkeypatch.setattr(
        news_client_module, "_parse_feed", fake_parse_factory(), raising=True
    )


def stub_call_count() -> int:
    return _request_count["n"]
