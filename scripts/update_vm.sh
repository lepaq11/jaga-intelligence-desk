#!/usr/bin/env bash
# Update Jaga Intelligence Desk on VM: backup, git pull, deps, init_db, restart panel.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

TUNNEL_CMD='gcloud compute ssh bartek_lepak1234@n8n-bartek-serwer --zone us-central1-f -- -N -L 8081:127.0.0.1:8080'

echo "Project root: $PROJECT_ROOT"
echo

if ! git rev-parse --git-dir >/dev/null 2>&1; then
  echo "Error: not a git repository." >&2
  exit 1
fi

echo "Checking git working tree..."
if ! git diff-index --quiet HEAD -- 2>/dev/null || ! git diff-index --quiet --cached HEAD -- 2>/dev/null; then
  echo "Working tree is not clean. Commit/stash changes before update." >&2
  git status --short
  exit 1
fi

echo "Creating database backup..."
BACKUP_PATH="$(python scripts/backup_db.py --keep-last 30)"
echo "Backup: $BACKUP_PATH"
echo

echo "git pull..."
git pull
echo

if [ ! -f ".venv/bin/activate" ]; then
  echo "Error: .venv not found. Create virtualenv before running update_vm.sh" >&2
  exit 1
fi

# shellcheck disable=SC1091
source .venv/bin/activate

echo "pip install -r requirements.txt..."
pip install -r requirements.txt
echo

echo "python scripts/init_db.py..."
python scripts/init_db.py
echo

echo "py_compile check..."
python -m py_compile \
  apps/jaga_desk.py \
  apps/video_workflow.py \
  scripts/download_subtitles.py \
  scripts/discover_youtube.py \
  scripts/init_db.py \
  scripts/segment_transcript.py \
  scripts/extract_claims.py
echo "py_compile: OK"
echo

echo "Restarting panel..."
"$SCRIPT_DIR/stop_panel.sh"
"$SCRIPT_DIR/start_panel.sh"
echo

echo "=== update complete ==="
echo "Latest commit: $(git log -1 --oneline)"
echo "Database backup: $BACKUP_PATH"
echo
echo "SSH tunnel from Mac:"
echo "$TUNNEL_CMD"
echo
echo "Browser: http://127.0.0.1:8081"
echo "Panel status: $SCRIPT_DIR/status_panel.sh"
