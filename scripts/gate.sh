#!/usr/bin/env bash
# SemiFin gate (S19): the ONE entrypoint running ruff + pytest exactly once —
# used by CI (.github/workflows/gate.yml) and locally; a green commit on mini
# then only needs git pull + smoke, not another full suite re-run.
set -euo pipefail
cd "$(dirname "$0")/.."

# interpreter: $PYTHON wins, else the repo venv if present, else PATH python
if [ -n "${PYTHON:-}" ]; then
    PY="$PYTHON"
elif [ -x .venv/bin/python ]; then
    PY=.venv/bin/python
else
    PY=python3
fi

# ruff: same priority — $RUFF / .venv / PATH
if [ -n "${RUFF:-}" ]; then
    RUFF_BIN="$RUFF"
elif [ -x .venv/bin/ruff ]; then
    RUFF_BIN=.venv/bin/ruff
elif command -v ruff >/dev/null 2>&1; then
    RUFF_BIN=ruff
else
    echo "gate: ruff not found (set RUFF= or install ruff)" >&2
    exit 2
fi
"$RUFF_BIN" check .

# pytest through the SAME interpreter (CI installs pytest into it; a repo
# venv already carries it) — never a bare `pytest` from another env
"$PY" -m pytest -q tests/
