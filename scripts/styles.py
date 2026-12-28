#!/usr/bin/env python3
"""Shared inline-CSS source for SemiFin's standalone HTML report pages (S16/S17).

Stage F (docs/full-proposal.md §12) has two renderers that must present the
same look from one stylesheet source:

- ``scripts/digest_html.py`` (S16, lane/s16-digest) — the §4.4/S12c digest
  7-card page;
- ``scripts/proposal_html.py`` (S17, this lane) — the proposal explainer.

Both scripts are self-contained one-shot tools, so the stylesheet travels as
a plain inline ``<style>`` block — no external asset, no build step, no
network fetch. S17 owns this module (board note: the integrator reconciles
the file when lane/s16-digest lands; S16's generator should import from here
instead of carrying its own copy).

Pure data (one constant + trivial helpers): no I/O, no LLM, no network, no
proposal decisions. The page shell keeps a document-body font stack and a
simple card/content-block look; colors and spacing stay deliberately plain.
"""

from __future__ import annotations

__all__ = ["BASE_CSS", "page_shell"]

#: One shared inline stylesheet (kept in one place — §12 [S17] "shared
#: stylesheet module"). Plain typography, cards, labeled tables, badges,
#: details/summary accordions and a muted footnote block cover both pages
#: without a framework.
BASE_CSS: str = """\
:root {
  --ink: #1c2330;
  --muted: #5c6675;
  --line: #d8dee9;
  --card: #ffffff;
  --bg: #f4f6fa;
  --accent: #0b5cad;
  --soft: #eef4fb;
  --flag: #a93b3b;
  --ok: #1f7a43;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font: 16px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
    "Helvetica Neue", Arial, sans-serif;
}
.back-btn {
  display: inline-flex; align-items: center; gap: 0.4rem;
  margin: 1rem 0 0 1rem; padding: 0.45rem 0.9rem;
  background: var(--card); border: 1px solid var(--line);
  border-radius: 8px; color: var(--accent); text-decoration: none;
  font-size: 0.85rem; font-weight: 600;
}
.back-btn:hover { background: var(--soft); }
main { max-width: 46rem; margin: 0 auto; padding: 1rem 1.25rem 3rem; }
h1 { font-size: 1.5rem; line-height: 1.25; margin: 0.2rem 0 0.4rem; }
h2 { font-size: 1.15rem; margin: 1.4rem 0 0.5rem; }
h3 { font-size: 1rem; margin: 1rem 0 0.4rem; }
p { margin: 0.5rem 0; }
a { color: var(--accent); }
code { font-size: 0.92em; background: var(--soft); border-radius: 4px;
       padding: 0.1em 0.35em; overflow-wrap: anywhere; }
table { border-collapse: collapse; width: 100%; margin: 0.5rem 0; }
th, td { border-bottom: 1px solid var(--line); padding: 0.4rem 0.5rem;
         text-align: left; vertical-align: top; }
th { background: var(--soft); font-weight: 600; white-space: nowrap; }
ul, ol { margin: 0.4rem 0; padding-left: 1.4rem; }
li { margin: 0.25rem 0; }
hr { border: 0; border-top: 1px solid var(--line); margin: 1.2rem 0; }
.card {
  background: var(--card); border: 1px solid var(--line);
  border-radius: 10px; padding: 0.9rem 1.1rem; margin: 0.8rem 0;
}
.kicker {
  color: var(--muted); font-size: 0.8rem; letter-spacing: 0.06em;
  text-transform: uppercase; margin: 1.6rem 0 0;
}
.badge {
  display: inline-block; border-radius: 999px; padding: 0.05rem 0.6rem;
  font-size: 0.78rem; font-weight: 600; background: var(--soft);
  color: var(--accent); border: 1px solid var(--line);
}
.badge.flag { background: #fbeeee; color: var(--flag); border-color: #e5c4c4; }
.badge.ok { color: var(--ok); }
details {
  border: 1px solid var(--line); border-radius: 10px;
  background: var(--card); margin: 0.8rem 0;
}
summary {
  cursor: pointer; padding: 0.7rem 1.1rem; font-weight: 600;
  list-style-position: outside;
}
details[open] > .details-body { padding: 0.4rem 1.1rem 1rem; }
.footnote {
  margin-top: 1.8rem; border-top: 1px solid var(--line);
  padding-top: 0.8rem; color: var(--muted); font-size: 0.88rem;
}
.footnote p { margin: 0.35rem 0; }
.mono { font-variant-numeric: tabular-nums; }
"""


def escape_html(text: str) -> str:
    """HTML-escape ``& < >`` and quotes for safe interpolation (no imports)."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def page_shell(
    title: str,
    body_html: str,
    css: str = BASE_CSS,
    *,
    back_to_hub: bool = True,
) -> str:
    """One full HTML document: doctype, charset, viewport, inline CSS, body.

    Shared shell for every SemiFin standalone page (digest + proposal);
    ``css`` overrides let tests swap the stylesheet source. ``back_to_hub``
    bakes the published-page navigation pill (S17b, user request
    2026-12-28: a proposal page must never miss the back-to-hub button);
    it resolves against the flat pub root.
    """
    nav = (
        '<a class="back-btn" href="index.html">← Back to Hub</a>\n'
        if back_to_hub
        else ""
    )
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{escape_html(title)}</title>\n"
        f"<style>\n{css}</style>\n"
        "</head>\n"
        "<body>\n"
        f"{nav}"
        f"<main>\n{body_html}\n</main>\n"
        "</body>\n"
        "</html>\n"
    )
