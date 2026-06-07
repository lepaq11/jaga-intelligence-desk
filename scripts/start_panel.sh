#!/usr/bin/env bash
# Start Jaga Intelligence Desk NiceGUI panel in tmux session "jaga-panel".
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

SESSION_NAME="jaga-panel"
TUNNEL_CMD='gcloud compute ssh bartek_lepak1234@n8n-bartek-serwer --zone us-central1-f -- -N -L 8081:127.0.0.1:8080'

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

if tmux has-session -t "$SESSION_NAME" 2>/dev/null; then
  echo "Panel already running in tmux session $SESSION_NAME"
  echo "tmux attach -t $SESSION_NAME"
  exit 0
fi

tmux new-session -d -s "$SESSION_NAME" bash -lc "
  cd '$PROJECT_ROOT' &&
  source .venv/bin/activate &&
  if [ -f .env ]; then set -a && source .env && set +a; fi &&
  export DENO_INSTALL=\"\$HOME/.deno\" &&
  export PATH=\"\$DENO_INSTALL/bin:\$PATH\" &&
  python apps/jaga_desk.py 2>&1 | tee -a logs/panel.log
"

sleep 1

echo "Started panel in tmux session: $SESSION_NAME"
echo
echo "tmux sessions:"
tmux ls 2>/dev/null || echo "(none)"
echo
echo "Panel on VM: http://127.0.0.1:8080"
echo "Logs: $PROJECT_ROOT/logs/panel.log"
echo
echo "SSH tunnel from Mac:"
echo "$TUNNEL_CMD"
echo
echo "Then open in browser: http://127.0.0.1:8081"
echo "Attach to session: tmux attach -t $SESSION_NAME"
