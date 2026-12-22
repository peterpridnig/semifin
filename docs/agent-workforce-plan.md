# SemiFin — Multi-Agent Workforce Plan

*2026-12-22 · Companion to `docs/agent-runtime-plan.md` (runtime concurrency)
and `docs/full-proposal.md` §12 (staging). This doc answers: **who builds it** —
a role-separated agent workforce with parallel lanes, gated merges and a single
integrator. Runs on Copilot CLI background agents; no code outside `src/`,
`scripts/`, `skills/`, `tests/`, `config/` is touched by workers.*

---

## 1. Roles

| Role | Agent type | Mode | Scope | Lifetime |
|---|---|---|---|---|
| **Integrator** | main session (me) | — | task board, lane assignment, merges, commits, final gate, `tasks.md` status | whole build |
| **Implementer ×≤3** | `general-purpose` | background, one per lane | only its lane's files; implements the step's *Done* criteria | one step, then next step in same lane |
| **Test agent** | `general-purpose` | background | writes/runs pytest per merged step (Done-criteria coverage + edge cases), maintains `tests/fakes/` | one step, released after gate |
| **Reviewer** | `code-review` | background | per-merged-step diff review: bugs, logic errors, **capital-safety checklist** | one diff, read-only |
| **Security reviewer** | `security-review` | background | only guard/injection-critical steps: S03, S05, S06, S10b, S11 (§5.2 push) | one diff, read-only |
| **Scout researcher** | `explore` | sync, cheap | read-only lookups (yfinance ticker quirks, `AMS.SW` vs `AMS.DE` data quality S01, ollama API protocol details) | minutes |

Roles are codified as repo-defined custom agents under **`.github/agents/`**
(`.github/agents/integrator.agent.md`, `implementer.agent.md`,
`tester.agent.md`, `reviewer.agent.md`, `security-reviewer.agent.md` —
reviewer & security-reviewer are `tools: [read, search]` = read-only by
construction, security-reviewer invoked only on its five steps). §1's table
remains the dispatch map; §5's template bodies match the agent files' briefs.

Hard rule: **only the integrator commits to `master`** (worker lanes commit to
`lane/<name>` branches in git worktrees). Single-committer discipline keeps the
§15 `step-XX:` history clean and merges ordered.

## 2. Concurrency topology

- One **worktree per active implementer lane**: `git worktree add
  .wt/<lane> lane/<lane>`. Lanes touch **disjoint file sets by design** (§4
  table), so merges are near-trivial.
- Test agent + reviewers always run against the **merged master** in the main
  checkout — they gate, they don't branch.
- Max in flight: **3 implementer lanes + 1 test agent + 1 reviewer**. More
  parallelism buys merge conflicts, not speed.

## 3. Step flow (per staging step)

```
integrator: claim step ◐ in tasks.md, open/refresh lane, send implementer brief
   │        (goal = step Done lines, allowed files, lane branch, report format)
implementer: code + self-test locally → commit on lane branch → report
   ▼
integrator: merge lane → master (dependency order), run full gate:
            pytest + ruff check . (must be green BEFORE review)
   ▼ (parallel from here)
test agent:  add/adjust the step's pytest file vs Done criteria → run → report
reviewer:    diff review → findings list (blockers vs nits)
security:    for §-critical steps only
   ▼
integrator: dispatch fixes back to the SAME lane agent (context reuse),
            re-gate, then ☑ the step, commit message `step-XX: <desc>`
```

Fix loop: max 2 dispatches per finding category, then the integrator implements
the fix directly. A step is ☑ only when gate + tests + review are green.

## 4. Stage → lanes → agents map

Disjointness is what makes lanes safe. "→" = in-lane sequence.

