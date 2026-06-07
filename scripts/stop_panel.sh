#!/usr/bin/env bash
# Stop Jaga Intelligence Desk panel tmux session "jaga-panel".
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

SESSION_NAME="jaga-panel"

if ! command -v tmux >/dev/null 2>&1; then
  echo "Error: tmux is not installed." >&2
  exit 1
fi

if tmux has-session -t "$SESSION_NAME" 2>/dev/null; then
  tmux kill-session -t "$SESSION_NAME"
  echo "Stopped tmux session: $SESSION_NAME"
else
  echo "No $SESSION_NAME tmux session running"
fi

if command -v ss >/dev/null 2>&1; then
  PORT_LISTENING=false
  if ss -ltn 2>/dev/null | grep -qE ':8080(\s|$)'; then
    PORT_LISTENING=true
  fi
elif command -v lsof >/dev/null 2>&1; then
  PORT_LISTENING=false
  if lsof -iTCP:8080 -sTCP:LISTEN -t >/dev/null 2>&1; then
    PORT_LISTENING=true
  fi
else
  PORT_LISTENING=false
fi

if [ "$PORT_LISTENING" = true ]; then
  echo
  echo "Note: port 8080 is still listening."
  if command -v lsof >/dev/null 2>&1; then
    while IFS= read -r pid; do
      [ -n "$pid" ] || continue
      args="$(ps -p "$pid" -o args= 2>/dev/null || true)"
      if echo "$args" | grep -q 'apps/jaga_desk.py'; then
        echo "  PID $pid: $args"
        echo "  To stop manually: kill $pid"
      else
        echo "  PID $pid (other process): $args"
      fi
    done < <(lsof -iTCP:8080 -sTCP:LISTEN -t 2>/dev/null || true)
  else
    echo "  Check with: ss -ltnp | grep 8080"
  fi
  echo "  (stop_panel.sh does not run pkill automatically)"
fi
