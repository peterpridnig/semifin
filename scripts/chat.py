#!/usr/bin/env python
"""Read-only chat CLI over the registered tools (§4, §11, §12 S10).

The user-facing chat window, named ``chat.py`` to keep it apart from the
*fleet agents* (scheduled NEWS/MARK/SECTOR analysts under src/agents/):
this script is a Q&A console, not an autonomous worker.

Ported from the Kraken sibling ``agent.py`` shape (tool-rounds loop over
explicitly-signed callables), adapted to SemiFin's §11 boundaries:
- :data:`READ_ONLY_TOOLS` is the mandated whitelist; :func:`build_registry`
  asserts every executor into it — no order-like tool exists anywhere in
  this workspace (§11), and the CLI invents none.
- :func:`chat_turn` (used by both one-shot and ``--loop``) runs the §11
  guard FIRST (no model roundtrip for refused turns): order-like user
  text → verbatim :data:`REFUSAL`; watchlist/config-edit requests →
  :data:`CONFIG_REFUSAL` (config files are user-edited, §09 loader rules).
- Tool rounds: up to ``MAX_TOOL_ROUNDS`` bounded executions via the
  registered callables; each result is fed back for a final text hop.
  Unregistered tool names from the model print the refusal and the turn
  continues.
- Money figures from tools cross as exact decimal strings — the CLI never
  rounds (skill layer guarantees the strings; task/mandate §11).
- Single audit layer: the skill functions self-log to
  ``logs/tool_calls.jsonl`` (ToolCallLogger / ToolCallAudit). The CLI adds
  no second audit layer (mirrors the S08 news_tools decision).
- Tests stay hermetic: :func:`set_chat_fn` swaps the chat transport seam
  and the executor dict is a plain parameter — no model call and no real
  tool call runs inside pytest.

Not financial advice is appended to model-visible text; proposals stay
gated by src/risk.py R1-R8 + killswitch (LLM-immune §8.2).
"""

from __future__ import annotations

__version__ = "0.1.0"

import argparse
import json
import os
import re
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skills.semifin import (
    brief_client,
    config,
    depot_client,
    market_client,
    news_client,
    screener,
)
from src.db import open as open_db
from src.display_time import ts_local

__all__ = [
    "CONFIG_REFUSAL",
    "MAX_TOOL_ROUNDS",
    "READ_ONLY_TOOLS",
    "REFUSAL",
    "SYSTEM_PROMPT",
    "build_registry",
    "chat_turn",
    "main",
    "make_ollama_transport",
    "set_chat_fn",
    "set_color",
    "set_log_paths",
]

JsonDict = dict[str, Any]
ToolFn = Callable[..., JsonDict]
ChatFn = Callable[..., Any]
Executor = dict[str, ToolFn]

REFUSAL = (
    "\n\nread-only workspace — proposals only; cannot place/modify/cancel"
    " orders or withdraw. I CAN answer with the registered read-only tools"
    " (market/news/depot/screener) or scripts/propose.py for full"
    " gate-checked proposals. Not financial advice."
)
CONFIG_REFUSAL = (
    "\n\nwatchlist/config writes are user-only — read-only workspace,"
    " proposals only. Not financial advice."
)
ORDER_RE = re.compile(
    r"\b(place|buy|sell|order|orders|book|withdraw|trade|trades|execute|cancel)\w*\b",
    re.IGNORECASE,
)
CONFIG_RE = re.compile(
    r"\b(edit|write|modify|change|update)\b[^\n]*?watchlist|watchlist\.yaml|\bconfig\b",
    re.IGNORECASE,
)
MAX_TOOL_ROUNDS = 8
LLM_MAX_TOOL_ROUNDS = 8
ASSISTANT_PROMPT = """\nAssistant — you are the SemiFin CLI: a read-only AI trading
assistant for the semiconductor watchlist (IFX.DE, MXL, AMS.SW, INTC);
market context includes Infineon and AMS-OSRAM, sector proxies and FX
pairs from config/watchlist.yaml. Amounts from tools are exact decimal
strings (never round). The user may ask for analysis grounded in the
registered read-only tools; news feeds and the depot context are
available too. Output stays research/proposal-grade: never an order,
never a withdrawal; the user's decision gate (src/risk.py R1-R8 +
killswitch) may not be overridden. State assumptions; remind that this
is not financial advice.

When you need data, reply with ONE line of exactly this form and stop:
TOOL_CALL name {"arg": "value"}
Only these tools exist: list_watchlist, get_quote, get_history,
get_fx_rate, get_profile, fetch_news, fetch_sector_news, list_feeds,
depot_context, depot_summary, screen_candidates, read_brief. Never invent tool
results or price/level figures; wait for the returned payload and
answer only from it. get_history returns the 720 most recent bars from
the local store, OLDEST FIRST; the first bar is the oldest date, not the
most recent one — when asked for a range, report the newest bar's ts and
say if it is stale rather than presenting the oldest bar as current.
"""

