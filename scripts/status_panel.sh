#!/usr/bin/env bash
# Show Jaga Intelligence Desk panel status on VM.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

SESSION_NAME="jaga-panel"

if command -v tmux >/dev/null 2>&1 && tmux has-session -t "$SESSION_NAME" 2>/dev/null; then
  echo "tmux: running"
else
  echo "tmux: not running"
fi

if command -v ss >/dev/null 2>&1; then
  if ss -ltn 2>/dev/null | grep -qE ':8080(\s|$)'; then
    echo "port 8080: listening"
  else
    echo "port 8080: not listening"
  fi
elif command -v lsof >/dev/null 2>&1; then
  if lsof -iTCP:8080 -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "port 8080: listening"
  else
    echo "port 8080: not listening"
  fi
else
  echo "port 8080: unknown (install ss or lsof)"
fi

if [ -f .env ]; then
  echo ".env: present"
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
else
  echo ".env: missing"
fi

if [ -n "${GEMINI_API_KEY:-}" ]; then
  echo "GEMINI_API_KEY: configured"
else
  echo "GEMINI_API_KEY: missing"
fi

if [ -f secrets/youtube-cookies.txt ] && [ -s secrets/youtube-cookies.txt ]; then
  echo "youtube cookies: present"
else
  echo "youtube cookies: missing"
fi

echo
echo "--- last 30 lines of logs/panel.log ---"
if [ -f logs/panel.log ]; then
  tail -n 30 logs/panel.log
else
  echo "(no logs/panel.log yet)"
fi
