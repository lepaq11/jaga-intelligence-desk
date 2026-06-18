#!/usr/bin/env bash
# Stop Jaga Intelligence Desk panel tmux session "jaga-panel".
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

SESSION_NAME="jaga-panel"

FORCE=false
if [ "${1:-}" = "--force" ]; then
  FORCE=true
fi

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

# Check if port 8080 is still listening
PORT_LISTENING=false
if command -v lsof >/dev/null 2>&1; then
  if lsof -iTCP:8080 -sTCP:LISTEN -t >/dev/null 2>&1; then
    PORT_LISTENING=true
  fi
elif command -v ss >/dev/null 2>&1; then
  if ss -ltn 2>/dev/null | grep -qE ':8080(\s|$)'; then
    PORT_LISTENING=true
  fi
fi

if [ "$PORT_LISTENING" = true ]; then
  echo
  echo "Port 8080 is still listening."
  
  if [ "$FORCE" = true ]; then
    if command -v lsof >/dev/null 2>&1; then
      PIDS=$(lsof -t -iTCP:8080 -sTCP:LISTEN 2>/dev/null || true)
      if [ -n "$PIDS" ]; then
        echo "Force flag passed. Killing PIDs: $PIDS"
        kill -9 $PIDS 2>/dev/null || true
      fi
    else
      echo "lsof not available, cannot force kill PID automatically."
    fi
  else
    echo "Process information:"
    if command -v lsof >/dev/null 2>&1; then
      lsof -iTCP:8080 -sTCP:LISTEN
      echo
      echo "Use 'scripts/stop_panel.sh --force' to kill these processes automatically."
    else
      echo "lsof not available. Check manually."
    fi
  fi
fi