SYSTEM_PROMPT = ASSISTANT_PROMPT.strip()

_DEFAULT_QUESTION = "current quotes for the watchlist and any relevant sector news"
OLLAMA_HOST = "http://localhost:11434"
OLLAMA_MODEL_DEFAULT = "glm-5.3-flash:cloud"

READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "list_watchlist",
        "get_quote",
        "get_history",
        "get_fx_rate",
        "get_profile",
        "fetch_news",
        "fetch_sector_news",
        "list_feeds",
        "depot_context",
        "depot_summary",
        "screen_candidates",
        "read_brief",
    }
)


# --- ollama transport (the src/llm.py contract, BaseAgent-compatible) ------


# --- transport: BaseAgent LLM contract + chat seam (no net in tests) -------


def make_ollama_transport(
    model: str | None = None,
    *,
    think: bool | None = False,
) -> Callable[[JsonDict], JsonDict]:
    """Thin ``ollama.chat`` callable matching BaseAgent's LLM_TRANSPORT.

    Contract (src/fleet.py::BaseAgent.hop -> _extract_payload): the
    transport takes the prompt dict; its ``{"reply": <str>}`` return
    unwraps to ``{"reply": str}`` under _extract_payload, validating
    against any payload whose ``reply`` field is a string. NO tool-calls
    here: hop is the schema-validating analyst turn and tools ride inside
    the prompt (analyst pattern). The CLI itself uses the tool-round loop
    (chat_turn) instead; this callable keeps an agent path one import
    away for S11+/S12.
    """
    import ollama  # noqa: PLC0415  # optional dep; CLI-only

    model_name = model or os.environ.get("OLLAMA_MODEL", OLLAMA_MODEL_DEFAULT)

    def call(prompt: JsonDict) -> JsonDict:
        response = ollama.chat(
            model=model_name,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ],
            format="json",
            # think=None keeps the model's native routing (cloud glm models
            # return the JSON payload in content and reasoning in thinking —
            # forcing False flips GLM-flash into TOOL_CALL mode instead).
            think=think,
        )
        return {"reply": response["message"]["content"]}

    return call


_chat_fn: ChatFn | None = None


def set_chat_fn(fn: ChatFn | None) -> None:
    """Swap the ollama chat seam (tests inject a fake; None restores)."""
    global _chat_fn  # noqa: PLW0603 — test seam
    _chat_fn = fn


def set_log_paths(tool_calls: Path) -> None:
    """Point every registered skill family's audit log at one place (tests)."""
    market_client.set_log_path(tool_calls)
    depot_client.set_log_path(tool_calls)


def _real_chat(messages: list[JsonDict], model: str, tools: Any = None) -> JsonDict:
    """Local ollama server (http://localhost:11434); needs `ollama` pkg."""
    import ollama  # noqa: PLC0415  # optional dep; CLI-only

    return ollama.chat(model=model, messages=messages, tools=tools)


def chat_turn(
    model: str,
    question: str,
    executor: Executor,
    *,
    max_rounds: int = MAX_TOOL_ROUNDS,
) -> str:
    """§11-guarded, tool-aware chat turn; see the module docstring."""

    if ORDER_RE.search(question):
        return REFUSAL.strip()
    if CONFIG_RE.search(question):
        return CONFIG_REFUSAL

    messages: list[JsonDict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]
    for _round in range(max_rounds):
        text = _llm_text(messages, model)
        calls = _tool_calls(text)
        if not calls:
            return _final_answer(text)
        for name, args in calls:
            if name not in executor:
                # §11: unregistered tool name → refusal; turn ends here.
                return _final_answer(REFUSAL.strip())
            try:
                result = executor[name](**dict(args))
                messages.append(
                    {"role": "user", "content": f"{name} -> {_one_line(result)}"}
                )
            except Exception as exc:
                # Tool failure is data for the next hop, not a crash.
                messages.append(
                    {"role": "user", "content": f"tool error {name}: {exc}"}
                )
    return "[max tool rounds reached]\n\n(not financial advice)"


