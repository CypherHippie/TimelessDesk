# Timeless Desk — Linux cloud deployment

Nothing has been migrated. Run only one trading instance against the same wallets.

## Platform details

- Windows launchers: `start_timeless_desk.bat` uses PowerShell, CIM and `venv\Scripts\pythonw.exe`. `stop_timeless_desk.bat` uses PowerShell and CIM. The `gb57_*.ps1` utilities are for PowerShell; some use Microsoft Edge.
- Linux launchers: `start_desk.sh` and `stop_desk.sh` use `venv/bin/python`. `start_desk.sh` also needs `setsid`.
- `supervisor.py` runs `desk.py` and `dashboard.py` with the current Python interpreter. The trading desk also runs Chief and its reports.
- Windows-only operations already have Linux alternatives or are skipped: process checks and hidden-window flags in `supervisor.py`, battery and disk checks in `chief.py`, and file locking in `local_reports.py` (`msvcrt` on Windows, `fcntl` on Linux).
- Core databases, logs and configuration are relative to the application directory. Do not copy the Windows `venv`, PID files, or lock files.

## Steps

1. Prepare an Ubuntu/Debian server whose location permits Polymarket trading. The existing geoblock check must remain enabled. Install Python 3.11 or newer with venv and time zone data:
   `sudo apt-get install -y python3 python3-venv python3-pip tzdata`
2. On the current PC, save a list of installed packages without secrets:
   `venv\Scripts\pip.exe freeze > requirements-cloud.txt`
   Some Windows-only packages may need to be removed from that list on Linux.
3. Before a final cutover, stop the Windows desk and confirm no other instance is trading. Copy the application to `/opt/timeless-desk`, owned by a dedicated user `timeless`. Copy `db.sqlite` using SQLite's online backup or after a clean shutdown, and copy other required local data. Create `.env` separately on the server and run `chmod 600 /opt/timeless-desk/.env`. Never copy secrets into the code repository.
4. On the copied server database, switch both trading modes to PAPER before the first start, and set `PAPER_ONLY = True` and `POLYMARKET_LIVE_ENABLED=0` on the server for initial verification. Keep `risk.py` unchanged and compare its SHA-256 with the original.
5. Install and compile:
   ```bash
   cd /opt/timeless-desk
   python3 -m venv venv
   venv/bin/pip install -r requirements-cloud.txt
   venv/bin/python -m py_compile supervisor.py desk.py dashboard.py
   ```
6. Create `/etc/systemd/system/timeless-desk.service`:
   ```ini
   [Unit]
   Description=Timeless Desk
   Wants=network-online.target
   After=network-online.target

   [Service]
   Type=simple
   User=timeless
   WorkingDirectory=/opt/timeless-desk
   ExecStart=/opt/timeless-desk/venv/bin/python /opt/timeless-desk/supervisor.py
   Restart=on-failure
   RestartSec=5
   KillMode=mixed
   TimeoutStopSec=40
   UMask=0077
   Environment=PYTHONUNBUFFERED=1
   Environment=TZ=America/Mexico_City

   [Install]
   WantedBy=multi-user.target
   ```
7. Start and check:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now timeless-desk
   sudo systemctl status timeless-desk
   journalctl -u timeless-desk -f
   ```
   Also check `/opt/timeless-desk/logs/`. Do not run `start_desk.sh` alongside systemd.
8. The dashboard only listens on `127.0.0.1:8787`. Open it through an SSH tunnel:
   `ssh -L 8787:127.0.0.1:8787 user@server`
   Then visit `http://127.0.0.1:8787`.
9. Compare positions and balances with both exchanges. Re-enable LIVE only through the user's normal explicit approval process. Use `sudo systemctl restart timeless-desk` for later restarts.
