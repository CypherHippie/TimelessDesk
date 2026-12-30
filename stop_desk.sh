#!/usr/bin/env bash
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
if [ -f supervisor.pid ]; then kill "$(cat supervisor.pid)" 2>/dev/null && echo "stop sent to supervisor $(cat supervisor.pid)"; fi
sleep 3
if [ -f desk.pid ] && kill -0 "$(cat desk.pid)" 2>/dev/null; then kill "$(cat desk.pid)" 2>/dev/null; fi
echo "stopped"
