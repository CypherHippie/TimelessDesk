"""Automated nightly research routine for Timeless Desk (read-only Hyperliquid candles).

Runs 7-gate backtest discovery across all default coins and strategies, updates:
  - journal/trials.jsonl       (cumulative trial ledger for honest DSR N)
  - registry/approved.json     (ONLY 7-gate survivors)
  - journal/latest_brief.json  (compact morning brief for chief.py / dashboard.py)

Never places orders. Stdlib + requests only.
"""
import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime

import backtest_gate as bg

BASE = os.path.dirname(os.path.abspath(__file__))


def build_brief(rows, run_at=None):
    now_iso = run_at or datetime.now().astimezone().isoformat()
    approved = [
        {
            "strategy": r["strategy"],
            "coin": r["coin"],
            "return_2x_costs": r["return_2x_costs"],
            "max_drawdown_2x": r["max_drawdown_2x"],
            "t_stat": r.get("t_stat"),
            "dsr": r.get("dsr"),
        }
        for r in rows if r.get("verdict") == "PASS"
    ]
    fail_counts = Counter()
    for r in rows:
        for g in r.get("failed_gates") or []:
            fail_counts[g] += 1
    top_reject = None
    if fail_counts:
        gate_name, cnt = fail_counts.most_common(1)[0]
        top_reject = {"gate": gate_name, "count": cnt, "total": len(rows)}
    best = max(rows, key=lambda r: r.get("return_2x_costs", -999.0), default=None)
    best_cand = None
    if best is not None:
        best_cand = {
            "strategy": best["strategy"],
            "coin": best["coin"],
            "return_2x_costs": best["return_2x_costs"],
            "max_drawdown_2x": best["max_drawdown_2x"],
            "t_stat": best.get("t_stat"),
            "dsr": best.get("dsr"),
            "verdict": best.get("verdict"),
        }
    return {
        "date": now_iso[:10],
        "run_at": now_iso,
        "ideas_tested": len(rows),
        "approved_count": len(approved),
        "approved": approved,
        "top_reject": top_reject,
        "best_candidate": best_cand,
    }


def run_nightly(syms=bg.DEFAULT_SYMBOLS, days=bg.DEFAULT_DAYS, journal_dir=None, registry_dir=None):
    jdir = journal_dir or os.path.join(BASE, "journal")
    rdir = registry_dir or os.path.join(BASE, "registry")
    os.makedirs(jdir, exist_ok=True)
    os.makedirs(rdir, exist_ok=True)
    rows = bg.compare_all(
        syms=syms, days=days, journal_dir=jdir, registry_dir=rdir, record_trial=True
    )
    brief = build_brief(rows)
    brief["n_trials_to_date"] = bg.count_trials_to_date(jdir)
    brief_path = os.path.join(jdir, "latest_brief.json")
    with open(brief_path, "w", encoding="utf-8") as f:
        json.dump(brief, f, indent=2)
    return brief, rows


def main(argv=None):
    ap = argparse.ArgumentParser(description="Nightly 7-gate strategy research routine")
    ap.add_argument("--days", type=int, default=bg.DEFAULT_DAYS)
    ap.add_argument("--journal-dir", default=os.path.join(BASE, "journal"))
    ap.add_argument("--registry-dir", default=os.path.join(BASE, "registry"))
    a = ap.parse_args(argv)
    brief, _ = run_nightly(days=a.days, journal_dir=a.journal_dir, registry_dir=a.registry_dir)
    print(json.dumps(brief, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
