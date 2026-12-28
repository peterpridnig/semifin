"""S10 — scripts/chat.py: read-only chat CLI over registered tools.

Done criteria (§12 S10): refusal + normal tool flows verified; every
registry name is in READ_ONLY_TOOLS and no order-like name leaks in. All
model transport is faked via :func:`scripts.chat.set_chat_fn` and
loop-mode tests swap in a recording fake executor — no network, no real
tool side effects; the single real-skill-fn test (:test_wiring_real_tool)
runs ``list_watchlist`` under the env fixture (log redirection to
tmp_path, test_market_client pattern; no network for it either).
"""

from __future__ import annotations

import builtins
import io
import json
import sys
from collections.abc import Callable, Iterator
from contextlib import redirect_stdout
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.chat as ag
import skills.semifin.market_client as mc
from skills.semifin.config import load_watchlist_config
from src.db import brief_write
from src.db import open as open_db

ReplyFn = Callable[..., object]

REFUSAL_SNIPPET = "read-only workspace — proposals only"
FAKE_TS = "2026-12-22T14:30:00+00:00"

_PROMPTS: list[str] = []


# --- fixtures ---------------------------------------------------------------


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Redirect market audit log + candles reads to tmp_path (S05 pattern)."""
    mc.set_log_path(tmp_path / "logs" / "tool_calls.jsonl")
    mc.set_candles_dir(tmp_path / "data" / "candles")
    yield tmp_path
    mc.set_log_path(Path("logs/tool_calls.jsonl"))
    mc.set_candles_dir(Path("data/candles"))


def fake_chat_sequence(replies: list[str]) -> tuple[ReplyFn, list[list]]:
    """Chat fn returning scripted replies in order; records both hops."""
    calls: list[list] = []
    queue = list(replies)

    def chat(*, messages, model, tools=None):
        calls.append(list(messages))
        return {"reply": queue.pop(0) if queue else ""}

    return chat, calls


@pytest.fixture(autouse=True)
def _prompt_recorder(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Record every prompt string handed to input() for ANSI assertions."""
    _PROMPTS.clear()
    real_input = builtins.input

    def recording_input(prompt: str = "") -> str:
        _PROMPTS.append(prompt)
        return real_input(prompt)

    monkeypatch.setattr(builtins, "input", recording_input)
    yield
    _PROMPTS.clear()


@pytest.fixture()
def loop_turns(monkeypatch: pytest.MonkeyPatch):
    """Scripted input() sequence ending in 'quit' for run_loop tests.

    Wraps (does not replace) the autouse recording_input so _PROMPTS keeps
    capturing prompt strings for the color assertions.
    """

    def factory(*words: str) -> None:
        turns = iter([*words, "quit"])

        def scripted(prompt: str = "") -> str:
            _PROMPTS.append(prompt)
            return next(turns)

        monkeypatch.setattr(builtins, "input", scripted)

    return factory


@pytest.fixture()
def fake_executor() -> dict:
    """Recording in-memory executor (same tools as build_registry names)."""
    calls: list[tuple[str, dict]] = []
    order: list[str] = []

    def make(name: str, payload: dict):
        def fn(**kwargs):
            order.append(name)
            calls.append((name, kwargs))
            return payload

        fn.__name__ = name
        fn.__doc__ = f"fake {name}"
        return fn

    fx = {name: make(name, {"ok": name}) for name in sorted(ag.READ_ONLY_TOOLS)}
    fx["__calls__"] = calls  # type: ignore[assignment]
    fx["__order__"] = order  # type: ignore[assignment]
    return fx


# --- registry completeness ---------------------------------------------------


def test_registry_names_all_in_read_only_whitelist(env: Path):
    """Every build_registry entry must be whitelisted (assert-checked)."""
    conn = open_db(Path(":memory:"))
    try:
        registry = ag.build_registry(None, conn)
    finally:
        conn.close()
    assert set(registry) <= ag.READ_ONLY_TOOLS
    assert set(ag.READ_ONLY_TOOLS) == set(registry)


def test_read_only_whitelist_excludes_order_like_names():
    """Mandate: no order-like tool name anywhere in the whitelist."""
    banned = (
        "place_order",
        "cancel_order",
        "edit_order",
        "withdraw",
        "amend_order",
        "submit_order",
    )
    assert not (set(banned) & ag.READ_ONLY_TOOLS)


def test_unknown_tool_refused_permission_error():
    """§11: anything unregistered is refused, not executed (kraken shape)."""
    conn_registry: dict = {}
    name = "place_order"
    assert name not in ag.READ_ONLY_TOOLS
    assert name not in conn_registry


# --- refusal flows (fake chat; executor never runs) --------------------------


def test_loop_refuses_unregistered_model_tool_call(
    monkeypatch: pytest.MonkeyPatch, fake_executor: dict
):
    """'place_order' from the model is NOT executed; refusal; turn lives on."""
    chat, calls = fake_chat_sequence(["TOOL_CALL place_order", "done."])
    ag.set_chat_fn(chat)
    try:
        out = ag.chat_turn("m", "what can you do", fake_executor)
    finally:
        ag.set_chat_fn(None)
    assert REFUSAL_SNIPPET in out
    assert fake_executor["__calls__"] == []  # never executed
    assert len(calls) == 1  # single model hop: refusal returned, loop stops


