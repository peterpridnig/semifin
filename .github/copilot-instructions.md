# SemiFin — Custom Instructions for Copilot

Follow `AGENTS.md` at the repository root — it defines the workspace mandate
(proposals-only, capital safety, sector-generic config) plus conventions
(Python 3, `.venv/`, `black` + `ruff`, amounts in `decimal`, no secrets).

Additionally, for this repository:

- **Builder workforce:** `.github/agents/` defines the workforce
  (integrator, implementer, tester, reviewer, security-reviewer). Dispatch
  rules and step flow: `docs/agent-workforce-plan.md`. Only the integrator
  commits to `master`; workers use `lane/*` branches in worktrees.
- **Source of truth for what is built:** `docs/full-proposal.md` (§12
  staging = the step list, `step-XX:` commit messages, ≤ ½ day per step).
- **Gate:** `pytest` + `ruff check .` green before any step is marked done.
- Never place orders, never add broker credentials, never contact a broker
  API — outputs are proposals; the user trades at his own broker.
- Runtime (trade-assistant) tool layer lives in `skills/semifin/` (§9 of the
  proposal) — do not confuse it with the builder agents under `.github/`.
