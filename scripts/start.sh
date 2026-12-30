#!/usr/bin/env bash
# Start Timeless Desk (supervisor -> desk.py + dashboard.py) in the background.
# Safe to run twice: it will not start a second copy. Starts in PAPER mode unless you enabled LIVE.
set -e
cd "$(dirname "${BASH_SOURCE[0]}")/.."
mkdir -p logs
if [ -f supervisor.pid ] && kill -0 "$(cat supervisor.pid)" 2>/dev/null; then
  echo "Timeless Desk is already running (supervisor pid $(cat supervisor.pid))"; exit 0
fi
rm -f supervisor.stop
PY=venv/bin/python; [ -x "$PY" ] || PY=python3
if command -v setsid >/dev/null 2>&1; then
  setsid nohup "$PY" supervisor.py >> logs/supervisor.out 2>&1 < /dev/null &
else
  nohup "$PY" supervisor.py >> logs/supervisor.out 2>&1 < /dev/null &
fi
sleep 2
echo "Timeless Desk started (supervisor pid $(cat supervisor.pid 2>/dev/null)). Dashboard: http://127.0.0.1:${TIMELESS_DASHBOARD_PORT:-8787}"
