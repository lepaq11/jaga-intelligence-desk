#!/usr/bin/env bash
# Restart Jaga Intelligence Desk NiceGUI panel by stopping and starting it.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

"$SCRIPT_DIR/stop_panel.sh"
"$SCRIPT_DIR/start_panel.sh"
