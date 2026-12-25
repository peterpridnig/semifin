"""Base agent for the SemiFin fleet (§4, S07).

One class, configured per agent kind; the MARKET fleet instantiates it once
per symbol. LLM transport is injected (production: cloud client; tests:
FakeLLM from tests/fakes/fake_llm.py). Budget + registry + schema contract
are enforced here so per-kind agents (NEWS/SECTOR/SCOUT, S08/S08b) stay thin.

Safety spine (§11):
- budget: `try_consume` per hop; ladder state gates the hop
- tools: only registered, allowlisted tools; audit to logs/tool_calls.jsonl
- schema: every reply validated against the kind's pydantic contract;
  rejects → `dead_letter` row (never lost)
- heartbeats after every hop (runtime plan §4)
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from src.budget import LlmCallLogger, agent_allowed, try_consume
from src.db import dead_letter_write, heartbeat_write

JsonDict = dict[str, Any]
Clock = Callable[[], datetime]
LLM_TRANSPORT = Callable[[JsonDict], JsonDict]
TOOL_RUNNER = Callable[[str, JsonDict], JsonDict]

_MAX_SCHEMA_REJECTS = 2
"""Runtime-plan §4: two consecutive schema-rejects stop retrying a prompt."""


class BaseAgent:
    """Config-driven agent: kind, symbol pin, tools, schema, model tier."""

    def __init__(
        self,
        *,
        name: str,
        kind: str,
        model: str,
        tier: str,
        schema: type[BaseModel],
        tools: dict[str, Callable[..., JsonDict]] | None = None,
        llm: LLM_TRANSPORT | None = None,
        tool_runner: TOOL_RUNNER | None = None,
        conn: Any | None = None,
        db_path: Path | None = None,
        clock: Clock | None = None,
        max_hops: int = 8,
        hop_timeout_s: float = 300.0,
        tool_timeout_s: float = 30.0,
    ) -> None:
        if conn is None:
            raise ValueError("BaseAgent requires a db connection (single-writer)")
        self.name = name
        self.kind = kind
        self.model = model
        self.tier = tier
        self.schema = schema
        self.tools = tools or {}
        self.llm = llm
        self.tool_runner = tool_runner
        self.conn = conn
        self.db_path = db_path
        self.clock = clock or (lambda: datetime.now(UTC))
        self.max_hops = max_hops
        self.hop_timeout_s = hop_timeout_s
        self.tool_timeout_s = tool_timeout_s
        self.llm_log = LlmCallLogger(Path("logs/llm_calls.jsonl"))

    # --- tool layer ------------------------------------

    def call_tool(self, tool: str, args: JsonDict) -> JsonDict:
        """Registry-routed tool call; audit + allowlist enforced, sync-side."""
        if tool not in self.tools:
            raise PermissionError(f"tool not registered for {self.kind}: {tool}")
        started = self.clock()
        result = self.tools[tool](**args)
        row = {
            "ts": started.isoformat(timespec="seconds"),
            "agent": self.name,
            "tool": tool,
            "args": _safe_args(args),
        }
        _append_jsonl(Path("logs/tool_calls.jsonl"), row)
        return result

    # --- LLM layer --------------------------------------

    def hop(self, prompt: JsonDict) -> BaseModel:
        """One LLM turn: budget-check → call → validate → brief or dead-letter."""
        if not agent_allowed(self.kind, self._ladder()):
            raise BudgetCutError(f"{self.kind} cut by budget ladder")
        if not try_consume(self.conn, self.clock()):
            raise BudgetCutError(f"llm_calls cap reached ({self.kind})")
        if self.llm is None:
            raise ValueError("no LLM transport configured (tests inject FakeLLM)")

        started = self.clock()
        raw = self.llm(prompt)
        latency_ms = int((self.clock() - started).total_seconds() * 1000)
        self.llm_log.log(
            self.kind,
            self.model,
            self.tier,
            in_chars=len(json.dumps(prompt, default=str)),
            out_chars=len(json.dumps(raw, default=str)),
            latency_ms=latency_ms,
        )

        payload = _extract_payload(raw)
        try:
            brief = self.schema.model_validate(payload)
        except ValidationError as exc:
            dead_letter_write(
                self.conn,
                ts=started.isoformat(timespec="seconds"),
                agent=self.name,
                reason=f"schema-reject: {exc.error_count()} error(s)",
                payload=payload,
            )
            raise
        heartbeat_write(
            self.conn,
            agent=self.name,
            ts=self.clock().isoformat(timespec="seconds"),
            status="ok",
        )
        return brief

    def run_brief(self, prompt: JsonDict) -> BaseModel:
        """Full run: ≤ max_hops LLM turns (1 for analysts), event-bounded.

        Runtime-plan §4: two consecutive schema-rejects stop retrying this
        prompt — the rejects are already dead-lettered by hop(); retries
        here would only burn budget on a deterministic reject.
        """
        consecutive_rejects = 0
        for attempt in range(max(1, self.max_hops)):
            brief = self._run_hop_bounded(prompt)
            if brief is not None:
                return brief
            consecutive_rejects = attempt + 1
            if consecutive_rejects >= _MAX_SCHEMA_REJECTS:
                break
        raise RuntimeError(
            f"{self.name}: no validated brief after {self.max_hops} hops"
        )

    def _run_hop_bounded(self, prompt: JsonDict) -> BaseModel | None:
        """One budget-checked hop. Callers bound it with wait_for; this
        method runs on the agent's worker thread without a nested loop."""
        try:
            return self.hop(prompt)
        except BudgetCutError:
            return None
        except ValidationError:
            # schema-reject was dead-lettered inside hop(); bounded retry loop
            return None

    async def _ahop(self, prompt: JsonDict) -> BaseModel:
        return await asyncio.to_thread(self.hop, prompt)

    def _ladder(self) -> str:
        # late import keeps the budget↔llm module edge clean for tests
        from src.budget import ladder_state  # noqa: PLC0415

        return ladder_state(self.conn, self.clock())


class BudgetCutError(RuntimeError):
    """Raised when budget state doesn't allow this hop (§6.3 ladder/cap)."""


def _extract_payload(raw: JsonDict) -> JsonDict:
    """Accept either a bare payload or an LLM wrapper ({"reply": ...}).

    Cloud chat models habitually wrap JSON in ```json fences; parse those
    (and bare JSON strings) into dicts before schema validation, otherwise
    every hop deterministically rejects and the analyst burns its retries
    (observed live 2026-12-25: 'schema-reject: 7 errors' x 8 hops).
    """
    if isinstance(raw, dict) and "reply" in raw:
        reply = raw["reply"]
        if isinstance(reply, dict):
            return reply
        if isinstance(reply, str):
            parsed = _parse_json_text(reply)
            if isinstance(parsed, dict):
                return parsed
        return {"reply": reply}
    if isinstance(raw, str):
        parsed = _parse_json_text(raw)
        if isinstance(parsed, dict):
            return parsed
    return raw


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def _parse_json_text(text: str) -> object | None:
    """Best-effort JSON parse: fenced block first, else the whole string."""
    if "```" in text:
        m = _JSON_FENCE_RE.search(text)
        if m:
            text = m.group(1)
    try:
        return json.loads(text.strip())
    except (json.JSONDecodeError, AttributeError, TypeError):
        return None


def _safe_args(args: JsonDict) -> JsonDict:
    """Audit-log view of args: Decimals as str; no secrets expected anyway."""
    return {
        k: (str(v) if isinstance(v, Decimal) else v) for k, v in args.items()
    }


def _append_jsonl(path: Path, row: JsonDict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
