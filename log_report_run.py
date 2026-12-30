"""GB-73: log one report run into db.sqlite report_runs (for the dashboard [5] REPORTS tab).

Usage:
  python log_report_run.py --key daily_post_mortem --name "Daily Operative & Loss Post-Mortem" \
      --window "Dec 25 9 PM -> Dec 26 9 PM CST" --channels "assistant chat + Chief Telegram" \
      --status OK --text "report text..."
  ... | python log_report_run.py --key pulse_4h --name "4-Hour Operative & Loss Pulse"     (text from stdin)

Keys used by the roster: hourly_chief, pulse_4h, daily_post_mortem, morning_brief, poly_4h_shadow_review.
Optional: --metrics '{"k": 1}'  --generated-at "2026-12-26 21:00:00 UTC-6"  --db PATH
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))

SCHEMA = """
CREATE TABLE IF NOT EXISTS report_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_key TEXT NOT NULL,
    report_name TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    window_label TEXT DEFAULT '',
    status TEXT DEFAULT 'OK',
    delivery_channels TEXT DEFAULT '',
    summary_text TEXT NOT NULL,
    metrics_json TEXT DEFAULT '{}'
)
"""


def now_local():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S") + " UTC-6"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Log a report run for the Timeless Desk [5] REPORTS tab.")
    ap.add_argument("--key", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--window", default="")
    ap.add_argument("--channels", default="")
    ap.add_argument("--status", default="OK")
    ap.add_argument("--text", default=None, help="report text; if omitted, read from stdin")
    ap.add_argument("--metrics", default="{}")
    ap.add_argument("--generated-at", default=None)
    ap.add_argument("--db", default=os.environ.get("TIMELESS_DESK_DB", os.path.join(BASE, "db.sqlite")))
    a = ap.parse_args(argv)
    text = a.text if a.text is not None else sys.stdin.read()
    text = (text or "").strip("\n")
    if not text.strip():
        print("error: empty report text (pass --text or pipe it on stdin)", file=sys.stderr)
        return 2
    try:
        metrics = json.loads(a.metrics or "{}")
    except ValueError:
        print("error: --metrics must be valid JSON", file=sys.stderr)
        return 2
    conn = sqlite3.connect(a.db, timeout=10)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute(SCHEMA)
        cur = conn.execute(
            "INSERT INTO report_runs (report_key, report_name, generated_at, window_label, status,"
            " delivery_channels, summary_text, metrics_json) VALUES (?,?,?,?,?,?,?,?)",
            (a.key.strip(), a.name.strip(), a.generated_at or now_local(), a.window, a.status,
             a.channels, text, json.dumps(metrics, default=str)))
        conn.commit()
        print("logged report_runs id=%d key=%s" % (cur.lastrowid, a.key.strip()))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
