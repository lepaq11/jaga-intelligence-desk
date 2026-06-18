#!/usr/bin/env bash
# Start Jaga Intelligence Desk NiceGUI panel in tmux session "jaga-panel".
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

SESSION_NAME="jaga-panel"
TUNNEL_CMD='gcloud compute ssh bartek_lepak1234@n8n-bartek-serwer --zone us-central1-f -- -N -L 8082:127.0.0.1:8080'

if ! command -v tmux >/dev/null 2>&1; then
  echo "Error: tmux is not installed. Install with: sudo apt install tmux" >&2
  exit 1
fi

if [ ! -f ".venv/bin/activate" ]; then
  echo "Error: .venv not found at $PROJECT_ROOT/.venv" >&2
  echo "Create it with: python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt" >&2
  exit 1
fi

mkdir -p logs

SESSION_EXISTS=false
if tmux has-session -t "$SESSION_NAME" 2>/dev/null; then
  SESSION_EXISTS=true
fi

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

if [ "$SESSION_EXISTS" = true ]; then
  if [ "$PORT_LISTENING" = true ]; then
    echo "Panel already running in tmux session $SESSION_NAME and port 8080 is listening."
    if command -v lsof >/dev/null 2>&1; then
      lsof -nP -iTCP:8080 -sTCP:LISTEN
    fi
    echo "Attach to session: tmux attach -t $SESSION_NAME"
    exit 0
  else
    echo "tmux session $SESSION_NAME exists, but port 8080 is not listening. Killing stale session and starting fresh..."
    tmux kill-session -t "$SESSION_NAME" 2>/dev/null || true
  fi
fi

# Sourcing .env when starting session so GEMINI_API_KEY is loaded properly
# We wrap the command in a bash -c subshell
tmux new-session -d -s "$SESSION_NAME" bash -c "
  cd '$PROJECT_ROOT' &&
  source .venv/bin/activate &&
  if [ -f .env ]; then set -a && source .env && set +a; fi &&
  python3 apps/jaga_desk.py >> logs/panel.log 2>&1
"

echo "Waiting for panel to bind to port 8080..."
sleep 2

# Verify port 8080
if command -v lsof >/dev/null 2>&1; then
  if lsof -iTCP:8080 -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "Verification success: port 8080 is listening."
    lsof -nP -iTCP:8080 -sTCP:LISTEN
  else
    echo "Warning: tmux session was started, but port 8080 is not listening yet. Check logs/panel.log"
  fi
else
  echo "Started panel in tmux session: $SESSION_NAME (lsof not available to verify port)"
fi

echo
echo "Attach to session: tmux attach -t $SESSION_NAME"
echo "Logs: $PROJECT_ROOT/logs/panel.log"
echo "SSH tunnel from Mac:"
echo "$TUNNEL_CMD"
