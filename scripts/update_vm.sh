#!/usr/bin/env bash
# Update Jaga Intelligence Desk on VM: backup, git pull, deps, init_db, restart panel.
set -euo pipefail

# Argument parsing
FORCE=false
HARD_RESET=false
DRY_RUN=false
NO_RESTART=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --force)
      FORCE=true
      shift
      ;;
    --hard-reset)
      HARD_RESET=true
      shift
      ;;
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    --no-restart)
      NO_RESTART=true
      shift
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Usage: $0 [--force] [--hard-reset] [--dry-run] [--no-restart]" >&2
      exit 1
      ;;
  esac
done

# Resolve PROJECT_ROOT, PYTHON, PIP
# Default VM path
VM_ROOT="/home/bartek_lepak1234/jaga-intelligence-desk"
# Resolve current script's parent folder as local project root
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCAL_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if [ -d "$VM_ROOT" ] && [ "$LOCAL_ROOT" = "$VM_ROOT" ]; then
  PROJECT_ROOT="$VM_ROOT"
else
  PROJECT_ROOT="$LOCAL_ROOT"
fi

PYTHON="$PROJECT_ROOT/.venv/bin/python3"
PIP="$PROJECT_ROOT/.venv/bin/pip"

echo "=== Jaga Intelligence Desk VM Update Script ==="
echo "Project Root: $PROJECT_ROOT"
echo "Python Executable: $PYTHON"
echo "Pip Executable: $PIP"
echo

# 1. Check if git repository
if ! git -C "$PROJECT_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
  echo "Error: Not a git repository." >&2
  exit 1
fi

# 2. Check git working tree
echo "Checking git working tree..."
DIRTY=false
if ! git -C "$PROJECT_ROOT" diff-index --quiet HEAD -- 2>/dev/null || ! git -C "$PROJECT_ROOT" diff-index --quiet --cached HEAD -- 2>/dev/null; then
  DIRTY=true
fi

if [ "$DIRTY" = true ]; then
  if [ "$FORCE" = true ]; then
    echo "Warning: Working tree is dirty, but --force was passed. Continuing anyway."
  else
    echo "Error: Working tree is not clean. Commit, stash, or discard changes first." >&2
    git -C "$PROJECT_ROOT" status --short >&2
    echo "Use --force to override this check." >&2
    exit 1
  fi
else
  echo "Working tree is clean."
fi
echo

# Dry-run early exit display
if [ "$DRY_RUN" = true ]; then
  echo "--- DRY RUN MODE ---"
  echo "No modifications will be made. The following actions would be executed:"
  echo "1. Create DB backup:"
  echo "   mkdir -p '$PROJECT_ROOT/backups'"
  echo "   cp '$PROJECT_ROOT/data/jaga.sqlite' '$PROJECT_ROOT/backups/jaga-before-update-TIMESTAMP.sqlite'"
  echo "2. Fetch and update git repository:"
  if [ "$HARD_RESET" = true ]; then
    echo "   git fetch origin"
    echo "   git reset --hard origin/main"
  else
    echo "   git fetch origin"
    echo "   git pull --ff-only origin main"
  fi
  echo "3. Update dependencies:"
  echo "   '$PYTHON' -m pip install -r requirements.txt"
  echo "4. Run database migrations:"
  echo "   '$PYTHON' scripts/init_db.py"
  echo "5. Compile Python files:"
  echo "   '$PYTHON' -m py_compile apps/jaga_desk.py apps/video_workflow.py ..."
  if [ "$NO_RESTART" = true ]; then
    echo "6. Panel restart skipped (--no-restart passed)."
  else
    echo "6. Restart panel service:"
    echo "   '$PROJECT_ROOT/scripts/stop_panel.sh'"
    echo "   '$PROJECT_ROOT/scripts/start_panel.sh'"
  fi
  echo
  echo "Current commit: $(git -C "$PROJECT_ROOT" log -1 --oneline 2>/dev/null || echo "unknown")"
  echo "=== Dry run complete ==="
  exit 0
fi

# 3. Create DB backup
echo "Creating database backup..."
mkdir -p "$PROJECT_ROOT/backups"
BACKUP_PATH=""
if [ -f "$PROJECT_ROOT/data/jaga.sqlite" ]; then
  BACKUP_PATH="$PROJECT_ROOT/backups/jaga-before-update-$(date +%Y%m%d-%H%M%S).sqlite"
  cp "$PROJECT_ROOT/data/jaga.sqlite" "$BACKUP_PATH"
  echo "Backup created: $BACKUP_PATH"
else
  echo "No database found at $PROJECT_ROOT/data/jaga.sqlite to backup. Skipping backup."
fi
echo

# 4. Git Pull / hard reset
echo "Updating code from git..."
if [ "$HARD_RESET" = true ]; then
  echo "Performing hard reset to origin/main..."
  git -C "$PROJECT_ROOT" fetch origin
  git -C "$PROJECT_ROOT" reset --hard origin/main
else
  echo "Performing fast-forward pull..."
  git -C "$PROJECT_ROOT" fetch origin
  git -C "$PROJECT_ROOT" pull --ff-only origin main
fi
echo

# 5. Install requirements
echo "Installing/updating pip requirements..."
"$PYTHON" -m pip install -r "$PROJECT_ROOT/requirements.txt"
echo

# 6. Run database migrations
echo "Running database initialization and migrations..."
"$PYTHON" "$PROJECT_ROOT/scripts/init_db.py"
echo

# 7. Compile files
echo "Compiling Python files..."
"$PYTHON" -m py_compile \
  "$PROJECT_ROOT/apps/jaga_desk.py" \
  "$PROJECT_ROOT/apps/video_workflow.py" \
  "$PROJECT_ROOT/scripts/download_subtitles.py" \
  "$PROJECT_ROOT/scripts/extract_claims.py" \
  "$PROJECT_ROOT/scripts/generate_tweet_drafts.py" \
  "$PROJECT_ROOT/scripts/init_db.py"
echo "py_compile: OK"
echo

# 8. Restart panel unless --no-restart is passed
if [ "$NO_RESTART" = true ]; then
  echo "Skipping panel restart (--no-restart passed)."
else
  echo "Restarting panel..."
  "$PROJECT_ROOT/scripts/stop_panel.sh"
  "$PROJECT_ROOT/scripts/start_panel.sh"
fi
echo

# 9. Print final status
echo "=== Update complete ==="
echo "Git commit: $(git -C "$PROJECT_ROOT" log -1 --oneline 2>/dev/null || echo "unknown")"

# TMUX status
TMUX_EXISTS="no"
if command -v tmux >/dev/null 2>&1; then
  if tmux has-session -t "jaga-panel" 2>/dev/null; then
    TMUX_EXISTS="yes"
  fi
fi
echo "tmux session (jaga-panel) exists: $TMUX_EXISTS"

# Port status
PORT_LISTENING="no"
if command -v lsof >/dev/null 2>&1; then
  if lsof -iTCP:8080 -sTCP:LISTEN -t >/dev/null 2>&1; then
    PORT_LISTENING="yes"
  fi
fi
echo "port 8080 listening: $PORT_LISTENING"

# Last 15 lines of panel.log
if [ -f "$PROJECT_ROOT/logs/panel.log" ]; then
  echo "Last 15 lines of logs/panel.log:"
  tail -n 15 "$PROJECT_ROOT/logs/panel.log"
else
  echo "(no logs/panel.log yet)"
fi
