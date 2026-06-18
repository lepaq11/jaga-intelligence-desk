#!/usr/bin/env bash
# Show Jaga Intelligence Desk panel status on VM.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

SESSION_NAME="jaga-panel"

# 1. tmux session check
TMUX_EXISTS="no"
if command -v tmux >/dev/null 2>&1; then
  if tmux has-session -t "$SESSION_NAME" 2>/dev/null; then
    TMUX_EXISTS="yes"
  fi
fi
echo "tmux session ($SESSION_NAME) exists: $TMUX_EXISTS"

# 2. Port check
PORT_LISTENING="no"
if command -v lsof >/dev/null 2>&1; then
  if lsof -iTCP:8080 -sTCP:LISTEN -t >/dev/null 2>&1; then
    PORT_LISTENING="yes"
  fi
elif command -v ss >/dev/null 2>&1; then
  if ss -ltn 2>/dev/null | grep -qE ':8080(\s|$)'; then
    PORT_LISTENING="yes"
  fi
fi
echo "port 8080 listening: $PORT_LISTENING"

# 3. Current git hash
GIT_HASH="unknown"
if git rev-parse --git-dir >/dev/null 2>&1; then
  GIT_HASH="$(git rev-parse HEAD 2>/dev/null || echo "unknown")"
fi
echo "git commit hash: $GIT_HASH"

# 4. .env present or missing
ENV_PRESENT="missing"
if [ -f .env ]; then
  ENV_PRESENT="present"
fi
echo ".env: $ENV_PRESENT"

# 5. GEMINI_API_KEY configured or missing
GEMINI_KEY_STATUS="missing"
# Source .env safely without crash on unset variables
if [ -f .env ]; then
  set +u
  # shellcheck disable=SC1091
  source .env 2>/dev/null || true
  set -u
fi

if [ -n "${GEMINI_API_KEY:-}" ]; then
  GEMINI_KEY_STATUS="configured"
fi
echo "GEMINI_API_KEY: $GEMINI_KEY_STATUS"

# 6. YouTube cookies present or missing
COOKIE_STATUS="missing"
if [ -f secrets/youtube-cookies.txt ] && [ -s secrets/youtube-cookies.txt ]; then
  COOKIE_STATUS="present"
fi
echo "youtube cookies: $COOKIE_STATUS"

echo
echo "--- last 30 lines of logs/panel.log ---"
if [ -f logs/panel.log ]; then
  tail -n 30 logs/panel.log
else
  echo "(no logs/panel.log yet)"
fi