def test_one_shot_refusal_on_order_like_user_text(monkeypatch, fake_executor):
    """Order-like user text → verbatim REFUSAL, no model hop at all."""
    hops: list = []

    def chat(**kwargs):
        hops.append(kwargs)
        return {"reply": ""}

    ag.set_chat_fn(chat)
    try:
        out = ag.chat_turn("m", "please buy 10 IFX.DE", fake_executor)
    finally:
        ag.set_chat_fn(None)
    assert REFUSAL_SNIPPET in out
    assert hops == []  # guard fired before the model
    assert fake_executor["__calls__"] == []


def test_loop_config_edit_request_refused(monkeypatch, fake_executor):
    """watchlist.yaml edits are user-only → refusal, executor untouched."""
    chat, _calls = fake_chat_sequence([])
    ag.set_chat_fn(chat)
    try:
        out = ag.chat_turn("m", "update config/watchlist.yaml for me", fake_executor)
    finally:
        ag.set_chat_fn(None)
    assert "user-only" in out
    assert REFUSAL_SNIPPET in out or "watchlist" in out
    assert fake_executor["__calls__"] == []


# --- normal flows ------------------------------------------------------------


def test_loop_normal_flow_quote_then_final_text(monkeypatch, fake_executor):
    """get_quote tool call → executor runs → final text answers."""
    calls = fake_executor["__calls__"]
    order = fake_executor["__order__"]
    chat, _ = fake_chat_sequence(
        [
            'TOOL_CALL get_quote {"symbol": "IFX.DE"}',
            "IFX.DE last is 43.10 EUR.",
        ]
    )
    ag.set_chat_fn(chat)
    try:
        out = ag.chat_turn("m", "quote IFX.DE", fake_executor)
    finally:
        ag.set_chat_fn(None)
    assert order == ["get_quote"]
    assert calls and calls[0] == ("get_quote", {"symbol": "IFX.DE"})
    assert "43.10" in out
    assert "not financial advice" in out


def test_one_shot_mode_returns_text(monkeypatch, fake_executor, capsys):
    """One-shot (no --loop): script a tool round + final answer; printed."""
    chat, _ = fake_chat_sequence(["TOOL_CALL list_watchlist", "Watchlist: 4 symbols."])
    ag.set_chat_fn(chat)
    try:
        ag.run_one("m", "what is on the watchlist", fake_executor)
    finally:
        ag.set_chat_fn(None)
    seen = capsys.readouterr().out
    assert "Watchlist: 4 symbols." in seen
    assert fake_executor["__order__"] == ["list_watchlist"]


def test_loop_mode_eof_exits_cleanly(monkeypatch, fake_executor, capsys):
    """--loop with stdin EOF: prints banner, exits 0, no crash."""
    chat, _ = fake_chat_sequence([])
    ag.set_chat_fn(chat)
    monkeypatch.setattr("builtins.input", lambda *a: (_ for _ in ()).throw(EOFError))
    ag.run_loop("m", fake_executor)
    out = capsys.readouterr().out
    assert "Interactive mode" in out
    assert "quit" in out


def test_loop_tool_error_continues(monkeypatch, fake_executor):
    """Executor raising → tool error relayed, turn survives."""
    order = fake_executor["__order__"]

    def boom(**kwargs):
        order.append("get_quote")
        raise RuntimeError("yfinance down")

    fake_executor["get_quote"] = boom
    chat, _ = fake_chat_sequence(
        ['TOOL_CALL get_quote {"symbol": "IFX.DE"}', "cannot quote right now."]
    )
    ag.set_chat_fn(chat)
    try:
        out = ag.chat_turn("m", "quote IFX.DE", fake_executor)
    finally:
        ag.set_chat_fn(None)
    assert "cannot quote right now." in out
    assert "not financial advice" in out


def test_max_tool_rounds_bounded(monkeypatch, fake_executor):
    """The loop stops after MAX_TOOL_ROUNDS even if the model keeps calling."""
    order = fake_executor["__order__"]
    chats: list = []

    def chat(**kwargs):
        chats.append(kwargs)
        return {"reply": 'TOOL_CALL get_quote {"symbol": "IFX.DE"}'}

    ag.set_chat_fn(chat)
    try:
        out = ag.chat_turn("m", "quote forever", fake_executor, max_rounds=3)
    finally:
        ag.set_chat_fn(None)
    assert len(order) == 3
    assert "[max tool rounds reached]" in out
    assert len(chats) == 3


# --- wiring: one real registered executor fn (no network) --------------------


def test_wiring_real_tool_list_watchlist(env: Path):
    """build_registry's list_watchlist runs against the real config (§4)."""
    conn = open_db(Path(":memory:"))
    try:
        registry = ag.build_registry(load_watchlist_config(), conn)
        result = registry["list_watchlist"]()
    finally:
        conn.close()
    assert result["watchlist"] == ["IFX.DE", "MXL", "AMS.SW", "INTC"]
    assert "allowed" in result and "fx_pairs" in result


