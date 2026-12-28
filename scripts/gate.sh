#!/usr/bin/env bash
# SemiFin gate (S19): the ONE entrypoint running ruff + pytest exactly once —
# used by CI (.github/workflows/gate.yml) and locally; a green commit on mini
# then only needs git pull + smoke, not another full suite re-run.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"
command -v ruff >/dev/null 2>&1 || .venv/bin/ruff --version >/dev/null 2>&1 || {
    echo "gate: ruff not found (install ruff or populate .venv)" >&2
    exit 2
}
RUFF="$(command -v ruff || echo .venv/bin/ruff)"
"$RUFF" check .
[ -x .venv/bin/pytest ] && PYTEST=".venv/bin/pytest" || PYTEST="$PY -m pytest"
exec "$PYTEST" -q tests/