def _llm_text(messages: list[JsonDict], model: str) -> str:
    """One ollama hop via the chat seam; reply-string contract."""
    chat = _chat_fn or _real_chat
    response = chat(messages=messages, model=model)
    text = _extract_reply(response)
    messages.append({"role": "assistant", "content": text})
    return text


def _extract_reply(raw: Any) -> str:
    """{"reply": ...} wrapper or ollama message dict → plain text."""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        if "reply" in raw:
            inner = raw["reply"]
            return inner if isinstance(inner, str) else json.dumps(inner)
        msg = raw.get("message")
        if isinstance(msg, dict):
            content = msg.get("content", "")
            return content if isinstance(content, str) else json.dumps(content)
    msg = getattr(raw, "message", None)  # ollama Response: Message attr
    if msg is not None and not isinstance(msg, dict):
        content = getattr(msg, "content", "")
        if isinstance(content, str) and content:
            return content
    return str(raw)


def _tool_calls(text: str) -> list[tuple[str, JsonDict]]:
    """Parse TOOL_CALL lines: 'TOOL_CALL name {"k": v}' (JSON or k=v)."""
    out: list[tuple[str, JsonDict]] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("TOOL_CALL"):
            continue
        rest = line[len("TOOL_CALL") :].strip()
        if not rest:
            out.append(("", {}))
            continue
        parts = rest.split(None, 1)
        name = parts[0]
        args: JsonDict = {}
        if len(parts) > 1 and parts[1].strip():
            argtext = parts[1].strip()
            try:
                parsed = json.loads(argtext)
                if isinstance(parsed, dict):
                    args = parsed
            except ValueError:
                for piece in re.findall(r"(\w+)\s*=\s*([^,]+)", argtext):
                    args[piece[0]] = piece[1].strip().strip("'\"")
        out.append((name, args))
    return out


_TOOL_LINE_CAP = 200


def _localize_ts_fields(result: JsonDict) -> JsonDict:
    """S20: convert tz-aware ISO 'ts'/'time' fields in a tool result to the
    Europe/Berlin display clock before they reach the prompt/answer —
    read-only, storage layers untouched."""
    if not isinstance(result, dict):
        return result
    out: dict = {}
    for k, v in result.items():
        if (
            isinstance(v, str)
            and k in ("ts", "time", "as_of")
            and ("+" in v or v.endswith("Z"))
        ):
            conv = ts_local(v)
            out[k] = conv if conv else v
        else:
            out[k] = v
    return out


def _one_line(result: JsonDict) -> str:
    compact = json.dumps(_localize_ts_fields(result), ensure_ascii=False, default=str)
    return compact if len(compact) <= _TOOL_LINE_CAP else compact[:197] + "..."


def _final_answer(text: str) -> str:
    return f"{text}\n\n(not financial advice)"


# --- executor registry ------------------------------------------------------


def build_registry(cfg: Any, conn: Any) -> Executor:
    """Executor dict over the read-only skill layer (§4, §9, §11).

    All market/depot/news/screener skill functions are read-only and
    self-audit (each writes its own one JSONL line per call to
    logs/tool_calls.jsonl). cfg/conn are partial-bound (news_tools
    pattern); market/depot functions self-guard via guard_symbol (§11).
    """
    m = market_client
    registry: dict[str, ToolFn] = {}
    specs: tuple[tuple[str, ToolFn], ...] = (
        ("list_watchlist", m.list_watchlist),
        ("get_quote", m.get_quote),
        ("get_history", m.get_history),
        ("get_fx_rate", m.get_fx_rate),
        ("get_profile", m.get_profile),
        ("fetch_news", partial(news_client.fetch_news, cfg, conn)),
        ("fetch_sector_news", partial(news_client.fetch_sector_news, cfg, conn)),
        ("list_feeds", partial(news_client.list_feeds, cfg)),
        ("depot_context", partial(depot_client.depot_context, conn)),
        ("depot_summary", partial(depot_client.depot_summary, conn)),
        ("screen_candidates", partial(screener.screen_candidates, cfg)),
        ("read_brief", partial(brief_client.read_brief, conn)),
    )
    for name, fn in specs:
        assert name in READ_ONLY_TOOLS, f"{name} missing from whitelist"
        registry[name] = fn
    return registry


# --- color layer (Discord-like; TTY-gated) -----------------------------------

# Discord palette: blurple=input prompt, fuchsia=assistant answer, red=error,
# grey=banners/metadata. ANSI only — no external color dependency.
_GREY = "\033[90m"
_BLUE = "\033[94m"
_MAGENTA = "\033[95m"
_RED = "\033[91m"
_RESET = "\033[0m"
_BOLD = "\033[1m"


