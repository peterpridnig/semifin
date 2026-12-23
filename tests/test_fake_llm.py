"""FakeLLM transport tests (Stage B prep, runtime plan §8)."""

from __future__ import annotations

import pytest

from tests.fakes.fake_llm import FakeLLM, PromptRecorder, scripted_tool_runner


def test_fake_llm_pops_script_in_order() -> None:
    llm = FakeLLM([{"reply": "a"}, {"reply": "b"}])
    assert llm({"q": 1}, model="m", tier="B") == {"reply": "a"}
    assert llm({"q": 2}, model="m", tier="B") == {"reply": "b"}
    assert llm.calls == 2
    assert llm.unused == 0
    assert llm.prompts[1]["prompt"] == {"q": 2}


def test_fake_llm_overcall_failsloud() -> None:
    llm = FakeLLM([{"reply": "only-one"}])
    llm({"q": 1})
    with pytest.raises(AssertionError, match="over-called"):
        llm({"q": 2})


def test_prompt_recorder() -> None:
    rec = PromptRecorder()
    rec("hello world")
    rec("second line")
    assert rec.contains("world")
    assert rec.contains("second")
    assert not rec.contains("absent")


def test_scripted_tool_runner_routes_and_rejects() -> None:
    runner = scripted_tool_runner({"get_quote": lambda args: {"px": 42}})
    assert runner("get_quote", {"symbol": "IFX.DE"}) == {"px": 42}
    with pytest.raises(AssertionError, match="unexpected tool call"):
        runner("place_order", {})