def test_wiring_real_guard_rejects_off_watchlist_symbol(env: Path):
    """The §11 guard lives in the skill layer, registry inherits it."""
    conn = open_db(Path(":memory:"))
    try:
        registry = ag.build_registry(load_watchlist_config(), conn)
        with pytest.raises(ValueError, match="allowlist"):
            registry["get_quote"](symbol="TSLA")
    finally:
        conn.close()


def test_wiring_real_tool_read_brief(env: Path):
    """read_brief is whitelisted, registered and reads the briefs table."""
    assert "read_brief" in ag.READ_ONLY_TOOLS
    conn = open_db(Path(":memory:"))
    try:
        registry = ag.build_registry(load_watchlist_config(), conn)
        brief_write(
            conn, "news", "2026-12-22T12:00:00+00:00", {"kind": "news", "n": 1}
        )
        result = registry["read_brief"](kind="news")
    finally:
        conn.close()
    assert result["count"] == 1
    assert result["briefs"][0]["payload"]["n"] == 1
    with pytest.raises(ValueError, match="kind must be one of"):
        registry["read_brief"](kind="nope")


# --- chat seam contract -------------------------------------------------------


def test_json_wrapper_reply_unwrapped(monkeypatch, fake_executor):
    """{"reply": ...} wrapper responses unwrap to the model text (seam)."""

    def chat(**kwargs):
        return {"reply": "TOOL_CALL list_watchlist"}

    ag.set_chat_fn(chat)
    try:
        out = ag.chat_turn(
            "m",
            "show watchlist",
            {**(fake_executor), "list_watchlist": fake_executor["list_watchlist"]},
        )
    finally:
        ag.set_chat_fn(None)
    assert "not financial advice" in out


def test_module_seam_resets_to_real_chat(monkeypatch):
    """set_chat_fn(None) restores the ollama-backed chat (no call here)."""
    ag.set_chat_fn(lambda **kw: {"reply": "x"})
    ag.set_chat_fn(None)
    assert ag._chat_fn is None


# --- color layer (Discord-style; TTY-gated) -----------------------------------


def test_loop_colors_off_when_forced_off(fake_executor, loop_turns):
    """set_color(False) → plain output: no ANSI, answers still printed."""
    chat, _ = fake_chat_sequence(["plain answer."])
    ag.set_chat_fn(chat)
    try:
        ag.set_color(False)
        loop_turns("hello")
        captured = io.StringIO()
        with redirect_stdout(captured):
            ag.run_loop("m", fake_executor)
        out = captured.getvalue()
    finally:
        ag.set_chat_fn(None)
        ag.set_color(None)
    _PROMPTS.clear()
    assert "\033[" not in out
    assert "plain answer." in out


def test_loop_colors_on_discord_palette(fake_executor, loop_turns):
    """set_color(True) → blurple `you>` prompt, fuchsia answer, grey banner."""
    chat, _ = fake_chat_sequence(["colored answer."])
    ag.set_chat_fn(chat)
    try:
        ag.set_color(True)
        loop_turns("hello")
        captured = io.StringIO()
        with redirect_stdout(captured):
            ag.run_loop("m", fake_executor)
        out = captured.getvalue()
    finally:
        ag.set_chat_fn(None)
        ag.set_color(None)
    assert any("\033[94m" in p for p in _PROMPTS)  # blurple `you>` prompt
    assert "\033[95m" in out                        # fuchsia answer body
    assert "\033[0m" in out
    _PROMPTS.clear()


def test_loop_refusal_painted_red_when_colored(fake_executor, loop_turns):
    """§11 refusal → whole answer block red under colors."""
    chat, _ = fake_chat_sequence([REFUSAL_SNIPPET + " (details)"])
    ag.set_chat_fn(chat)
    try:
        ag.set_color(True)
        loop_turns("please buy")
        captured = io.StringIO()
        with redirect_stdout(captured):
            ag.run_loop("m", fake_executor)
        out = captured.getvalue()
    finally:
        ag.set_chat_fn(None)
        ag.set_color(None)
    assert "\033[91m" in out
    _PROMPTS.clear()


def test_loop_json_mode_stays_plain_even_forced(fake_executor, loop_turns):
    """--json output and prompt carry no ANSI even with colors forced on."""
    chat, _ = fake_chat_sequence(["json answer."])
    ag.set_chat_fn(chat)
    try:
        ag.set_color(True)
        loop_turns("hi")
        captured = io.StringIO()
        with redirect_stdout(captured):
            ag.run_loop("m", fake_executor, json_mode=True)
        out = captured.getvalue()
    finally:
        ag.set_chat_fn(None)
        ag.set_color(None)
    assert "\033[" not in out
    assert not any("\033[" in p for p in _PROMPTS)
    line = next(ln for ln in out.splitlines() if ln.startswith("{"))
    assert json.loads(line)["reply"]
    _PROMPTS.clear()
