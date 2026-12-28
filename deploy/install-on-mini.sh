#!/usr/bin/env bash
# S18: install the semifin systemd USER unit on mini-opeter.
#
# Refuses to run anywhere else (mini-only). Copies the unit into
# ~/.config/systemd/user/ and reloads the user daemon. It deliberately does
# NOT enable or start the service — cutover is a supervised, explicit step
# (see docs/agent-runbook.md §1): stop tmux → enable --now → verify → kill
# test. Running this script is side-effect-free for the running tmux loop.
set -euo pipefail

HOSTNAME_NOW="$(hostname)"
if [[ "$HOSTNAME_NOW" != "mini-opeter" ]]; then
  echo "refusing: install-on-mini.sh runs on mini-opeter only (host is '$HOSTNAME_NOW')" >&2
  exit 1
fi

UNIT_SRC="$HOME/semifin/deploy/semifin.service"
UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"
cp "$UNIT_SRC" "$UNIT_DIR/semifin.service"
systemctl --user daemon-reload
echo "installed $UNIT_DIR/semifin.service (daemon-reload done; NOT enabled/started)"
echo "cutover (supervised, from docs/agent-runbook.md §1):"
echo "  1) tmux kill-session -t semifin         # stop the tmux loop"
echo "  2) systemctl --user enable --now semifin"
echo "  3) systemctl --user is-active semifin   # expect active"
echo "  4) heartbeats advance in scripts/supervisor.py status"
echo "  5) kill -9 the service PID → verify Restart=on-failure brings it back"
