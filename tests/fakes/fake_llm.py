"""FakeLLM transport for agent tests (runtime plan §8, Stage B).

Scripted responses + prompt/tool-call recorder. The S07 base agent will
consume this via an injectable transport callable, so production code never
hardcodes an LLM client.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

JsonDict = dict[str, Any]


class FakeLLM:
    """Scripted LLM: pops one reply per call; records prompts + meta.

    `script` entries are dicts shaped like a wire response (or anything the
    agent adapter under test expects — commonly {"reply": str} or a
    {"content": ...} pydantic-dump). Exhausting the script raises
    AssertionError, surfacing over-calls in tests.
    """

    def __init__(self, script: list[JsonDict] | None = None) -> None:
        self.script: list[JsonDict] = list(script or [])
        self.prompts: list[JsonDict] = []
        self.calls: int = 0
        self.sleep_calls: int = 0

    def __call__(self, prompt: JsonDict, *, model: str = "", tier: str = "") -> JsonDict:
        self.calls += 1
        self.prompts.append({"prompt": prompt, "model": model, "tier": tier})
        if not self.script:
            raise AssertionError(f"FakeLLM over-called ({self.calls} calls)")
        return self.script.pop(0)

    @property
    def unused(self) -> int:
        return len(self.script)


class PromptRecorder:
    """Captures what an agent sent at each hop for injection-context tests."""

    def __init__(self) -> None:
        self.seen: list[str]

    def __call__(self, text: str) -> None:
        seen = getattr(self, "seen", None)
        if seen is None:
            seen = self.seen = []
        seen.append(text)

    def contains(self, needle: str) -> bool:
        return any(needle in s for s in (getattr(self, "seen", None) or []))


def scripted_tool_runner(responses: dict[str, Callable[[JsonDict], JsonDict]]) -> Callable[
    [str, JsonDict], JsonDict
]:
    """Fake tool transport: routes (tool, args) → canned handler.

    Unknown tool calls raise AssertionError — agents must only call
    registered tools (S07 budget/registry contract).
    """

    def run(tool: str, args: JsonDict) -> JsonDict:
        if tool not in responses:
            raise AssertionError(f"unexpected tool call: {tool}")
        return responses[tool](args)

    return run
