# SemiFin — Builder-Workforce Agent Definitions

This folder holds the **builder workforce**: the custom agents that implement
`docs/full-proposal.md` (staging §12) according to `docs/agent-workforce-plan.md`
(roles, lanes, step flow) and `docs/agent-runtime-plan.md` (what gets built).

## Layout

```
.github/
├── copilot-instructions.md     # repo instructions every session reads
├── agents/                     # the workforce (one file per agent)
│   ├── integrator.agent.md         # sequencer + sole master committer
│   ├── implementer.agent.md        # lane implementer (worktree, one step)
│   ├── tester.agent.md             # post-merge test pass vs Done criteria
│   ├── reviewer.agent.md           # read-only code review, capital-safety checklist
│   └── security-reviewer.agent.md  # read-only, injection-critical steps only
└── scripts/                    # workforce helpers (none yet)
```

## Dispatching

Interactive: `/agent implementer` → give it one step (e.g. "S02") + its lane
branch. Headless: `copilot --agent implementer -p "S03 on lane/schema"`.
The integrator is the default working agent; worker agents are normally
invoked **by the integrator** as subagent tasks, not run directly.

## Rules of engagement (binds all agents)

- Proposals-only repo: no broker API, no order-like tools, no secrets.
- Single-writer rule: only `integrator` commits to `master`; workers commit
  only to `lane/*` branches in worktrees.
- Gate before review: `pytest` + `ruff check .` green before a step is
  reviewed or marked ☑.
- Money math in `decimal`; rate limits annotated per documented endpoint.

## Lifecycle after the build (M1–M5 complete)

The workforce is build scaffolding; once `docs/full-proposal.md` §12 is fully
☑, it does not stay as-is — roles retire according to their purpose:

| Agent | After the build | Why |
|---|---|---|
| `implementer`, `tester` | **retire** (delete) at M5 | multi-lane parallel build mechanics don't apply to serial maintenance |
| `reviewer`, `security-reviewer` | **kept** (always active) | any future patch touching `src/risk.py`, guards, S15 backtester or §5.2 push needs the capital-safety gate forever |
| `integrator` | **kept**, demoted to maintainer | sequencing small fixes; lanes collapse to 1 per workforce-plan §8 |

This section flips the repo into maintenance mode — delete the two builder
rows in one final commit when M5 lands (or earlier per user decision).
