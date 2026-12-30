#!/usr/bin/env bash
# Stop Timeless Desk gracefully (supervisor stops desk.py and dashboard.py).
cd "$(dirname "${BASH_SOURCE[0]}")/.."
touch supervisor.stop
if [ -f supervisor.pid ]; then kill "$(cat supervisor.pid)" 2>/dev/null || true; fi
for i in $(seq 1 20); do
  if [ -f supervisor.pid ] && kill -0 "$(cat supervisor.pid)" 2>/dev/null; then sleep 1; else break; fi
done
for f in desk.pid dashboard.pid; do
  if [ -f "$f" ] && kill -0 "$(cat "$f")" 2>/dev/null; then kill "$(cat "$f")" 2>/dev/null || true; fi
done
echo "Timeless Desk stopped"
