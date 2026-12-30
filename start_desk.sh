#!/usr/bin/env bash
# Start Timeless Desk supervisor detached (24/7). Safe to run twice: won't start a second copy.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
mkdir -p logs
if [ -f supervisor.pid ] && kill -0 "$(cat supervisor.pid)" 2>/dev/null; then
  echo "supervisor already running pid=$(cat supervisor.pid)"; exit 0
fi
setsid nohup venv/bin/python supervisor.py >> logs/supervisor.out 2>&1 < /dev/null &
sleep 2
echo "supervisor pid=$(cat supervisor.pid 2>/dev/null)"