| Stage | Lane (files) | Implementer steps | Parallel with | Tests after |
|---|---|---|---|---|
| **A** | `config-config` | S01 (`watchlist.yaml`, loader) | S02, S03 lanes | S01 tests |
| | `core-db` | S02 (`src/db.py`) | S01, S03 | S02 |
| | `core-schema` | S03 (`src/schemas.py`) | S01, S02 | S03 |
| | (serial on master) | S04 candles → **S04b budget/transport** | — | S04, S04b |
| **B** | `tools` | S05 market → S06 news | depot lane, agent lane | S05, S06 |
| | `depot-risk` | S08c (`depot.py`, `risk.py`, configs) | tools lane, agent lane | S08c (+LLM-proofness tests) |
| | `agent-core` | base agent + `llm.py` transport → S07 fleet → S08 news agent → S08b sector → S08d depot_client | tools, depot lanes | S07 (fake-LLM 4-brief wave), S08, S08b, S08d |
| **C** | `builder` | S09 builder+renderer | scout lane, client lane | S09 e2e |
| | `clients` | S10 agent.py → S11 openpaw push | builder, scout | S10, S11 (fake client) |
| | `scout` | S10b screener → S10c scout agent | builder, client | S10b, S10c |
| **D** | `orchestration` | S12 supervisor → S12b hot-reload | tracker lane | S12 (freeze/ladder/pause), S12b integration |
| | `tracker` | S13 propose CLI (needs S09) | supervisor lane | S13 |
| | (docs) | S12c pull HOWTO | — | recipe-vs-fixture-DB walk |
| **E** | (serial) | S15 backtester | — | — |

Critical path: **S04b → agent-core lane → S09 → S12**. Everything else floats
into open slots.

## 5. Prompt templates (concise, per role)

**Implementer brief (per step):** goal = the step's *Done:* lines verbatim;
allowed files = lane file set only; constraints = no new deps without
flagging, money math in `decimal`, every tool rate-limit annotated, commit on
`lane/<lane>` as `step-XX: <desc> (lane: <lane>)`; report = files changed +
test names added + anything left open. No doc edits, no cross-lane fixes.

**Test-agent brief:** read the merged step diff + Done criteria; cover the
behavior this change introduces (would fail without it), especially the
failure paths (schema-rejects, budget-exhausted floors, guard rejections,
stale handling); fakes in `tests/fakes/` (`fake_llm`, `fake_clock`, mock
clients); run `pytest tests/test_<step>.py` then the full suite; report pass/fail + gaps.

**Reviewer brief:** diff of the merged step against capital-safety checklist:
no order-like tool, guard before any request, LLM output only via schema,
no float money, no secrets in logs; report blockers vs nits with file:line.

**Security brief (only S03/S05/S06/S10b/S11):** injection surface (RSS →
briefs → §5.2 hop), guard-exemption isolation (`screen_candidates` cannot be
reached from market/news tools), payload-as-data envelope, secrets hygiene.

## 6. Coordination state

- `tasks.md` (repo root, created at Stage A kickoff by the integrator from
  §12's checklist) = the board: per step ☐/◐/☑ + lane + agent name while ◐.
- Session store (`task` results) is the source of truth for agent output;
  lanes never write shared state files.
- Integrator keeps a queue: `ready → in-flight(lane) → gate → test/review →
  fix → done`; a step enters **in-flight** only if its lane's deps are ☑.

## 7. First actionable wave (Stage A kickoff)

1. Integrator: `git worktree` branches `lane/config`, `lane/db`,
   `lane/schema`; mark S01/S02/S03 ◐.
2. Three background implementers in parallel (map §4 Stage A rows).
3. On each completion: merge → gate → test agent + reviewer (parallel).
4. S04 then S04b on master (serial, integrator may implement directly —
   small steps), M1 ☑.
5. Re-plan Stage B lane assignment from actuals before fanning out.

## 8. Risks

| Risk | Mitigation |
|---|---|
| Divergent helper/fake APIs between lanes | fakes + `schemas.py` land in Stage A wave before any agent-core work |
| Merge conflicts on shared files | disjoint lane file sets; integrator reassigns any file that starts colliding |
| Test agent blocked by lane bug | fix loop (§3) — same agent, max 2 rounds, then integrator |
| Review/security latency | reviewers run in parallel with next lane's implementation (gate already green) |
| Cost creep | each agent is one bounded step, no open-ended loops; ≤3 lanes |

---

*Alternative for a low-parallelism session: drop lanes to 1 — everything runs
as the §3 flow with one implementer, strictly by §12 order. The plan degrades
to the serial path without changes.*
