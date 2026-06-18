# VM Operations & Deployment Guide

This guide explains how to manage, deploy, and monitor the Jaga Intelligence Desk application on the production VM.

---

## SSH Tunnel Configuration

To access the web interface running on the VM from your local Mac browser:

1. Run the following command in a local terminal window:
   ```bash
   gcloud compute ssh bartek_lepak1234@n8n-bartek-serwer \
     --project=n8n-projekt-493200 \
     --zone=us-central1-f \
     -- -N -L 8082:127.0.0.1:8080
   ```
2. **Note**: The terminal command will stay open and block interaction. Do not close this terminal or exit the command while accessing the panel.
3. Open your local web browser and navigate to:
   [http://127.0.0.1:8082](http://127.0.0.1:8082)

---

## Service Control Commands

All control operations are performed using project-local utility scripts. Run them from the project root:

### Check Status
Shows state of the NiceGUI panel service, port 8080 listening status, environment variables, YouTube cookies, and log snippets.
```bash
./scripts/status_panel.sh
```

### Start Panel
Starts the NiceGUI panel inside a detached `tmux` session named `jaga-panel` and redirects output to `logs/panel.log`. It verifies if port 8080 binds successfully.
```bash
./scripts/start_panel.sh
```

### Stop Panel
Gracefully terminates the tmux session. If a process is still hanging on port 8080, run with `--force` to forcefully kill it:
```bash
./scripts/stop_panel.sh
# OR
./scripts/stop_panel.sh --force
```

### Restart Panel
Conveniently stops and restarts the service session.
```bash
./scripts/restart_panel.sh
```

---

## Deploying Updates

To deploy new code changes, update requirements, run database migrations, and verify code health:

```bash
./scripts/update_vm.sh
```

### Advanced Flags
- `--dry-run`: Performs a dry-run check of configurations, file status, and prints exact commands that would be executed.
- `--force`: Bypasses dirty git working tree validations.
- `--hard-reset`: Performs `git reset --hard origin/main` to discard any local modifications on the VM.
- `--no-restart`: Prevents restarting the panel at the end of deployment.

---

## Future systemd User Service Integration (Optional)

If you prefer to migrate from `tmux` to a standard systemd service inside the user session in the future:

1. Create a systemd user unit folder:
   ```bash
   mkdir -p ~/.config/systemd/user
   ```
2. Create unit file `~/.config/systemd/user/jaga-panel.service` with this content:
   ```ini
   [Unit]
   Description=Jaga Intelligence Desk NiceGUI Panel
   After=network.target

   [Service]
   WorkingDirectory=/home/bartek_lepak1234/jaga-intelligence-desk
   EnvironmentFile=/home/bartek_lepak1234/jaga-intelligence-desk/.env
   ExecStart=/home/bartek_lepak1234/jaga-intelligence-desk/.venv/bin/python3 apps/jaga_desk.py
   Restart=always
   RestartSec=5
   StandardOutput=append:/home/bartek_lepak1234/jaga-intelligence-desk/logs/panel.log
   StandardError=append:/home/bartek_lepak1234/jaga-intelligence-desk/logs/panel.log

   [Install]
   WantedBy=default.target
   ```
3. Load, enable, and start the service:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable jaga-panel.service
   systemctl --user start jaga-panel.service
   ```
4. Control service using standard subcommands:
   ```bash
   systemctl --user status jaga-panel
   systemctl --user stop jaga-panel
   systemctl --user restart jaga-panel
   ```
5. Ensure user services persist after logout (highly recommended):
   ```bash
   loginctl enable-linger bartek_lepak1234
   ```