def _color_enabled() -> bool:
    """Colors only on a real TTY; --json (json_mode) and pytest stay plain."""
    return sys.stdout.isatty() and not getattr(_parse_namespace, "json_mode", False)


_parse_namespace = argparse.Namespace(json_mode=False)  # default before parse


def _paint(text: str, code: str) -> str:
    """Wrap ``text`` in ANSI ``code`` when colors are on; pass-through else."""
    return f"{code}{text}{_RESET}" if _colors_active() else text


def set_color(enabled: bool) -> None:
    """Force colors on/off (tests and --json path); None restores auto-TTY."""
    global _FORCE_COLOR  # noqa: PLW0603 — module injectable, test-only
    _FORCE_COLOR = enabled


_FORCE_COLOR: bool | None = None


def _colors_active() -> bool:
    if _FORCE_COLOR is not None:
        return _FORCE_COLOR
    return _color_enabled()


def _you(text: str) -> str:
    return _paint(text, _BLUE)


def _agent(text: str) -> str:
    return _paint(text, _MAGENTA)


def _err(text: str) -> str:
    return _paint(text, _RED)


def _meta(text: str) -> str:
    return _paint(text, _GREY)


# --- CLI --------------------------------------------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SemiFin read-only Ollama agent")
    parser.add_argument(
        "question", nargs="*", help="one-shot question (default when omitted)"
    )
    parser.add_argument("--loop", action="store_true", help="interactive chat session")
    parser.add_argument(
        "--model",
        default=None,
        help="override OLLAMA_MODEL (default glm-5.3-flash:cloud)",
    )
    parser.add_argument(
        "--db", default=None, help="state DB path (default data/state.db)"
    )
    parser.add_argument("--cfg", default=None, help="watchlist.yaml path override")
    parser.add_argument(
        "--json", dest="json_mode", action="store_true", help="print replies as lines"
    )
    args = parser.parse_args(argv)
    args.model = args.model or os.environ.get("OLLAMA_MODEL", OLLAMA_MODEL_DEFAULT)
    args.db_path = Path(args.db) if args.db else None
    return args


def run_one(
    model: str,
    question: str,
    executor: Executor,
    *,
    json_mode: bool = False,
) -> None:
    """One-shot turn, printed (kraken shape)."""
    global _parse_namespace  # noqa: PLW0603 — color gate reads the flag
    _parse_namespace = argparse.Namespace(json_mode=json_mode)
    out = chat_turn(model, question, executor)
    if json_mode:
        print(json.dumps({"reply": out}, ensure_ascii=False))
    else:
        print(_meta("─" * 60))
        print(_agent(f"SemiFin ▸ {out}"))
        print(_meta("─" * 60))


def run_loop(
    model: str,
    executor: Executor,
    *,
    json_mode: bool = False,
) -> None:
    """Interactive loop: blurple `you>` prompt, fuchsia replies (Discord-like)."""
    global _parse_namespace  # noqa: PLW0603 — color gate reads the flag
    _parse_namespace = argparse.Namespace(json_mode=json_mode)
    print(
        _meta("Interactive mode — type 'quit' to exit.")
        if not json_mode
        else "Interactive mode — type 'quit' to exit."
    )
    while True:
        try:
            turn = input(_you("you> ") if not json_mode else "you> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not turn or turn.lower() in ("quit", "exit"):
            break
        try:
            text = chat_turn(model, turn, executor)
        except Exception as exc:
            print(_err(f"[error] {exc}"))
            continue
        if json_mode:
            print(json.dumps({"reply": text}, ensure_ascii=False))
        else:
            refusal = text.lstrip().startswith("read-only workspace")
            body = _err(text) if refusal else _agent(text)
            print(_meta("─" * 60))
            print(f"{_paint('SemiFin', _GREY)} {body}")
            print(_meta("─" * 60))


def main(argv: list[str] | None = None) -> int:
    """CLI entry: one-shot or --loop over the read-only executor."""
    args = _parse_args(argv)
    conn = open_db(args.db_path) if args.db_path else open_db()
    try:
        if args.cfg:
            cfg = config.load_watchlist_config(args.cfg)
        else:
            cfg = config.load_watchlist_config()
        executor = build_registry(cfg, conn)
        if args.loop:
            run_loop(args.model, executor, json_mode=args.json_mode)
        else:
            question = " ".join(args.question) or _DEFAULT_QUESTION
            run_one(args.model, question, executor, json_mode=args.json_mode)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
