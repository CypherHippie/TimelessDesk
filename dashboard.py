"""Timeless Desk live dashboard (local only).

Serves a read-only live view of db.sqlite on http://127.0.0.1:8787
(port configurable with TIMELESS_DASHBOARD_PORT). Standard library only.
Never reads .env and never talks to any exchange.
"""
import gzip
import json
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import db  # noqa: E402
import killswitch
import macro_calendar  # noqa: E402
try:
    import fundamentals  # noqa: E402  (GB-65 macro calendar + live news shock guard)
except Exception:
    fundamentals = None
import risk  # noqa: E402
import scorecard  # noqa: E402

HOST = "127.0.0.1"

STATE_CACHE_TTL = 1.2  # seconds; repeated /api/state polls reuse one serialized response
_state_cache_lock = threading.Lock()
_state_build_lock = threading.Lock()
_state_cache = {"at": 0.0, "raw": None, "gz": None, "builds": 0}


def invalidate_state_cache():
    """Drop the short /api/state cache after a dashboard action changes desk state."""
    with _state_cache_lock:
        _state_cache["at"] = 0.0
        _state_cache["raw"] = None
        _state_cache["gz"] = None


def cached_state_payload():
    """Return (raw_json_bytes, gzip_bytes) for /api/state, rebuilding at most once per TTL."""
    now = time.monotonic()
    with _state_cache_lock:
        if _state_cache["raw"] is not None and (now - _state_cache["at"]) < STATE_CACHE_TTL:
            return _state_cache["raw"], _state_cache["gz"]
    with _state_build_lock:
        now = time.monotonic()
        with _state_cache_lock:
            if _state_cache["raw"] is not None and (now - _state_cache["at"]) < STATE_CACHE_TTL:
                return _state_cache["raw"], _state_cache["gz"]
        raw = json.dumps(build_state(), default=str).encode("utf-8")
        gz = gzip.compress(raw, compresslevel=6)
        with _state_cache_lock:
            _state_cache["at"] = time.monotonic()
            _state_cache["raw"] = raw
            _state_cache["gz"] = gz
            _state_cache["builds"] += 1
        return raw, gz


def client_accepts_gzip(header_value):
    if not header_value:
        return False
    for part in str(header_value).split(","):
        token = part.strip().lower()
        if not token:
            continue
        name, _, params = token.partition(";")
        if name.strip() != "gzip":
            continue
        q = 1.0
        for param in params.split(";"):
            param = param.strip()
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        return q > 0
    return False

try:
    PORT = int(os.environ.get("TIMELESS_DASHBOARD_PORT", "8787"))
except ValueError:
    PORT = 8787

def poly_max_open():
    """GB-20: Polymarket's own slot limit, read from prediction_poly.py source (no import)."""
    try:
        with open(os.path.join(BASE, "prediction_poly.py"), encoding="utf-8") as f:
            m = re.search(r"^MAX_OPEN_POLY\s*=\s*(\d+)", f.read(), re.M)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return 3


def poly_hold_to_expiry():
    """GB-37: Polymarket Pure Hold-to-Expiry flag, read from prediction_poly.py source (no import).
    True when HOLD_TO_EXPIRY = True (routine Polymarket TP / SL exits are off)."""
    try:
        with open(os.path.join(BASE, "prediction_poly.py"), encoding="utf-8") as f:
            m = re.search(r"^HOLD_TO_EXPIRY\s*=\s*(True|False)", f.read(), re.M)
        if m:
            return m.group(1) == "True"
    except Exception:
        pass
    return False


def poly_rules():
    """GB-45: Polymarket strategy constants read from prediction_poly.py source (no import, read-only)."""
    out = {"band_min": 0.73, "band_max": 0.78, "band_max_15m": 0.77, "bet_cap": 0.0075, "clob_veto_threshold": 0.45,
           "max_open": poly_max_open(), "hold_to_expiry": poly_hold_to_expiry()}
    try:
        with open(os.path.join(BASE, "prediction_poly.py"), encoding="utf-8") as f:
            txt = f.read()
        for key, name in (("band_min", "ENTRY_PRICE_MIN"), ("band_max", "ENTRY_PRICE_MAX"),
                          ("band_max_15m", "ENTRY_PRICE_MAX_15M"),
                          ("bet_cap", "MAX_WEIGHT_PER_TRADE"), ("clob_veto_threshold", "CLOB_VETO_THRESHOLD")):
            m = re.search(r"^" + name + r"\s*=\s*([0-9.]+)", txt, re.M)
            if m:
                out[key] = float(m.group(1))
    except Exception:
        pass
    lo, hi, hi15 = out["band_min"], out["band_max"], out["band_max_15m"]
    out["band_label"] = "15M: %.0f¢–%.0f¢ · 1H/4H: %.0f¢–%.0f¢" % (lo * 100, hi15 * 100, lo * 100, hi * 100)
    return out


def poly_arena_snapshot(conn):
    """GB-45: Poly Arena data (read-only): Polymarket Intel file + closed PREDICTION history from db.sqlite."""
    out = {"rules": poly_rules(), "intel": None, "closed": [], "stats": {}}
    try:
        out["intel"] = build_poly_intel_view()
    except Exception as e:
        out["intel"] = {"ok": False, "markets": [], "error": type(e).__name__}
    try:
        if table_exists(conn, "positions"):
            closed = rows(conn, "SELECT * FROM positions WHERE status='CLOSED' AND sleeve='PREDICTION'" + db.excluded_bug_clause(conn) + " ORDER BY id DESC LIMIT 10")
            has_trades = table_exists(conn, "trades")
            for p in closed:
                p["mode"] = gb90_mode(p.get("mode"))
                p["question"] = _prediction_question(conn, p)
                p["exit_price"] = None
                if has_trades:
                    r = conn.execute("SELECT price FROM trades WHERE position_id=? AND side='SELL' ORDER BY id DESC LIMIT 1",
                                     (p["id"],)).fetchone()
                    if r and r["price"] is not None:
                        p["exit_price"] = float(r["price"])
                if p["exit_price"] is None and p.get("last_price") is not None:
                    p["exit_price"] = float(p["last_price"])
            out["closed"] = closed
            st = dict(conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END),0) AS wins,"
                " COALESCE(SUM(CASE WHEN pnl_usd <= 0 THEN 1 ELSE 0 END),0) AS losses,"
                " COALESCE(SUM(pnl_usd),0) AS realized, COALESCE(SUM(fees_usd),0) AS fees,"
                " COALESCE(SUM(CASE WHEN COALESCE(fees_usd,0) > 0 THEN 1 ELSE 0 END),0) AS taker_exits"
                " FROM positions WHERE status='CLOSED' AND sleeve='PREDICTION'" + gb90_paper_clause(conn) + db.excluded_bug_clause(conn)).fetchone())
            st["settled"] = conn.execute(
                "SELECT COUNT(*) FROM positions WHERE status='CLOSED' AND sleeve='PREDICTION' AND exit_reason LIKE '%settled%'" + gb90_paper_clause(conn) + db.excluded_bug_clause(conn)).fetchone()[0]
            st["settled_wins"] = conn.execute(
                "SELECT COUNT(*) FROM positions WHERE status='CLOSED' AND sleeve='PREDICTION' AND exit_reason LIKE '%settled%' AND pnl_usd > 0" + gb90_paper_clause(conn) + db.excluded_bug_clause(conn)).fetchone()[0]
            out["stats"] = st
    except Exception as e:
        out["error"] = type(e).__name__
    return out



AGENT_ORDER = ["HOUND", "VAULT", "FLASH", "SHADOW", "ALARM", "CASHOUT", "ECHO", "CHIEF", "BRAIN", "PREDICT"]
FRESH_SECONDS = 60      # heartbeat younger than this = green
STALE_SECONDS = 300     # younger than this = amber, older = red


class _GB90ReadConnection(sqlite3.Connection):
    def close(self):
        try:
            import quant_telemetry
            scopes = getattr(quant_telemetry._scope_local, "scopes", None)
            if scopes is not None:
                item = scopes.get(id(self))
                if item is not None and item[0] is self:
                    scopes.pop(id(self), None)
        finally:
            super().close()


def ro_connect():
    """Read-only connection (WAL-safe), timeout 5s."""
    path = os.path.abspath(db.DB_PATH).replace("\\", "/")
    if not path.startswith("/"):
        path = "/" + path  # Windows drive path -> file:///C:/...
    from urllib.parse import quote
    conn = sqlite3.connect("file:" + quote(path) + "?mode=ro", uri=True, timeout=5, factory=_GB90ReadConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def rows(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def unrealized(p):
    """Mark-to-market PnL of an open position from real DB fields (last_price
    recorded by ALARM). Returns None when last_price is missing."""
    try:
        if p.get("last_price") is None or not p.get("entry_price"):
            return None
        sgn = 1 if p["side"] == "LONG" else -1
        frac = p["remaining_frac"] if p.get("remaining_frac") is not None else 1.0
        gross = sgn * (p["last_price"] / p["entry_price"] - 1.0) * p["size_usd"] * frac
        return (p.get("realized_usd") or 0.0) + gross
    except Exception:
        return None


def pause_is_active(pause_until):
    """True only if pause_until is set and still in the future (local UTC-6).
    The desk leaves an old, already-expired pause_until in desk_state, so the
    dashboard must not show it as a current pause."""
    if not pause_until:
        return False
    try:
        pu = datetime.strptime(str(pause_until)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
    except Exception:
        return False
    return db.now_local() < pu


def _poly_end_ts(conn, p):
    """GB-43: window end epoch for an open Polymarket position (dashboard display only)."""
    try:
        if table_exists(conn, "prediction_poly_positions"):
            r = conn.execute("SELECT end_ts FROM prediction_poly_positions WHERE position_id=? LIMIT 1",
                             (p["id"],)).fetchone()
            if r and r["end_ts"] is not None:
                return float(r["end_ts"])
    except Exception:
        pass
    return None


def _prediction_question(conn, p):
    """Human-readable Hyperliquid HIP-4 outcome title for a PREDICTION position, taken from
    the PAPER buy note PREDICT writes (fallback: the scanner snapshot)."""
    try:
        if table_exists(conn, "trades"):
            r = conn.execute("SELECT note FROM trades WHERE position_id=? AND kind='LIMIT_FILL' ORDER BY id LIMIT 1",
                             (p["id"],)).fetchone()
            if r and r["note"] and " | " in r["note"]:
                parts = r["note"].split(" | ")
                if len(parts) >= 2 and parts[1].strip():
                    return parts[1].strip()
        if table_exists(conn, "prediction_markets") and p.get("entry_mint_sig"):
            r = conn.execute("SELECT question FROM prediction_markets WHERE condition_id=? LIMIT 1",
                             (p["entry_mint_sig"],)).fetchone()
            if r and r["question"]:
                return r["question"]
    except Exception:
        pass
    return None


def prediction_snapshot(conn):
    out = {"markets": [], "scan": None}
    if table_exists(conn, "prediction_markets"):
        out["markets"] = rows(conn, "SELECT * FROM prediction_markets ORDER BY rank")
        for m in out["markets"]:
            if m.get("scanned_epoch"):
                m["age_s"] = time.time() - m["scanned_epoch"]
    if table_exists(conn, "prediction_scan"):
        r = conn.execute("SELECT * FROM prediction_scan WHERE id=1").fetchone()
        if r:
            out["scan"] = dict(r)
            out["scan"]["age_s"] = time.time() - r["scanned_epoch"] if r["scanned_epoch"] else None
    if table_exists(conn, "positions"):
        ops = rows(conn, "SELECT * FROM positions WHERE sleeve='PREDICTION' AND status='OPEN'" + gb90_paper_clause(conn))
        out["open_positions"] = len(ops)
        out["exposure_usd"] = sum((p["size_usd"] or 0) * (p["remaining_frac"] if p.get("remaining_frac") is not None else 1.0)
                                 for p in ops)
        out["closed_positions"] = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE sleeve='PREDICTION' AND status='CLOSED'" + gb90_paper_clause(conn) + db.excluded_bug_clause(conn)).fetchone()[0]
        out["realized_pnl_usd"] = conn.execute(
            "SELECT COALESCE(SUM(pnl_usd),0) FROM positions WHERE sleeve='PREDICTION' AND status='CLOSED'" + gb90_paper_clause(conn) + db.excluded_bug_clause(conn)).fetchone()[0]
    return out


def equity_curve(conn, current_equity):
    """Rebuild the realized PAPER equity path from the trades ledger, using the
    same accounting desk.py uses: LIMIT_FILL subtracts the entry fee; EXIT and
    partial exits add gross - fee. KILL_MARKET_CLOSE rows are applied to
    equity_usd by killswitch.py (GB-26 fix; the 9 historical closes were
    reconciled into equity_usd), so they are applied here like any other exit."""
    selected = gb90_selected(conn)
    if selected == "LIVE":
        return gb90_live_curve(conn)
    start = risk.PAPER_STARTING_EQUITY_USD
    pts = [{"t": None, "equity": start, "label": "start"}]
    eq = start
    if table_exists(conn, "trades"):
        trs = rows(conn, "SELECT t.*, p.entry_price AS pos_entry, p.side AS pos_side FROM trades t"
                         " LEFT JOIN positions p ON p.id = t.position_id"
                         " WHERE " + gb90_trade_mode_sql(conn) + " = 'PAPER'"  # GB-90: PAPER equity only
                         + (" AND (t.position_id IS NULL OR t.position_id NOT IN (SELECT position_id FROM excluded_bug_positions))"
                            if db.excluded_bug_clause(conn) else "")  # GB-71
                         + " ORDER BY t.id")
        # GB-17: PAPER faucet deposits are part of equity but not trading P&L; apply them in time order
        faucet = []
        if table_exists(conn, "events"):
            for ev in rows(conn, "SELECT created_at, detail FROM events WHERE kind='PAPER_FAUCET' ORDER BY id"):
                m = re.search(r"PAPER FAUCET: \+\$([0-9.]+)", ev["detail"] or "")
                if m:
                    faucet.append({"created_at": ev["created_at"], "amt": float(m.group(1))})
        merged = [(t["created_at"] or "", 0, t) for t in trs] + [(f["created_at"] or "", 1, f) for f in faucet]
        merged.sort(key=lambda x: (str(x[0])[:19], x[1]))
        for _ts, _kind, t in merged:
            if _kind == 1:
                eq += t["amt"]
                pts.append({"t": t["created_at"], "equity": eq, "label": "PAPER faucet +$%.2f (deposit, not trading P&L)" % t["amt"],
                            "applied": True})
                continue
            kind = t["kind"]
            fee = t["fee_usd"] or 0.0
            if kind == "LIMIT_FILL":
                eq -= fee
            else:
                if t["pos_entry"] in (None, 0) or t["price"] is None or t["size_usd"] is None:
                    continue
                sgn = 1 if t["pos_side"] == "LONG" else -1
                eq += sgn * (t["price"] / t["pos_entry"] - 1.0) * t["size_usd"] - fee
            pts.append({"t": t["created_at"], "equity": eq, "label": "%s %s" % (kind, t["symbol"]), "applied": True})
    pts.append({"t": "now", "equity": current_equity, "label": "current equity", "applied": True})
    return pts


def _load_nightly_brief():
    p = os.path.join(BASE, "journal", "latest_brief.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# GB-48: enriched morning research brief (read-only).
# Sources (all local, never written):
#   journal/latest_brief.json          compact brief written by nightly_research.py
#   journal/backtest_compare_*.json    full per-candidate rows (incl. unseen Sharpe), if present
#   journal/trials.jsonl               cumulative trial ledger (per-candidate gates, t-stat, DSR)
#   registry/approved.json             7/7 survivors
# ---------------------------------------------------------------------------
_GB48_GATE_LABELS = {
    "no_lookahead": "Look-ahead",
    "sample_size": "Sample Size",
    "costs_x2_return": "2x Costs Return",
    "unseen_30pct_sharpe": "Unseen Sharpe",
    "walk_forward_windows": "Walk-Forward",
    "t_statistic": "t-stat",
    "deflated_sharpe": "Deflated Sharpe",
}
_GB48_GATE_ORDER = ["no_lookahead", "sample_size", "costs_x2_return", "unseen_30pct_sharpe",
                    "walk_forward_windows", "t_statistic", "deflated_sharpe"]


def _gb48_parse_ts(s):
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except Exception:
        return None


def _gb48_read_json(p):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _gb48_run_rows(brief):
    """Return (rows, source) for the run described by the brief, or ([], None)."""
    import glob as _glob
    jdir = os.path.join(BASE, "journal")
    run_ts = _gb48_parse_ts(brief.get("run_at"))
    n = brief.get("ideas_tested")
    # 1) detailed compare file whose rows belong to this run (within 15 min of run_at)
    cands = []
    for d in (jdir, os.path.join(BASE, "research")):
        cands += _glob.glob(os.path.join(d, "backtest_compare_*.json"))
        cands += _glob.glob(os.path.join(d, "results*.json"))
    best = None
    for p in cands:
        rows = _gb48_read_json(p)
        if isinstance(rows, dict):
            rows = rows.get("rows") or rows.get("results")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            continue
        rts = [_gb48_parse_ts(r.get("run_at")) for r in rows if isinstance(r, dict)]
        rts = [t for t in rts if t is not None]
        if not rts:
            continue
        if run_ts is not None and abs(max(rts) - run_ts) > 900:
            continue
        if isinstance(n, int) and n > 0 and len(rows) != n:
            continue
        key = max(rts)
        if best is None or key > best[0]:
            best = (key, rows, os.path.basename(p))
    if best is not None:
        return best[1], "journal/" + best[2]
    # 2) trial ledger: the ideas_tested trials recorded in this run (same minute window)
    tp = os.path.join(jdir, "trials.jsonl")
    trials = []
    try:
        with open(tp, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    trials.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        trials = []
    if trials and run_ts is not None:
        sel = [t for t in trials if (_gb48_parse_ts(t.get("ts")) is not None
                                     and run_ts - 900 <= _gb48_parse_ts(t.get("ts")) <= run_ts + 60)]
        if isinstance(n, int) and n > 0 and len(sel) > n:
            sel = sel[-n:]
        if sel and (not isinstance(n, int) or n <= 0 or len(sel) == n):
            return sel, "journal/trials.jsonl"
    return [], None


def _gb48_norm(r):
    fg = r.get("failed_gates")
    if fg is None and isinstance(r.get("gates"), list):
        fg = [g.get("gate") for g in r["gates"] if isinstance(g, dict) and g.get("pass") is False]
    fg = list(fg or [])
    ret = r.get("return_2x_costs", r.get("ret_2x"))
    mdd = r.get("max_drawdown_2x", r.get("mdd_2x"))
    verdict = str(r.get("verdict") or "").upper()
    passed = verdict in ("PASS", "APPROVED")
    return {
        "strategy": r.get("strategy"),
        "coin": r.get("coin"),
        "sharpe": r.get("unseen_30pct_sharpe_2x", r.get("sharpe")),
        "ret_2x_cost": ret,
        "max_dd": mdd,
        "t_stat": r.get("t_stat"),
        "dsr": r.get("dsr"),
        "trades": r.get("trades_2x", r.get("trades")),
        "failed_gates": fg,
        "failed_gate_labels": [_GB48_GATE_LABELS.get(g, g) for g in fg],
        "gates_passed": (7 - len(fg)) if not passed else 7,
        "verdict": "APPROVED" if passed else "REJECTED",
    }


def _load_research_brief():
    brief = _load_nightly_brief()
    if not isinstance(brief, dict):
        return None
    out = dict(brief)  # keep every existing key (best_candidate, ideas_tested, ...)
    try:
        out["generated_at"] = brief.get("run_at")
        out["trials_to_date"] = brief.get("n_trials_to_date")
        tr = brief.get("top_reject") or {}
        out["top_rejection_reason"] = tr.get("gate")
        rows, source = _gb48_run_rows(brief)
        norm = [_gb48_norm(r) for r in rows if isinstance(r, dict)]
        out["detail_source"] = source
        out["detail_rows"] = len(norm)
        total = brief.get("ideas_tested") if isinstance(brief.get("ideas_tested"), int) and brief.get("ideas_tested") > 0 else len(norm)
        breakdown = []
        if norm:
            from collections import Counter as _C
            cnt = _C(g for r in norm for g in r["failed_gates"])
            order = {g: i for i, g in enumerate(_GB48_GATE_ORDER)}
            for g, c in sorted(cnt.items(), key=lambda kv: (-kv[1], order.get(kv[0], 99))):
                breakdown.append({"reason": g, "label": _GB48_GATE_LABELS.get(g, g), "count": c,
                                  "total": total, "pct": round(c / total * 100.0, 1) if total else None})
            passed_all = {g: total - cnt.get(g, 0) for g in _GB48_GATE_ORDER}
            out["gate_pass_counts"] = passed_all
        elif tr.get("gate"):
            c = tr.get("count")
            t = tr.get("total") or total
            breakdown.append({"reason": tr.get("gate"), "label": _GB48_GATE_LABELS.get(tr.get("gate"), tr.get("gate")),
                              "count": c, "total": t,
                              "pct": round(c / t * 100.0, 1) if isinstance(c, (int, float)) and t else None})
        out["rejection_breakdown"] = breakdown

        def _key(r):
            t = r.get("t_stat")
            d = r.get("dsr")
            ret = r.get("ret_2x_cost")
            return (t if isinstance(t, (int, float)) else -1e9,
                    d if isinstance(d, (int, float)) else -1e9,
                    ret if isinstance(ret, (int, float)) else -1e9)
        ranked = sorted(norm, key=_key, reverse=True)
        for i, r in enumerate(ranked):
            r["rank"] = i + 1
        out["ranking"] = "t_stat"
        if ranked:
            out["top_candidates"] = ranked[:5]
        else:
            bc = brief.get("best_candidate")
            if isinstance(bc, dict) and (bc.get("strategy") or bc.get("name")):
                fb = _gb48_norm(bc)
                fb["strategy"] = bc.get("strategy") or bc.get("name")
                fb["rank"] = 1
                if bc.get("verdict"):
                    fb["verdict"] = "APPROVED" if str(bc.get("verdict")).upper() in ("PASS", "APPROVED") else "REJECTED"
                out["top_candidates"] = [fb]
            else:
                out["top_candidates"] = []
        approved = [r for r in ranked if r["verdict"] == "APPROVED"]
        if not approved and isinstance(brief.get("approved"), list):
            approved = []
            for a in brief["approved"]:
                if isinstance(a, dict):
                    x = _gb48_norm(a)
                    x["verdict"] = "APPROVED"
                    approved.append(x)
        out["approved_strategies"] = approved
        reg = _gb48_read_json(os.path.join(BASE, "registry", "approved.json"))
        if isinstance(reg, dict):
            out["registry_approved_count"] = len(reg.get("approved") or [])
            out["registry_updated_at"] = reg.get("updated_at")
        if not out.get("summary"):
            it = brief.get("ideas_tested")
            ac = brief.get("approved_count")
            parts = []
            if it is not None:
                parts.append("%s ideas tested" % it)
            if ac is not None:
                parts.append("%s approved (7/7)" % ac)
            if breakdown:
                b0 = breakdown[0]
                parts.append("top rejection: %s %s/%s" % (b0["label"], b0["count"], b0["total"]))
            bc = brief.get("best_candidate") or {}
            if bc.get("strategy"):
                parts.append("best candidate: %s on %s" % (bc.get("strategy"), bc.get("coin") or "?"))
            out["summary"] = (" · ".join(parts) + ".") if parts else None
            out["summary_generated"] = True
    except Exception as e:  # never break /api/state
        out["enrich_error"] = str(e)[:200]
    return out


def _gb98g_drift_guards():
    """Read-only persisted drift guard levels for each ledger."""
    out = {"LIVE": {}, "PAPER": {}}
    try:
        c = ro_connect()
    except Exception:
        return out
    try:
        for mode in ("LIVE", "PAPER"):
            for key, base in (("poly", "poly_drift_guard_state"), ("perps", "drift_guard_state")):
                try:
                    r = c.execute("SELECT state, multiplier, n_trades, updated_at, state_json FROM "
                                  + base + "_" + mode.lower() + " WHERE id=1").fetchone()
                    if r is not None:
                        d = json.loads(r[4] or "{}")
                        out[mode][key] = {"state": r[0], "multiplier": r[1], "n_trades": r[2],
                                          "updated_at": r[3], "cusum_neg": d.get("cusum_neg")}
                except Exception:
                    pass
    finally:
        c.close()
    return out


def _fundamentals_guard_summary():
    """GB-65: lightweight cache-only fundamentals guard summary for /api/state (no network)."""
    out = {"guard_status": "CLEAR", "active_guard": None, "next_macro": None,
           "shock_count": 0, "feeds_ok_count": 0, "feeds_total": 4, "updated_at_cst": None}
    if fundamentals is None:
        return out
    try:
        snap = fundamentals.get_fundamentals_snapshot(allow_network=False)
        nxt = (snap.get("next_macro_events") or [None])[0]
        out.update({
            "guard_status": snap.get("guard_status") or "CLEAR",
            "active_guard": snap.get("active_guard"),
            "next_macro": ({
                "event_type": nxt.get("event_type"),
                "title": nxt.get("title"),
                "cst": nxt.get("cst"),
                "countdown": nxt.get("countdown"),
            } if isinstance(nxt, dict) else None),
            "shock_count": int(snap.get("shock_count") or 0),
            "feeds_ok_count": len(snap.get("feeds_ok") or []),
            "feeds_total": int(snap.get("feeds_total") or 4),
            "updated_at_cst": snap.get("updated_at_cst"),
        })
    except Exception:
        pass
    return out


def _build_fundamentals_intel():
    """GB-65: fundamentals snapshot for /api/intel (reads warm cache; refreshes only if cold/stale)."""
    if fundamentals is None:
        return {"ok": False, "guard_status": "CLEAR", "active_guard": None,
                "next_macro_events": [], "headlines": [], "shock_count": 0,
                "feeds_ok": [], "feeds_failed": [], "feeds_total": 0}
    try:
        return fundamentals.get_fundamentals_snapshot(allow_network=True)
    except Exception as e:
        return {"ok": False, "error": type(e).__name__, "guard_status": "CLEAR",
                "active_guard": None, "next_macro_events": [], "headlines": [],
                "shock_count": 0, "feeds_ok": [], "feeds_failed": [], "feeds_total": 0}


def _intel_summary():
    """GB-29: tiny live Intel summary for the [2] AGENT SWARM INTEL node (reads intel_snapshot.json only)."""
    out = {"ok": False, "fresh": False, "health": "stale", "age_sec": None, "coins_count": 0,
           "btc_pressure": None, "btc_lean": None, "btc_vote": "ABSTAIN", "active_voters": 0,
           "long_voters": 0, "short_voters": 0}
    try:
        with open(os.path.join(BASE, "intel_snapshot.json"), encoding="utf-8") as f:
            snap = json.load(f)
    except Exception:
        return out
    now = time.time()
    gen = snap.get("generated_at")
    age = round(now - gen, 1) if isinstance(gen, (int, float)) else None
    coins = snap.get("coins") or {}
    fresh = age is not None and age <= 120
    longs = shorts = 0
    for c in coins.values():
        if not isinstance(c, dict):
            continue
        ts, p = c.get("ts"), c.get("pressure")
        if not isinstance(ts, (int, float)) or now - ts > 120 or not isinstance(p, (int, float)):
            continue
        if p >= 0.25:
            longs += 1
        elif p <= -0.25:
            shorts += 1
    btc = coins.get("BTC") if isinstance(coins.get("BTC"), dict) else {}
    bp = btc.get("pressure") if isinstance(btc.get("pressure"), (int, float)) else None
    bts = btc.get("ts")
    bvote = "ABSTAIN"
    if bp is not None and isinstance(bts, (int, float)) and now - bts <= 120:
        bvote = "LONG" if bp >= 0.25 else ("SHORT" if bp <= -0.25 else "ABSTAIN")
    health = "stale" if age is None else ("fresh" if age <= FRESH_SECONDS else ("aging" if age <= 120 else "stale"))
    out.update({"ok": True, "fresh": fresh, "health": health, "age_sec": age, "coins_count": len(coins),
                "btc_pressure": round(bp, 4) if bp is not None else None, "btc_lean": btc.get("lean"),
                "btc_vote": bvote, "active_voters": longs + shorts, "long_voters": longs, "short_voters": shorts})
    return out


_VOTE_RE = re.compile(r"\b(HOUND|VAULT|FLASH|SHADOW|ALARM|CASHOUT|ECHO|CHIEF)=(LONG|SHORT|ABSTAIN)\b")


def swarm_snapshot(conn):
    """GB-17: latest real signal per agent from queue_messages + latest BRAIN vote tally from decisions."""
    out = {"latest": {}, "brain": None}
    if table_exists(conn, "queue_messages"):
        for sender in ("HOUND", "VAULT", "FLASH", "SHADOW", "ALARM", "CASHOUT", "ECHO", "CHIEF", "BRAIN", "PREDICT"):
            r = conn.execute("SELECT id, created_at, created_epoch, sender, topic, sleeve, payload_json FROM queue_messages"
                             " WHERE sender=? ORDER BY id DESC LIMIT 1", (sender,)).fetchone()
            if r is None:
                continue
            try:
                pj = json.loads(r["payload_json"] or "{}")
            except Exception:
                pj = {}
            if not isinstance(pj, dict):
                pj = {"value": pj}
            age = (time.time() - float(r["created_epoch"])) if r["created_epoch"] else None
            out["latest"][sender] = {"id": r["id"], "at": r["created_at"], "age_s": age, "topic": r["topic"],
                                     "sleeve": r["sleeve"], "payload": pj}
    # latest BRAIN tally: decisions that carry the "[HOUND=... ...]" vote string
    for d in rows(conn, "SELECT id, created_at, sleeve, symbol, action, reason FROM decisions ORDER BY id DESC LIMIT 60"):
        votes = dict(_VOTE_RE.findall(d["reason"] or ""))
        if votes:
            L = sum(v == "LONG" for v in votes.values())
            S = sum(v == "SHORT" for v in votes.values())
            m = re.match(r"\s*(LONG|SHORT) majority", d["reason"] or "")
            out["brain"] = {"id": d["id"], "at": d["created_at"], "sleeve": d["sleeve"], "symbol": d["symbol"],
                            "action": d["action"], "votes": votes, "long": L, "short": S,
                            "abstain": sum(v == "ABSTAIN" for v in votes.values()),
                            "side": (m.group(1) if m else None), "reason": (d["reason"] or "")[:400]}
            break
    ld = conn.execute("SELECT id, created_at, sleeve, symbol, action, reason FROM decisions ORDER BY id DESC LIMIT 1").fetchone()
    out["brain_last_decision"] = dict(ld) if ld is not None else None
    if out["brain_last_decision"]:
        out["brain_last_decision"]["reason"] = (out["brain_last_decision"]["reason"] or "")[:300]
    return out


# ---------------------------------------------------------------------------
# GB-49: Telemetry & Sleeve Slots + Risk Guardrails cockpit data (read-only).
# Every value comes from db.sqlite, risk.py, desk.py / prediction_poly.py source
# constants, or the desk's runtime mode. Nothing here writes anything.
# ---------------------------------------------------------------------------
def _gb49_src_const(fname, name, cast):
    try:
        with open(os.path.join(BASE, fname), encoding="utf-8") as f:
            m = re.search(r"^%s\s*=\s*([^#\n]+)" % re.escape(name), f.read(), re.M)
        if m:
            return cast(m.group(1).strip())
    except Exception:
        pass
    return None


def _gb49_env_flag(name):
    """Read ONE named lock flag from .env (or process env). Never returns anything else."""
    v = os.environ.get(name)
    if v is None:
        try:
            with open(os.path.join(BASE, ".env"), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith(name + "="):
                        v = line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            v = None
    return v


def _gb49_status(used_frac, tripped):
    if tripped:
        return "TRIPPED"
    if used_frac is not None and used_frac >= 0.60:
        return "WARN"
    return "OK"


def gb49_cockpit(conn, st, positions, agents, curve, slots, runtime_mode, weekly_pnl,
                 entries_paused, pause_active, now):
    out = {}
    try:
        eq = float(st.get("equity_usd") or 0.0)
        mode = str((runtime_mode or {}).get("mode") or st.get("mode") or "PAPER").upper()
        mmode = str(st.get("market_mode") or "").upper() or None
        # ---- sleeves ----
        perps = [p for p in positions if p.get("sleeve") != "PREDICTION"]
        poly = [p for p in positions if p.get("sleeve") == "PREDICTION"]
        meme_open = sum(1 for p in perps if p.get("sleeve") == "MEMES")

        def _sum(lst, k):
            t = 0.0
            for p in lst:
                try:
                    t += float(p.get(k) or 0.0)
                except Exception:
                    pass
            return t
        sleeves = []
        for key, label, lst, mx in (("perps", "PERPS", perps, slots["perps_max"]),
                                    ("poly", "POLYMARKET", poly, slots["poly_max"])):
            used = len(lst)
            sleeves.append({
                "key": key, "label": label, "used": used, "max": mx,
                "over_cap": used > mx, "over_by": max(0, used - mx),
                "exposure_usd": _sum(lst, "size_usd"),
                "unrealized_usd": _sum(lst, "unrealized_usd"),
                "symbols": [str(p.get("symbol")) for p in lst],
                "includes_memes": meme_open if key == "perps" else 0,
            })
        exposure = _sum(positions, "size_usd")
        unreal = _sum(positions, "unrealized_usd")
        stop_pct = risk.stop_pct_for_mode(mmode)
        perps_stop_risk = sum(float(p.get("size_usd") or 0.0) * abs(stop_pct) for p in perps)
        poly_max_loss = _sum(poly, "size_usd")
        fresh = sum(1 for a in agents if a.get("health") == "fresh")
        try:
            db_ok = conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        except Exception:
            db_ok = False
        tick_age = None
        try:
            d = db._parse_ts(st.get("updated_at"))
            if d is not None:
                tick_age = max(0.0, now - d.timestamp())
        except Exception:
            tick_age = None
        alerts = []
        for s in sleeves:
            if s["over_cap"]:
                alerts.append("%s %d/%d over cap (+%d) - draining naturally, no new entries" % (
                    s["label"], s["used"], s["max"], s["over_by"]))
        if st.get("kill_switch"):
            alerts.append("KILL SWITCH ON")
        if entries_paused:
            alerts.append("Entries paused")
        if pause_active:
            alerts.append("Loss-streak pause active")
        out["telemetry"] = {
            "sleeves": sleeves,
            "open_slots": len(positions),
            "total_slots": int(slots["perps_max"]) + int(slots["poly_max"]),
            "exposure_usd": exposure,
            "unrealized_usd": unreal,
            "equity_usd": eq,
            "exposure_to_equity": (exposure / eq) if eq > 0 else None,
            "stop_loss_pct": stop_pct,
            "perps_stop_risk_usd": perps_stop_risk,
            "poly_max_loss_usd": poly_max_loss,
            "est_stop_risk_usd": perps_stop_risk + poly_max_loss,
            "agents_fresh": fresh,
            "agents_total": len(agents),
            "regime": mmode,
            "db_ok": db_ok,
            "tick_age_s": tick_age,
            "tick_at": st.get("updated_at"),
            "mode": mode,
            "alerts": alerts,
        }
        # ---- guardrails ----
        gauges = []
        dstart = st.get("day_start_equity")
        day_chg = (eq / float(dstart) - 1.0) if dstart else None
        dlim = risk.DAILY_LOSS_KILL_PCT
        du = (max(0.0, -day_chg) / abs(dlim)) if day_chg is not None else None
        gauges.append({"key": "daily", "label": "Daily Loss", "note": "kill switch",
                       "current_pct": day_chg * 100 if day_chg is not None else None,
                       "limit_pct": dlim * 100, "used_frac": du, "source": "risk.py DAILY_LOSS_KILL_PCT",
                       "status": _gb49_status(du, day_chg is not None and day_chg <= dlim)})
        wk = (weekly_pnl or {}).get("pnl_pct")
        wlim = _gb49_src_const("desk.py", "WEEKLY_LOSS_LIMIT_PCT", float)
        if wlim:
            wu = (max(0.0, -float(wk)) / abs(wlim)) if wk is not None else None
            gauges.append({"key": "weekly", "label": "7-Day Loss",
                           "note": "entries pause" if mode == "PAPER" else "auto-demote",
                           "current_pct": float(wk) * 100 if wk is not None else None,
                           "current_usd": (weekly_pnl or {}).get("pnl_usd"),
                           "limit_pct": wlim * 100, "used_frac": wu, "source": "desk.py WEEKLY_LOSS_LIMIT_PCT",
                           "status": _gb49_status(wu, wk is not None and float(wk) <= wlim)})
        peak = None
        dd = None
        dd_basis = None
        if mode == "LIVE" and st.get("live_equity_usd"):
            leq = float(st["live_equity_usd"])
            peak = max(float(st.get("live_peak_equity") or leq), leq)
            dd = (leq - peak) / peak if peak > 0 else 0.0
            dd_basis = "LIVE equity vs live peak"
        else:
            vals = [float(p["equity"]) for p in (curve or []) if p.get("equity") is not None]
            if eq:
                vals.append(eq)
            if vals:
                peak = max(vals)
                dd = (eq - peak) / peak if peak > 0 else 0.0
            dd_basis = "PAPER equity vs realized peak"
        ddlim = _gb49_src_const("desk.py", "AUTO_DEMOTE_DRAWDOWN_PCT", float)
        ddu = (max(0.0, -dd) / abs(ddlim)) if (dd is not None and ddlim) else None
        gauges.append({"key": "drawdown", "label": "Drawdown", "note": "LIVE auto-demote ref",
                       "current_pct": dd * 100 if dd is not None else None, "peak_equity": peak,
                       "limit_pct": ddlim * 100 if ddlim else None, "used_frac": ddu, "basis": dd_basis,
                       "source": "desk.py AUTO_DEMOTE_DRAWDOWN_PCT",
                       "status": _gb49_status(ddu, dd is not None and ddlim is not None and dd <= ddlim)})
        cl = int(st.get("consecutive_losses") or 0)
        clim = risk.CONSECUTIVE_LOSSES_PAUSE
        cu = cl / clim if clim else None
        gauges.append({"key": "streak", "label": "Consecutive Losses",
                       "note": "%d min pause" % risk.LOSS_PAUSE_MINUTES,
                       "current": cl, "limit": clim, "used_frac": cu, "pause_active": bool(pause_active),
                       "source": "risk.py CONSECUTIVE_LOSSES_PAUSE",
                       "status": "WARN" if pause_active else _gb49_status(cu, cl >= clim)})
        cap = risk.max_fraction_for_mode(mmode)
        biggest = max([float(p.get("size_usd") or 0.0) for p in positions] or [0.0])
        bp = (biggest / eq) if eq > 0 else None
        pu = (bp / cap) if (bp is not None and cap) else None
        gauges.append({"key": "size", "label": "Largest Position", "note": "%s cap" % (mmode or "mode"),
                       "current_pct": bp * 100 if bp is not None else None, "current_usd": biggest,
                       "limit_pct": cap * 100, "used_frac": pu, "source": "risk.py max_fraction_for_mode",
                       "status": ("TRIPPED" if (bp is not None and bp > cap + 1e-9) else "OK")})  # sized AT the cap is normal
        paper_only = _gb49_src_const("prediction_poly.py", "PAPER_ONLY", lambda s: s == "True")
        live_max = float((runtime_mode or {}).get("live_max_usd") or st.get("live_max_usd") or 0.0)
        poly_live = _gb49_env_flag("POLYMARKET_LIVE_ENABLED")
        locks = [
            {"key": "PAPER_ONLY", "label": "PAPER ONLY", "value": ("True" if paper_only else ("False" if paper_only is False else "—")), "locked": paper_only is True},
            {"key": "LIVE_MAX_USD", "label": "LIVE MAX $", "value": "$%.2f" % live_max, "locked": live_max == 0.0},
            {"key": "POLYMARKET_LIVE_ENABLED", "label": "POLY LIVE", "value": (poly_live if poly_live is not None else "unset"), "locked": poly_live != "1"},
            {"key": "STOP_LOSS_PCT", "label": "STOP LOSS", "value": "%+.0f%%" % (risk.STOP_LOSS_PCT * 100), "locked": True},
            {"key": "MAX_OPEN_POSITIONS", "label": "PERPS CAP", "value": str(risk.MAX_OPEN_POSITIONS), "locked": True},
            {"key": "MAX_OPEN_POLY", "label": "POLY CAP", "value": str(slots["poly_max"]), "locked": True},
            {"key": "MAX_EQUITY_PER_TRADE", "label": "MAX / TRADE", "value": "%.0f%%" % (risk.MAX_EQUITY_PER_TRADE * 100), "locked": True},
            {"key": "CAREFUL_MAX_EQUITY_PER_TRADE", "label": "CAREFUL MAX", "value": "%.0f%%" % (risk.CAREFUL_MAX_EQUITY_PER_TRADE * 100), "locked": True},
        ]
        try:
            integ = bool(risk.verify_risk_integrity())
        except Exception:
            integ = False
        tripped = [g["label"] for g in gauges if g["status"] == "TRIPPED"]
        if st.get("kill_switch"):
            tripped.append("Kill switch")
        paper_locked = (mode == "PAPER") and paper_only is True and live_max == 0.0 and poly_live != "1"
        out["guardrails"] = {
            "gauges": gauges, "locks": locks, "risk_integrity_ok": integ,
            "kill_switch": bool(st.get("kill_switch")), "tripped": tripped,
            "overall": "LIMIT HIT" if tripped else ("GUARDRAILS ARMED" if integ else "RISK CHECK FAILED"),
            "paper_locked": paper_locked, "mode": mode,
        }
    except Exception as e:
        out["error"] = type(e).__name__
    return out



# ---------------------------------------------------------------------------
# GB-50: Scorecard + Heartbeats & Loss Memory cockpit data (read-only).
# Scorecard numbers come from scorecard.py views (same Active / Since Reset / All
# filters the panel's view buttons use); best/worst trade, today tally and coin rows
# apply the identical filters. Heartbeats come from agent_heartbeats, cooldowns and
# lessons from the lessons table. Nothing here writes anything.
# ---------------------------------------------------------------------------
def _gb50_epoch(s):
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ).timestamp()
    except Exception:
        return None


def _gb50_trade(r):
    if r is None:
        return None
    return {"id": r["id"], "mode": gb90_mode(r["mode"] if "mode" in r.keys() else None),
            "symbol": r["symbol"], "sleeve": scorecard._norm(r["sleeve"]),
            "side": r["side"], "pnl_usd": float(r["pnl_usd"] or 0.0), "closed_at": r["closed_at"],
            "exit_reason": r["exit_reason"]}


def _gb50_view(conn, view, today):
    sc = scorecard.compute_scorecard(conn, mode=view)
    base = None
    if view == "since_reset":
        base = sc.get("baseline_at") or ""
        if base == "":
            base = "9999"  # baseline not initialised -> nothing counted
    kept = []
    _excl = db.excluded_bug_ids(conn)  # GB-71
    for r in conn.execute("SELECT * FROM positions WHERE status='CLOSED'" + gb90_paper_clause(conn)):
        if r["id"] in _excl:
            continue
        if view != "all" and not scorecard.is_active_strategy(r):
            continue
        if base is not None:
            t = r["closed_at"]
            if not t or str(t)[:19] < str(base)[:19]:
                continue
        kept.append(r)
    tod = [r for r in kept if str(r["closed_at"] or "")[:10] == today]
    tw = sum(1 for r in tod if float(r["pnl_usd"] or 0.0) > 0)
    best = max(kept, key=lambda r: float(r["pnl_usd"] or 0.0)) if kept else None
    worst = min(kept, key=lambda r: float(r["pnl_usd"] or 0.0)) if kept else None
    t = sc.get("totals") or {}
    sleeves = []
    for s in sc.get("by_sleeve") or []:
        if s.get("sleeve") == "MEMES" and not s.get("closed"):
            continue
        sleeves.append({"sleeve": s.get("sleeve"),
                        "label": "POLYMARKET" if s.get("sleeve") == "PREDICTION" else s.get("sleeve"),
                        "closed": s.get("closed"), "wins": s.get("wins"), "losses": s.get("losses"),
                        "win_rate_pct": s.get("win_rate"), "realized_pnl_usd": s.get("net_pnl"),
                        "profit_factor": s.get("profit_factor"), "avg_win_usd": s.get("avg_win"),
                        "avg_loss_usd": s.get("avg_loss"), "open": s.get("open")})
    coins = sorted(sc.get("by_symbol") or [], key=lambda x: -abs(float(x.get("net_pnl") or 0.0)))
    return {
        "view": view,
        "baseline_at": sc.get("baseline_at"),
        "total": t.get("closed"), "wins": t.get("wins"), "losses": t.get("losses"),
        "win_rate_pct": t.get("win_rate"), "realized_pnl_usd": t.get("net_pnl"),
        "profit_factor": t.get("profit_factor"), "avg_win_usd": t.get("avg_win"),
        "avg_loss_usd": t.get("avg_loss"), "fees_usd": t.get("fees"),
        "best_trade": _gb50_trade(best), "worst_trade": _gb50_trade(worst),
        "sleeves": sleeves,
        "coins": [{"symbol": c.get("symbol"), "sleeve": c.get("sleeve"), "closed": c.get("closed"),
                   "win_rate_pct": c.get("win_rate"), "net_pnl": c.get("net_pnl")} for c in coins[:6]],
        "today_n": len(tod), "today_wins": tw, "today_losses": len(tod) - tw,
        "today_pnl_usd": sum(float(r["pnl_usd"] or 0.0) for r in tod),
    }


def gb50_scorecard(conn, today):
    return {"views": {v: _gb50_view(conn, v, today) for v in ("active", "since_reset", "all")},
            "today": today}


# GB-57: Polymarket 1h per-coin loss cooldowns. prediction_poly.py keeps no cooldown table:
# coin_loss_cooldown() looks at the latest CLOSED losing PREDICTION position on that coin
# (symbol LIKE 'poly-<COIN>-%', 15m / 1h / 4h, UP or DOWN) and blocks the coin for
# LOSS_COOLDOWN_SECONDS after its closed_at (local UTC-6 text). Mirrored here read-only,
# with the constants read from prediction_poly.py source (no import).
def _gb57_poly_cd_cfg():
    coins, secs = ("BTC", "ETH", "SOL", "XRP"), 3600.0
    try:
        with open(os.path.join(BASE, "prediction_poly.py"), encoding="utf-8") as f:
            txt = f.read()
        m = re.search(r"^COINS\s*=\s*\(([^)]*)\)", txt, re.M)
        if m:
            got = tuple(c.upper() for c in re.findall(r"['\"]([A-Za-z0-9]+)['\"]", m.group(1)))
            if got:
                coins = got
        m = re.search(r"^LOSS_COOLDOWN_SECONDS\s*=\s*([0-9.]+)", txt, re.M)
        if m:
            secs = float(m.group(1))
    except Exception:
        pass
    return coins, secs


def _gb57_poly_cooldowns(conn, now):
    out = []
    if not table_exists(conn, "positions"):
        return out
    coins, secs = _gb57_poly_cd_cfg()
    for coin in coins:
        r = conn.execute(
            "SELECT id, symbol, side, pnl_usd, closed_at FROM positions WHERE sleeve='PREDICTION'"
            " AND status='CLOSED' AND symbol LIKE ? AND pnl_usd < 0 AND closed_at IS NOT NULL"
            " ORDER BY closed_at DESC, id DESC LIMIT 1", ("poly-%s-%%" % coin,)).fetchone()
        if not r or not r["closed_at"]:
            continue
        ct = _gb50_epoch(r["closed_at"])
        if ct is None:
            continue
        exp = ct + secs
        pnl = float(r["pnl_usd"] or 0.0)
        mk = str(r["symbol"] or "").replace("poly-", "")
        hrs = round(secs / 3600.0, 1)
        out.append({
            "id": r["id"], "symbol": coin, "market": r["symbol"], "sleeve": "POLY",
            "side": "LOSS", "kind": "%gh loss cooldown" % hrs,
            "created_at": r["closed_at"], "closed_at": r["closed_at"], "pnl_usd": pnl,
            "expires_epoch": exp,
            "expires_at": datetime.fromtimestamp(exp, db.TZ).strftime("%Y-%m-%d %H:%M:%S UTC-6"),
            "remaining_sec": max(0, int(round(exp - now))), "active": exp > now, "hours": hrs,
            "reason": "%gh %s loss cooldown after %s #%s (-$%.2f)" % (hrs, coin, mk, r["id"], abs(pnl)),
        })
    return out


def gb50_heartbeats(conn, agents, now):
    out_agents = []
    for a in agents:
        age = a.get("age_s")
        out_agents.append({"name": a.get("agent"),
                           "label": "ORACLE" if a.get("agent") == "PREDICT" else a.get("agent"),
                           "status": a.get("status"), "health": a.get("health"),
                           "age_sec": (round(age, 1) if age is not None else None),
                           "fresh": a.get("health") == "fresh",
                           "last_beat": a.get("last_beat"), "loop_count": a.get("loop_count"),
                           "note": a.get("detail")})
    rank = {"stale": 0, "unknown": 0, "aging": 1, "fresh": 2}
    ordered = sorted(out_agents, key=lambda x: (rank.get(x["health"], 0),))  # stable: stale first
    fresh = sum(1 for x in out_agents if x["fresh"])
    active, recent_cd, lessons = [], [], []
    lessons_total = 0
    if table_exists(conn, "lessons"):
        lessons_total = conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0]
        seen = set()
        for l in rows(conn, "SELECT * FROM lessons ORDER BY id DESC"):
            pc = db.parse_perps_cooldown(l.get("check_rule"))
            item = {"id": l.get("id"), "symbol": l.get("symbol"), "sleeve": l.get("sleeve"),
                    "created_at": l.get("created_at"), "lesson": l.get("lesson")}
            if pc:
                sym, side, exp, loss_ep = pc
                cd = dict(item, symbol=sym, side=side, expires_epoch=exp,
                          expires_at=datetime.fromtimestamp(exp, db.TZ).strftime("%Y-%m-%d %H:%M:%S UTC-6"),
                          remaining_sec=max(0, int(round(exp - now))), active=exp > now,
                          hours=round((exp - loss_ep) / 3600.0, 1))
                key = (sym, side)
                if exp > now and key not in seen:
                    seen.add(key)
                    active.append(cd)
                recent_cd.append(cd)
                item["cooldown"] = {"side": side, "expires_at": cd["expires_at"], "active": cd["active"]}
            lessons.append(item)
    for c in active:
        c["sleeve"] = "PERPS"
        c.setdefault("kind", "directional")
        c.setdefault("reason", c.get("lesson") or "")
    for c in recent_cd:
        c["sleeve"] = "PERPS"
    poly_cd = []
    try:
        poly_cd = _gb57_poly_cooldowns(conn, now)
    except Exception:
        poly_cd = []
    perps_active_n = len(active)
    active.extend(c for c in poly_cd if c["active"])
    active.sort(key=lambda c: c["remaining_sec"])
    expired = [c for c in recent_cd if not c["active"]] + [c for c in poly_cd if not c["active"]]
    last_expired = max(expired, key=lambda c: c["expires_epoch"]) if expired else None
    last_loss = None
    for l in lessons:
        last_loss = l
        break
    return {
        "agents": ordered, "agents_total": len(out_agents), "agents_fresh": fresh,
        "agents_stale": sum(1 for x in out_agents if not x["fresh"]),
        "fresh_seconds": FRESH_SECONDS, "stale_seconds": STALE_SECONDS,
        "active_cooldowns": active, "active_cooldowns_count": len(active),
        "active_perps_cooldowns_count": perps_active_n,
        "active_poly_cooldowns_count": len(active) - perps_active_n,
        "poly_cooldowns": poly_cd, "last_expired_cooldown": last_expired,
        "recent_cooldowns": recent_cd[:4],
        "lessons": lessons[:6], "lessons_total": lessons_total,
        "lessons_today": sum(1 for l in lessons if str(l.get("created_at") or "")[:10] == db.now_local().strftime("%Y-%m-%d")),
        "server_epoch": now,
    }

# GB-53: header ticker / soak / pulse (read-only; intel_snapshot.json + desk_state only, no network)
def gb53_header(st, agents, nights, readiness, now):
    out = {"tickers": [], "soak": None, "uptime_s": None}
    snap = {}
    try:
        with open(os.path.join(BASE, "intel_snapshot.json"), encoding="utf-8") as f:
            snap = json.load(f) or {}
    except Exception:
        snap = {}
    coins = snap.get("coins") if isinstance(snap.get("coins"), dict) else {}
    for sym in ("BTC", "ETH", "SOL", "XRP"):
        c = coins.get(sym) if isinstance(coins.get(sym), dict) else {}
        px = c.get("mark")
        src = "intel"
        age = None
        try:
            age = round(now - float(c.get("ts")), 1) if c.get("ts") is not None else None
        except Exception:
            age = None
        if sym in ("BTC", "SOL"):
            dpx = st.get("%s_px" % sym.lower())
            if isinstance(dpx, (int, float)):
                px, src = dpx, "desk_state"
        pct = st.get("%s_1h_pct" % sym.lower()) if sym in ("BTC", "SOL") else None
        if not isinstance(pct, (int, float)):
            pct = None
        out["tickers"].append({"sym": sym, "px": px if isinstance(px, (int, float)) else None,
                               "pct_1h": pct, "src": src, "age_s": age})
    soak = None
    try:
        soak = ((readiness or {}).get("account_summary") or {}).get("paper_soak")
    except Exception:
        soak = None
    if isinstance(soak, dict) and soak.get("clean_nights") is not None:
        out["soak"] = {"clean_nights": soak.get("clean_nights"), "target": 3,
                       "paper_trades": soak.get("paper_trades"), "hours_run": soak.get("hours_run"),
                       "src": "live_readiness"}
    elif nights:
        out["soak"] = {"clean_nights": sum(1 for n in nights if n.get("clean")), "target": 3,
                       "paper_trades": None, "hours_run": None, "src": "paper_nights"}
    try:
        raw = str(st.get("started_at") or "")
        if raw:
            t0 = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
            out["uptime_s"] = max(0, round(now - t0.timestamp()))
    except Exception:
        out["uptime_s"] = None
    try:
        out["agents_online"] = sum(1 for a in agents if a.get("health") == "fresh")
        out["agents_total"] = len(agents)
    except Exception:
        pass
    return out




# ---------------------------------------------------------------- GB-64: Perps vs Polymarket 1H alignment (read-only badge)
# Same lookup rules as desk.py poly_1h_odds (kept separate because the dashboard never imports desk.py,
# which reads .env). BTC/ETH/SOL/XRP -> own 1H market; other Perps coins -> BTC 1H proxy.
GB64_POLY_1H_DIRECT = ("BTC", "ETH", "SOL", "XRP")
GB64_POLY_1H_MAX_AGE_S = 180.0
GB64_CONFLICT_PROB = 0.70
GB64_ALIGNED_PROB = 0.60


def _gb64_end_ts(end_date, slug):
    from datetime import timezone as _tz
    if end_date:
        s = str(end_date).strip().replace(" UTC", "").replace("Z", "")
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=_tz.utc).timestamp()
            except Exception:
                pass
    try:
        parts = str(slug or "").split("-")
        if len(parts) >= 4 and parts[-2] == "1h":
            return float(parts[-1]) + 3600.0
    except Exception:
        pass
    return None


def gb64_poly_1h_odds(conn, sym, now=None):
    now = time.time() if now is None else float(now)
    coin = str(sym or "").upper().strip()
    direct = coin in GB64_POLY_1H_DIRECT
    ref = coin if direct else "BTC"
    out = {"available": False, "reason": None, "symbol": coin, "ref_coin": ref, "is_proxy": not direct,
           "up_prob": None, "down_prob": None, "age_s": None, "end_ts": None, "slug": None}
    try:
        if not table_exists(conn, "prediction_markets"):
            out["reason"] = "missing"
            return out
        cur = conn.execute("SELECT * FROM prediction_markets WHERE UPPER(market_id)=? ORDER BY scanned_epoch DESC LIMIT 1",
                           (ref + "-1H",))
        row = cur.fetchone()
        if row is None:
            out["reason"] = "missing"
            return out
        r = dict(zip([d[0] for d in cur.description], tuple(row)))
        out["slug"] = r.get("slug")
        scanned = r.get("scanned_epoch")
        if scanned is None:
            out["reason"] = "missing"
            return out
        age = now - float(scanned)
        out["age_s"] = round(age, 1)
        end_ts = _gb64_end_ts(r.get("end_date"), r.get("slug"))
        out["end_ts"] = end_ts
        up = r.get("yes_price")
        dn = r.get("no_price")
        if up is None and dn is not None:
            up = 1.0 - float(dn)
        if up is None:
            out["reason"] = "missing"
            return out
        up = float(up)
        if up > 1.0 + 1e-9:
            up = up / 100.0
        up = min(1.0, max(0.0, up))
        out["up_prob"], out["down_prob"] = round(up, 4), round(1.0 - up, 4)
        if age > GB64_POLY_1H_MAX_AGE_S or age < -60:
            out["reason"] = "stale"
            return out
        if end_ts is None:
            out["reason"] = "missing"
            return out
        if end_ts <= now:
            out["reason"] = "expired"
            return out
        out["available"] = True
        out["reason"] = "ok"
        return out
    except Exception as e:
        out["available"] = False
        out["reason"] = "error: %s" % type(e).__name__
        return out


def gb64_open_poly_bets(conn):
    """Open Polymarket positions as [{id, symbol, coin, direction}] (direction 'Up'/'Down')."""
    bets = []
    try:
        if not table_exists(conn, "positions"):
            return bets
        has_meta = table_exists(conn, "prediction_poly_positions")
        for p in conn.execute("SELECT id, symbol FROM positions WHERE status='OPEN' AND sleeve='PREDICTION'").fetchall():
            pid, sym = p[0], str(p[1] or "")
            coin = direction = None
            if has_meta:
                m = conn.execute("SELECT coin, direction FROM prediction_poly_positions WHERE position_id=?", (pid,)).fetchone()
                if m is not None:
                    coin, direction = m[0], m[1]
            if not coin or not direction:
                parts = sym.split("-")  # 'poly-SOL-15M-DOWN'
                if len(parts) >= 4 and parts[0].lower() == "poly":
                    coin = coin or parts[1]
                    direction = direction or parts[-1]
            if coin and direction:
                bets.append({"id": pid, "symbol": sym, "coin": str(coin).upper(),
                             "direction": "UP" if str(direction).upper().startswith("U") else "DOWN"})
    except Exception:
        pass
    return bets


def gb64_poly_alignment(conn, pos, now=None, bets=None):
    """Alignment dict for one open PERPS position."""
    sym = str(pos.get("symbol") or "").upper()
    side = str(pos.get("side") or "LONG").upper()
    odds = gb64_poly_1h_odds(conn, sym, now)
    if bets is None:
        bets = gb64_open_poly_bets(conn)
    opp_dir = "UP" if side == "SHORT" else "DOWN"
    opp_bets = [b for b in bets if b["coin"] == sym and b["direction"] == opp_dir]
    out = {"status": "UNAVAILABLE", "ref_coin": odds["ref_coin"], "is_proxy": odds["is_proxy"],
           "up_prob": None, "down_prob": None, "opposing_prob": None, "aligned_prob": None,
           "opposing_open_poly": bool(opp_bets),
           "opposing_open_poly_symbol": (opp_bets[0]["symbol"] or ("#%s" % opp_bets[0]["id"])) if opp_bets else None,
           "data": odds.get("reason"), "age_s": odds.get("age_s"), "label": ""}
    ref_txt = odds["ref_coin"] + (" proxy" if odds["is_proxy"] else "")
    if odds.get("available"):
        up, dn = odds["up_prob"], odds["down_prob"]
        opp, ali = (up, dn) if side == "SHORT" else (dn, up)
        out.update({"up_prob": up, "down_prob": dn, "opposing_prob": opp, "aligned_prob": ali})
        if opp > GB64_CONFLICT_PROB + 1e-9 or opp_bets:
            st = "CONFLICT"
        elif ali + 1e-9 >= GB64_ALIGNED_PROB and not opp_bets:
            st = "ALIGNED"
        else:
            st = "NEUTRAL"
        out["status"] = st
        if st == "CONFLICT" and not (opp > GB64_CONFLICT_PROB + 1e-9):
            lead = "UP" if up >= dn else "DOWN"
            out["label"] = "POLY CONFLICT · OPEN %s %s BET · 1H %s %.0f%% %s" % (
                sym, opp_dir, ref_txt, max(up, dn) * 100.0, lead)
        elif st == "CONFLICT":
            out["label"] = "POLY 1H CONFLICT · %s %.0f%% %s" % (ref_txt, opp * 100.0, opp_dir)
            if opp_bets:
                out["label"] += " · OPEN %s BET" % opp_dir
        elif st == "ALIGNED":
            ali_dir = "DOWN" if side == "SHORT" else "UP"
            out["label"] = "POLY 1H ALIGNED · %s %.0f%% %s" % (ref_txt, ali * 100.0, ali_dir)
        else:
            lead = "UP" if up >= dn else "DOWN"
            out["label"] = "POLY 1H NEUTRAL · %s %.0f%% %s" % (ref_txt, max(up, dn) * 100.0, lead)
    else:
        why = str(odds.get("reason") or "missing").upper()
        if opp_bets:
            out["status"] = "CONFLICT"
            out["label"] = "POLY CONFLICT · OPEN %s %s BET · 1H %s" % (sym, opp_dir, why)
        else:
            out["status"] = "UNAVAILABLE"
            out["label"] = "POLY 1H N/A · %s" % why
    return out


def gb64_attach_alignment(conn, positions, now=None):
    try:
        bets = gb64_open_poly_bets(conn)
    except Exception:
        bets = []
    perps86 = None
    for p in positions:
        sleeve86 = str(p.get("sleeve") or "").upper()
        if sleeve86 == "PREDICTION":
            # GB-86: read-only alignment badge for open Polymarket cards
            try:
                if perps86 is None:
                    perps86 = gb86_open_perps(conn)
                p["poly_alignment"] = gb86_poly_card_alignment(conn, p, now, perps86)
            except Exception as e:
                p["poly_alignment"] = {"status": "UNAVAILABLE", "label": "POLY 1H N/A", "error": type(e).__name__}
            continue
        if sleeve86 != "PERPS":
            continue
        try:
            p["poly_alignment"] = gb64_poly_alignment(conn, p, now, bets)
        except Exception as e:
            p["poly_alignment"] = {"status": "UNAVAILABLE", "label": "POLY 1H N/A", "error": type(e).__name__}
    return positions


def gb86_open_perps(conn):
    """GB-86: open PERPS positions as [{id, symbol, side}] (read-only SELECT)."""
    out = []
    try:
        if not table_exists(conn, "positions"):
            return out
        for r in conn.execute("SELECT id, symbol, side FROM positions WHERE status='OPEN' AND sleeve='PERPS'").fetchall():
            out.append({"id": r[0], "symbol": str(r[1] or "").upper().strip(),
                        "side": "SHORT" if str(r[2] or "LONG").upper().startswith("S") else "LONG"})
    except Exception:
        pass
    return out


def gb86_poly_meta(conn, pos):
    """GB-86: (coin, timeframe, direction) for an open Polymarket position."""
    coin = tf = direction = None
    try:
        if table_exists(conn, "prediction_poly_positions"):
            m = conn.execute("SELECT coin, timeframe, direction FROM prediction_poly_positions WHERE position_id=?",
                             (pos.get("id"),)).fetchone()
            if m is not None:
                coin, tf, direction = m[0], m[1], m[2]
    except Exception:
        pass
    parts = str(pos.get("symbol") or "").split("-")  # 'poly-SOL-15M-DOWN'
    if len(parts) >= 4 and parts[0].lower() == "poly":
        coin = coin or parts[1]
        tf = tf or parts[2]
        direction = direction or parts[-1]
    if not direction:
        sd = str(pos.get("side") or "").upper()
        if sd in ("UP", "DOWN"):
            direction = sd
    coin = str(coin).upper().strip() if coin else None
    tf = str(tf).upper().strip() if tf else None
    if direction:
        d = str(direction).upper().strip()
        direction = "UP" if d.startswith("U") else ("DOWN" if d.startswith("D") else None)
    return coin, tf, direction


def gb86_poly_card_alignment(conn, pos, now=None, perps=None):
    """GB-86: alignment dict for one open PREDICTION (Polymarket) position (display only).

    CONFLICT  : an open Perps position on the same coin opposes the bet, or 1H opposing odds > 70%.
    ALIGNED   : an open Perps position on the same coin agrees with the bet, or 1H aligned odds >= 60%.
    NEUTRAL   : 1H odds available and neither of the above.
    UNAVAILABLE: no open Perps on the coin and no usable 1H odds (badge hidden).
    """
    coin, tf, direction = gb86_poly_meta(conn, pos)
    out = {"status": "UNAVAILABLE", "coin": coin, "timeframe": tf, "direction": direction,
           "ref_coin": None, "is_proxy": None, "up_prob": None, "down_prob": None,
           "aligned_prob": None, "opposing_prob": None, "perps_match": None, "perps_side": None,
           "perps_sides": [], "data": None, "age_s": None, "label": "", "tooltip": ""}
    if not coin or not direction:
        out["label"] = "POLY N/A"
        out["tooltip"] = "Polymarket position coin/direction unknown"
        return out
    if perps is None:
        perps = gb86_open_perps(conn)
    same = [q for q in perps if q["symbol"] == coin]
    agree_side = "LONG" if direction == "UP" else "SHORT"
    opp_side = "SHORT" if direction == "UP" else "LONG"
    sides = sorted({q["side"] for q in same})
    out["perps_sides"] = sides
    if opp_side in sides:
        out["perps_match"], out["perps_side"] = "CONFLICT", opp_side
    elif agree_side in sides:
        out["perps_match"], out["perps_side"] = "ALIGNED", agree_side
    odds = gb64_poly_1h_odds(conn, coin, now)
    out.update({"ref_coin": odds.get("ref_coin"), "is_proxy": odds.get("is_proxy"),
                "data": odds.get("reason"), "age_s": odds.get("age_s")})
    avail = bool(odds.get("available"))
    up = dn = ali = opp = None
    if avail:
        up, dn = odds["up_prob"], odds["down_prob"]
        ali, opp = (up, dn) if direction == "UP" else (dn, up)
        out.update({"up_prob": up, "down_prob": dn, "aligned_prob": ali, "opposing_prob": opp})
    odds_conflict = avail and opp > GB64_CONFLICT_PROB + 1e-9
    odds_aligned = avail and ali + 1e-9 >= GB64_ALIGNED_PROB
    if out["perps_match"] == "CONFLICT" or odds_conflict:
        st = "CONFLICT"
    elif out["perps_match"] == "ALIGNED" or odds_aligned:
        st = "ALIGNED"
    elif avail:
        st = "NEUTRAL"
    else:
        st = "UNAVAILABLE"
    out["status"] = st
    ref_txt = str(odds.get("ref_coin") or "") + (" proxy" if odds.get("is_proxy") else "")
    parts = []
    if st == "CONFLICT":
        if out["perps_match"] == "CONFLICT":
            parts.append("PERP " + opp_side)
        if avail and (odds_conflict or out["perps_match"] != "CONFLICT"):
            parts.append("1H %.0f%% %s" % (opp * 100.0, "DOWN" if direction == "UP" else "UP"))
        elif avail:
            lead = "UP" if up >= dn else "DOWN"
            parts.append("1H %.0f%% %s" % (max(up, dn) * 100.0, lead))
    elif st == "ALIGNED":
        if out["perps_match"] == "ALIGNED":
            parts.append("PERP " + agree_side)
        if avail:
            parts.append("1H %.0f%% %s" % (ali * 100.0, direction))
    elif st == "NEUTRAL":
        lead = "UP" if up >= dn else "DOWN"
        parts.append("1H %.0f%% %s" % (max(up, dn) * 100.0, lead))
    if st == "UNAVAILABLE":
        out["label"] = "POLY 1H N/A · %s" % str(odds.get("reason") or "missing").upper()
    else:
        out["label"] = " · ".join([st] + parts)
    tip = "Polymarket %s%s %s" % (coin, (" " + tf) if tf else "", direction)
    if sides:
        tip += " · open Perps on %s: %s" % (coin, "/".join(sides))
    else:
        tip += " · no open Perps on %s" % coin
    if avail:
        tip += " · 1H %s: UP %.0f%% · DOWN %.0f%%" % (ref_txt, up * 100.0, dn * 100.0)
    else:
        tip += " · 1H %s %s" % (ref_txt, str(odds.get("reason") or "missing").upper())
    if odds.get("age_s") is not None:
        tip += " · scan %.0fs ago" % float(odds["age_s"])
    out["tooltip"] = tip
    return out

# ---------------------------------------------------------------------------
# GB-90: separate read-only Polymarket LIVE ledger and PAPER ledger
# ---------------------------------------------------------------------------
GB90_WALLET_TTL = 15.0
_gb90_wallet_lock = threading.Lock()
_gb90_wallet = {"addr": None, "at": None, "pusd": None, "error": None, "checked_at": None,
                "busy": False, "stale": False}


def gb90_mode(v):
    return "LIVE" if str(v or "").strip().upper() == "LIVE" else "PAPER"


def _gb90_has_col(conn, table, col):
    return any(r[1] == col for r in conn.execute("PRAGMA table_info(%s)" % table).fetchall())


def gb90_selected(conn):
    import quant_telemetry
    return quant_telemetry.scoped_mode(conn) or "PAPER"


def gb90_scope(conn, mode):
    import quant_telemetry
    return quant_telemetry.scope_connection(conn, mode)


def gb90_paper_clause(conn, alias=""):
    """SQL fragment restricting positions to the connection's ledger (default PAPER; legacy NULL = PAPER)."""
    selected = gb90_selected(conn)
    if not _gb90_has_col(conn, "positions", "mode"):
        return " AND 0" if selected == "LIVE" else ""
    return " AND (CASE WHEN UPPER(TRIM(COALESCE(%smode, 'PAPER'))) = 'LIVE' THEN 'LIVE' ELSE 'PAPER' END) = '%s'" % (
        alias + "." if alias else "", selected)


def gb90_trade_mode_sql(conn):
    pm = "p.mode" if _gb90_has_col(conn, "positions", "mode") else "NULL"
    tm = "t.mode" if _gb90_has_col(conn, "trades", "mode") else "NULL"
    # A linked trade inherits its position's mode. Only orphan trades use their own mode.
    return "(CASE WHEN p.id IS NOT NULL THEN COALESCE(%s, 'PAPER') ELSE COALESCE(%s, 'PAPER') END)" % (pm, tm)


def _gb90_wallet_refresh(addr):
    try:
        ple = poly_live_exec
        value = round(float(ple.erc20_balance(ple.PUSD, addr)), 6)
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("invalid balance")
        with _gb90_wallet_lock:
            if _gb90_wallet["addr"] == addr:
                _gb90_wallet.update(pusd=value, error=None, checked_at=db.ts(), stale=False)
    except Exception as e:
        with _gb90_wallet_lock:
            if _gb90_wallet["addr"] == addr:
                _gb90_wallet.update(error=type(e).__name__, stale=_gb90_wallet["pusd"] is not None)
    finally:
        with _gb90_wallet_lock:
            _gb90_wallet["busy"] = False


def gb90_wallet_snapshot():
    """Cached read-only pUSD balance. Never blocks the dashboard on Polygon RPC."""
    empty = {"funder_address": None, "wallet_pusd": None, "wallet_error": None,
             "wallet_checked_at": None, "wallet_stale": False, "wallet_loading": False}
    if poly_live_exec is None:
        empty["wallet_error"] = "poly_live_exec unavailable"
        return empty
    try:
        addr = poly_live_exec.wallet_public_address()
    except Exception as e:
        empty["wallet_error"] = type(e).__name__
        return empty
    if not addr:
        return empty
    start = False
    now = time.monotonic()
    with _gb90_wallet_lock:
        c = _gb90_wallet
        if c["addr"] != addr:
            c.update(addr=addr, at=None, pusd=None, error=None, checked_at=None, stale=False)
        expired = c["at"] is None or (now - c["at"]) >= GB90_WALLET_TTL
        if expired and not c["busy"]:
            c["busy"] = True
            c["at"] = now
            start = True
    if start:
        try:
            threading.Thread(target=_gb90_wallet_refresh, args=(addr,), name="gb90-poly-wallet", daemon=True).start()
        except Exception:
            with _gb90_wallet_lock:
                _gb90_wallet["busy"] = False
    with _gb90_wallet_lock:
        c = _gb90_wallet
        return {"funder_address": addr, "wallet_pusd": c["pusd"], "wallet_error": c["error"],
                "wallet_checked_at": c["checked_at"], "wallet_stale": bool(c["stale"]),
                "wallet_loading": bool(c["busy"])}


def gb90_poly_live_ledger(conn):
    out = {"armed": False, "funder_address": None, "wallet_pusd": None,
           "live_max_usd": 0.0, "live_max_bet_usd": 0.0,
           "open_count": 0, "open_exposure_usd": 0.0, "closed_count": 0,
           "wins": 0, "losses": 0, "realized_pnl_usd": 0.0, "fees_usd": 0.0,
           "unrealized_pnl_usd": 0.0, "read_only": True}
    if poly_live_exec is not None:
        try:
            out["armed"] = bool(poly_live_exec.live_enabled(conn))
        except Exception:
            out["armed"] = False
        try:
            env = poly_live_exec._load_env()
            out["live_max_usd"] = float(poly_live_exec.poly_live_max_usd(env, conn=conn))
            out["live_max_bet_usd"] = float(poly_live_exec.poly_live_max_bet_usd(env, conn=conn))
        except Exception as e:
            out["config_error"] = type(e).__name__
    out.update(gb90_wallet_snapshot())
    if table_exists(conn, "positions") and _gb90_has_col(conn, "positions", "mode"):
        ps = rows(conn, "SELECT * FROM positions WHERE COALESCE(mode, 'PAPER') = 'LIVE' AND sleeve='PREDICTION'"
                  + db.excluded_bug_clause(conn))
        for p in ps:
            out["fees_usd"] += float(p.get("fees_usd") or 0.0)
            if p.get("status") == "OPEN":
                frac = p.get("remaining_frac")
                out["open_count"] += 1
                out["open_exposure_usd"] += float(p.get("size_usd") or 0.0) * float(1.0 if frac is None else frac)
                u = unrealized(p)
                if u is not None:
                    out["unrealized_pnl_usd"] += float(u)
            elif p.get("status") == "CLOSED":
                pnl = float(p.get("pnl_usd") or 0.0)
                out["closed_count"] += 1
                out["realized_pnl_usd"] += pnl
                if pnl > 0:
                    out["wins"] += 1
                else:
                    out["losses"] += 1
    for k in ("open_exposure_usd", "realized_pnl_usd", "fees_usd", "unrealized_pnl_usd"):
        out[k] = round(out[k], 6)
    return out


def _gb90_tag_positions(conn, ps):
    for p in ps:
        p["mode"] = gb90_mode(p.get("mode"))
        if p.get("sleeve") == "PREDICTION" and "question" not in p:
            p["question"] = _prediction_question(conn, p)
    return ps


def _gb90_poly_closed(conn, mode):
    if not _gb90_has_col(conn, "positions", "mode"):
        return []
    ps = rows(conn, "SELECT * FROM positions WHERE status='CLOSED' AND sleeve='PREDICTION'"
              " AND COALESCE(mode, 'PAPER') = ?" + db.excluded_bug_clause(conn) + " ORDER BY id DESC LIMIT 10", (mode,))
    _gb90_tag_positions(conn, ps)
    for p in ps:
        p["exit_price"] = None
        if table_exists(conn, "trades"):
            r = conn.execute("SELECT price FROM trades WHERE position_id=? AND side='SELL' ORDER BY id DESC LIMIT 1",
                             (p["id"],)).fetchone()
            if r and r["price"] is not None:
                p["exit_price"] = float(r["price"])
        if p["exit_price"] is None and p.get("last_price") is not None:
            p["exit_price"] = float(p["last_price"])
    return ps


def _gb90_trades(conn, mode=None, limit=30):
    if not table_exists(conn, "trades"):
        return []
    expr = gb90_trade_mode_sql(conn)
    sql = ("SELECT t.*, " + expr + " AS gb90_mode FROM trades t LEFT JOIN positions p ON p.id=t.position_id")
    args = []
    if mode is not None:
        sql += " WHERE " + expr + " = ?"
        args.append(mode)
    sql += " ORDER BY t.id DESC LIMIT ?"
    args.append(int(limit))
    out = rows(conn, sql, tuple(args))
    for t in out:
        t["mode"] = gb90_mode(t.pop("gb90_mode", None))
    return out


def gb90_mode_views(conn):
    """Per-mode recent history, so filtering never loses LIVE rows behind newer PAPER rows."""
    if not _gb90_has_col(conn, "positions", "mode"):
        return {}
    has_live = conn.execute("SELECT 1 FROM positions WHERE COALESCE(mode,'PAPER')='LIVE' LIMIT 1").fetchone()
    if not has_live and table_exists(conn, "trades") and _gb90_has_col(conn, "trades", "mode"):
        has_live = conn.execute("SELECT 1 FROM trades WHERE mode='LIVE' LIMIT 1").fetchone()
    if not has_live:
        return {}
    out = {}
    for mode in ("LIVE", "PAPER"):
        closed = rows(conn, "SELECT * FROM positions WHERE status='CLOSED' AND COALESCE(mode,'PAPER')=?"
                      + db.excluded_bug_clause(conn) + " ORDER BY COALESCE(closed_at,'') DESC, id DESC LIMIT 30", (mode,))
        out[mode] = {"closed_positions": _gb90_tag_positions(conn, closed),
                     "trades": _gb90_trades(conn, mode),
                     "poly_closed": _gb90_poly_closed(conn, mode)}
    return out


def _build_state_base():
    conn = ro_connect()
    try:
        now = time.time()
        st = dict(conn.execute("SELECT * FROM desk_state WHERE id=1").fetchone() or {})
        today = db.now_local().strftime("%Y-%m-%d")

        hb = {r["agent"]: r for r in rows(conn, "SELECT * FROM agent_heartbeats")}
        agents = []
        for name in AGENT_ORDER + [a for a in hb if a not in AGENT_ORDER and a != "PREDICT_FAST"]:
            r = hb.get(name)
            if r is None:
                agents.append({"agent": name, "last_beat": None, "age_s": None, "status": None,
                               "detail": None, "loop_count": None, "health": "unknown"})
                continue
            age = now - r["last_beat_epoch"] if r["last_beat_epoch"] else None
            if age is None:
                health = "unknown"
            elif age <= FRESH_SECONDS:
                health = "fresh"
            elif age <= STALE_SECONDS:
                health = "aging"
            else:
                health = "stale"
            if r["status"] and r["status"] != "OK" and health == "fresh":
                health = "aging"
            agents.append({"agent": name, "last_beat": r["last_beat"], "age_s": age, "status": r["status"],
                           "detail": r["detail"], "loop_count": r["loop_count"], "health": health})

        positions = rows(conn, "SELECT * FROM positions WHERE status='OPEN' ORDER BY id")
        for p in positions:
            p["mode"] = gb90_mode(p.get("mode"))
            p["unrealized_usd"] = unrealized(p)
            if p.get("sleeve") == "PREDICTION":
                p["question"] = _prediction_question(conn, p)
                p["poly_end_ts"] = _poly_end_ts(conn, p)  # GB-43: Battlefield countdown (read-only)
        try:
            gb64_attach_alignment(conn, positions, now)  # GB-64: Perps vs Polymarket 1H alignment badge
        except Exception:
            pass
        closed_positions = rows(conn, "SELECT * FROM positions WHERE status='CLOSED'" + db.excluded_bug_clause(conn)
                                     + " ORDER BY COALESCE(closed_at,'') DESC, id DESC LIMIT 30")  # GB-71
        for p in closed_positions:
            p["mode"] = gb90_mode(p.get("mode"))
            if p.get("sleeve") == "PREDICTION":
                p["question"] = _prediction_question(conn, p)
        closed_stats = dict(conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END),0) AS wins,"
            " COALESCE(SUM(CASE WHEN pnl_usd <= 0 THEN 1 ELSE 0 END),0) AS losses, COALESCE(SUM(pnl_usd),0) AS realized"
            " FROM positions WHERE status='CLOSED'" + gb90_paper_clause(conn) + db.excluded_bug_clause(conn)).fetchone())  # GB-71
        closed_stats["today_n"] = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status='CLOSED' AND substr(closed_at,1,10)=?" + gb90_paper_clause(conn) + db.excluded_bug_clause(conn), (today,)).fetchone()[0]
        closed_stats["today_wins"] = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status='CLOSED' AND substr(closed_at,1,10)=? AND pnl_usd > 0" + gb90_paper_clause(conn) + db.excluded_bug_clause(conn),
            (today,)).fetchone()[0]

        decisions = rows(conn, "SELECT * FROM decisions ORDER BY id DESC LIMIT 40")
        queue = rows(conn, "SELECT id, created_at, sender, topic, sleeve, payload_json, processed"
                           " FROM queue_messages ORDER BY id DESC LIMIT 40")
        for q in queue:
            pj = q.get("payload_json") or ""
            q["payload_preview"] = pj if len(pj) <= 160 else pj[:157] + "..."
            q.pop("payload_json", None)
        trades = _gb90_trades(conn)
        lessons = rows(conn, "SELECT * FROM lessons ORDER BY id DESC")
        events = rows(conn, "SELECT * FROM events ORDER BY id DESC LIMIT 30") if table_exists(conn, "events") else []
        orders = rows(conn, "SELECT * FROM orders WHERE status='OPEN' ORDER BY id DESC") if table_exists(conn, "orders") else []
        orders_recent = rows(conn, "SELECT * FROM orders ORDER BY id DESC LIMIT 30") if table_exists(conn, "orders") else []  # GB-51: Live Dispatches ORDERS tab (read-only)
        nights = rows(conn, "SELECT * FROM paper_nights ORDER BY night DESC LIMIT 10") if table_exists(conn, "paper_nights") else []

        counts = {"trades_today": 0, "skips_today": 0, "exits_today": 0, "decisions_total": 0,
                  "queue_total": 0, "closed_positions_total": 0}
        for r in conn.execute("SELECT action, COUNT(*) AS n FROM decisions WHERE substr(created_at,1,10)=? GROUP BY action",
                              (today,)):
            if r["action"] == "TRADE":
                counts["trades_today"] = r["n"]
            elif r["action"] == "SKIP":
                counts["skips_today"] = r["n"]
            elif r["action"] == "EXIT":
                counts["exits_today"] = r["n"]
        counts["decisions_total"] = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
        counts["queue_total"] = conn.execute("SELECT COUNT(*) FROM queue_messages").fetchone()[0]
        counts["closed_positions_total"] = conn.execute("SELECT COUNT(*) FROM positions WHERE status='CLOSED'" + gb90_paper_clause(conn) + db.excluded_bug_clause(conn)).fetchone()[0]

        curve = equity_curve(conn, st.get("equity_usd"))
        prediction = prediction_snapshot(conn)
        score_views = {}
        try:
            score_views = scorecard.compute_all_views(conn)
            score = score_views["scorecard"]
        except Exception as e:
            score = {"error": type(e).__name__, "by_sleeve": [], "by_symbol": [], "totals": {}}
        runtime_mode = db.get_runtime_mode(conn)
        entries_paused = db.get_entries_paused(conn)
        scoped_pauses = db.pause_state(conn)
        weekly_pnl = db.weekly_realized_pnl_pct(conn)
        pending_approvals = db.list_pending_approvals(conn, status="PENDING", limit=20)
        try:
            poly_arena = poly_arena_snapshot(conn)
        except Exception as e:
            poly_arena = {"rules": {}, "intel": None, "closed": [], "stats": {}, "error": type(e).__name__}
        try:
            swarm = swarm_snapshot(conn)
        except Exception as e:
            swarm = {"latest": {}, "brain": None, "error": type(e).__name__}
        faucet_total = db.paper_faucet_total(conn)
        try:
            poly_live_ledger = gb90_poly_live_ledger(conn)
        except Exception as e:
            poly_live_ledger = {"armed": False, "funder_address": None, "wallet_pusd": None,
                                "live_max_usd": 0.0, "live_max_bet_usd": 0.0, "open_count": None,
                                "open_exposure_usd": None, "closed_count": None, "wins": None, "losses": None,
                                "realized_pnl_usd": None, "fees_usd": None, "read_only": True,
                                "error": type(e).__name__}
        mode_views = gb90_mode_views(conn)
        live_positions_total = 0
        if _gb90_has_col(conn, "positions", "mode"):
            live_positions_total = conn.execute(
                "SELECT COUNT(*) FROM positions WHERE COALESCE(mode,'PAPER')='LIVE'" + db.excluded_bug_clause(conn)).fetchone()[0]
    finally:
        excluded_bug_losses = db.excluded_bug_summary(conn)  # GB-71 (before conn.close())
        conn.close()

    risk_limits = {
        "MAX_EQUITY_PER_TRADE": risk.MAX_EQUITY_PER_TRADE,
        "CAREFUL_MAX_EQUITY_PER_TRADE": risk.CAREFUL_MAX_EQUITY_PER_TRADE,
        "MAX_OPEN_POSITIONS": risk.MAX_OPEN_POSITIONS,
        "MAX_OPEN_POLY": poly_max_open(),
        "POLY_HOLD_TO_EXPIRY": poly_hold_to_expiry(),
        "STOP_LOSS_PCT": risk.STOP_LOSS_PCT,
        "NO_BUYS_STOP_LOSS_PCT": risk.NO_BUYS_STOP_LOSS_PCT,
        "TAKE_PROFIT_TIERS": list(risk.TAKE_PROFIT_TIERS),
        "MAX_SLIPPAGE_PCT": risk.MAX_SLIPPAGE_PCT,
        "DAILY_LOSS_KILL_PCT": risk.DAILY_LOSS_KILL_PCT,
        "CONSECUTIVE_LOSSES_PAUSE": risk.CONSECUTIVE_LOSSES_PAUSE,
        "LOSS_PAUSE_MINUTES": risk.LOSS_PAUSE_MINUTES,
        "MEME_GATE_THRESHOLD": risk.MEME_GATE_THRESHOLD,
        "ECHO_MAX_WEIGHT": risk.ECHO_MAX_WEIGHT,
        "PAPER_STARTING_EQUITY_USD": risk.PAPER_STARTING_EQUITY_USD,
        "KILL_SWITCH_DEADLINE_SECONDS": risk.KILL_SWITCH_DEADLINE_SECONDS,
    }
    # GB-20: separate slot counts. Perps slots = open non-PREDICTION positions
    # (same rule desk.py uses: sleeve!='PREDICTION'); Poly slots = open PREDICTION positions.
    _slot_perps_mode = "LIVE" if runtime_mode.get("mode") == "LIVE" else "PAPER"
    _slot_poly_mode = "LIVE" if str(st.get("poly_mode") or "PAPER").upper() == "LIVE" else "PAPER"
    perps_open = sum(1 for p in positions if p.get("sleeve") != "PREDICTION"
                     and gb90_mode(p.get("mode")) == _slot_perps_mode)
    poly_open = sum(1 for p in positions if p.get("sleeve") == "PREDICTION"
                    and gb90_mode(p.get("mode")) == _slot_poly_mode)
    slots = {
        "perps_open": perps_open,
        "perps_max": risk.MAX_OPEN_POSITIONS,
        "poly_open": poly_open,
        "poly_max": risk_limits["MAX_OPEN_POLY"],
        "label": "Perps %d/%d · Poly %d/%d" % (perps_open, risk.MAX_OPEN_POSITIONS,
                                              poly_open, risk_limits["MAX_OPEN_POLY"]),
    }
    try:
        _c49 = ro_connect()
        try:
            cockpit49 = gb49_cockpit(_c49, st, [p for p in positions if gb90_mode(p.get("mode")) == "PAPER"],
                                     agents, curve,
                                     dict(slots,
                                          perps_open=sum(1 for p in positions if p.get("sleeve") != "PREDICTION" and gb90_mode(p.get("mode")) == "PAPER"),
                                          poly_open=sum(1 for p in positions if p.get("sleeve") == "PREDICTION" and gb90_mode(p.get("mode")) == "PAPER")),
                                     runtime_mode, db.weekly_realized_pnl_pct(_c49, mode="PAPER"),
                                     entries_paused, pause_is_active(st.get("pause_until")), now)
        finally:
            _c49.close()
    except Exception as e:
        cockpit49 = {"error": type(e).__name__}
    try:
        _c50 = ro_connect()
        try:
            gb50 = {"scorecard": gb50_scorecard(_c50, today), "heartbeats": gb50_heartbeats(_c50, agents, now)}
        finally:
            _c50.close()
    except Exception as e:
        gb50 = {"error": type(e).__name__}
    return {
        "slots": slots,
        "cockpit49": cockpit49,
        "header_tickers": (lambda _h53: dict(_h53, coins={t["sym"]: t for t in _h53["tickers"]}))(gb53_header(st, agents, nights, (json.loads(st["live_readiness_json"]) if st.get("live_readiness_json") else None), now)),
        "gb50": gb50,
        "generated_at": db.ts(),
        "today": today,
        "desk_state": st,
        "heartbeats": agents,
        "positions": positions,
        "closed_positions": closed_positions,
        "poly_live_ledger": poly_live_ledger,
        "mode_views": mode_views,
        "live_positions_total": live_positions_total,
        "decisions": decisions,
        "queue": queue,
        "trades": trades,
        "lessons": lessons,
        "events": events,
        "orders": orders,
        "orders_recent": orders_recent,
        "paper_nights": nights,
        "counts": counts,
        "equity_curve": curve,
        "risk": risk_limits,
        "pause_active": pause_is_active(st.get("pause_until")),
        "closed_stats": closed_stats,
        "server_epoch": now,
        "prediction": prediction,
        "scorecard": score,
        "scorecard_all": score_views.get("scorecard_all"),
        "scorecard_since_reset": score_views.get("scorecard_since_reset"),
        "strategy_baseline_at": score_views.get("strategy_baseline_at"),
        "quant_telemetry": score_views.get("quant_telemetry"),  # GB-79 measurement-only telemetry
        "live_readiness": (json.loads(st["live_readiness_json"]) if st.get("live_readiness_json") else None),
        "poly_live_readiness": poly_live_readiness_snapshot(),  # GB-80 read-only Polymarket readiness
        "runtime_mode": runtime_mode,
        "entries_paused": entries_paused,
        **scoped_pauses,
        "weekly_pnl": weekly_pnl,
        "macro_blackout": (lambda _b: {"blocked": _b[0], "event": _b[1], "next": macro_calendar.next_macro_event()})(macro_calendar.in_macro_blackout()),
        "pending_approvals": pending_approvals,
        "poly_arena": poly_arena,
        "swarm": swarm,
        "paper_faucet_total_usd": faucet_total,
        "excluded_bug_losses": excluded_bug_losses,  # GB-71: audit of cleaned fixed-bug losses
        "paper_trading_pnl_usd": ((float(st["equity_usd"]) - risk.PAPER_STARTING_EQUITY_USD - faucet_total)
                                  if st.get("equity_usd") is not None else None),
        "nightly_brief": _load_nightly_brief(),
        "research_brief": _load_research_brief(),
        "intel_summary": _intel_summary(),
        "fundamentals_guard": _fundamentals_guard_summary(),
        "drift_guards": _gb98g_drift_guards(),
        "mode_meta": {
            "mode": st.get("mode") or "PAPER",
            "live_max_usd": st.get("live_max_usd") or 0.0,
            "mode_changed_at": st.get("mode_changed_at"),
            "mode_changed_by": st.get("mode_changed_by"),
            "live_equity_usd": st.get("live_equity_usd"),
            "live_readiness_at": st.get("live_readiness_at"),
        },
    }


def gb90_live_curve(conn):
    """LIVE cumulative realized P&L, starting at zero. Never uses the simulated PAPER balance."""
    if not table_exists(conn, "positions"):
        return []
    closed = rows(conn, "SELECT id, symbol, pnl_usd, closed_at FROM positions WHERE status='CLOSED'"
                  + gb90_paper_clause(conn) + db.excluded_bug_clause(conn)
                  + " ORDER BY COALESCE(closed_at,''), id")
    if not closed:
        return []
    pts = [{"t": None, "equity": 0.0, "label": "LIVE start", "mode": "LIVE"}]
    run = 0.0
    for p in closed:
        run += float(p.get("pnl_usd") or 0.0)
        pts.append({"t": p.get("closed_at"), "equity": round(run, 6),
                    "label": "LIVE %s" % (p.get("symbol") or ""), "mode": "LIVE", "applied": True})
    pts.append({"t": "now", "equity": round(run, 6), "label": "LIVE realized P&L", "mode": "LIVE", "applied": True})
    return pts


def _gb90_tag_list(items, mode):
    out = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        d = dict(item)
        m = str(d.get("mode") or "PAPER").strip().upper()
        d["mode"] = "SYSTEM" if m == "SYSTEM" else gb90_mode(m)
        if d["mode"] in (mode, "SYSTEM"):
            out.append(d)
    return out


def _gb90_curve_stats(curve):
    vals = [float(p["equity"]) for p in (curve or []) if p.get("equity") is not None]
    peak = None
    max_dd = 0.0
    max_pct = 0.0
    for v in vals:
        peak = v if peak is None else max(peak, v)
        dd = peak - v
        max_dd = max(max_dd, dd)
        if peak > 0:
            max_pct = max(max_pct, dd / peak * 100.0)
    return round(max_dd, 4), round(max_pct, 4)


def gb90_report_mode(r):
    """Explicit report metadata wins; historical reports without mode metadata are PAPER."""
    import quant_telemetry
    if not isinstance(r, dict):
        return "PAPER"
    direct = str(r.get("mode") or "").strip().upper()
    if direct in ("PAPER", "LIVE"):
        return direct
    m = quant_telemetry.explicit_ledger_mode(r.get("metrics_json"))
    if m:
        return m
    text = str(r.get("summary_text") or "").strip()
    first = text.splitlines()[0] if text else ""
    match = re.match(r"^\s*[\[(](LIVE|PAPER)(?:\s*[·:|\-]\s*[^\])]*)?[\])]", first, re.I)
    if match:
        return match.group(1).upper()
    match = re.search(r"\b(?:mode|ledger_mode)\s*[=:]\s*(LIVE|PAPER)\b", first, re.I)
    if match:
        return match.group(1).upper()
    return "PAPER"


def _gb90_live_cockpit(base, conn, st, opens, summary, weekly, now):
    import copy
    c = copy.deepcopy(base.get("cockpit49") or {})
    if not c.get("telemetry"):
        return c
    T = c["telemetry"]
    eq = summary.get("equity_usd")
    eqv = float(eq or 0.0)
    perps = [p for p in opens if p.get("sleeve") != "PREDICTION"]
    poly = [p for p in opens if p.get("sleeve") == "PREDICTION"]
    for s in T.get("sleeves") or []:
        lst = poly if s.get("key") == "poly" else perps
        mx = int(s.get("max") or 0)
        s.update(used=len(lst), over_cap=len(lst) > mx, over_by=max(0, len(lst) - mx),
                 exposure_usd=sum(float(p.get("size_usd") or 0) for p in lst),
                 unrealized_usd=sum(float(p.get("unrealized_usd") or 0) for p in lst),
                 symbols=[str(p.get("symbol")) for p in lst],
                 includes_memes=sum(1 for p in lst if p.get("sleeve") == "MEMES"))
    exposure = sum(float(p.get("size_usd") or 0) for p in opens)
    stop_pct = risk.stop_pct_for_mode(st.get("market_mode"))
    pr = sum(float(p.get("size_usd") or 0) for p in perps) * abs(stop_pct)
    py = sum(float(p.get("size_usd") or 0) for p in opens if p.get("sleeve") == "PREDICTION")
    alerts = []
    for s in T.get("sleeves") or []:
        if s.get("over_cap"):
            alerts.append("%s %d/%d over cap" % (s.get("label"), s["used"], s["max"]))
    if st.get("kill_switch"):
        alerts.append("KILL SWITCH ON")
    if base.get("entries_paused"):
        alerts.append("Entries paused")
    T.update(open_slots=len(opens), exposure_usd=exposure, unrealized_usd=summary["unrealized_pnl_usd"],
             equity_usd=eqv, exposure_to_equity=(exposure / eqv if eqv > 0 else None),
             perps_stop_risk_usd=pr, poly_max_loss_usd=py, est_stop_risk_usd=pr + py,
             mode="LIVE", alerts=alerts)

    G = c.get("guardrails")
    if G:
        for g in G.get("gauges") or []:
            k = g.get("key")
            val = None
            if k == "daily":
                val = summary["today_pnl_usd"] / eqv if eqv > 0 else None
                g["note"] = "LIVE realized today / LIVE balance"
            elif k == "weekly":
                val = weekly.get("pnl_pct") if eqv > 0 else None
                g["current_usd"] = weekly.get("pnl_usd")
                g["note"] = "LIVE realized, last 7 days"
            elif k == "drawdown":
                val = -summary["max_drawdown_pct"] / 100.0 if eqv > 0 else None
                g["peak_equity"] = None
                g["basis"] = "LIVE cumulative P&L drawdown / LIVE balance"
            elif k == "streak":
                streak = summary["consecutive_losses"]
                lim = g.get("limit") or risk.CONSECUTIVE_LOSSES_PAUSE
                g["current"] = streak
                g["used_frac"] = streak / lim if lim else None
                g["pause_active"] = False
                g["status"] = _gb49_status(g["used_frac"], streak >= lim)
                continue
            elif k == "size":
                biggest = max([float(p.get("size_usd") or 0) for p in opens] or [0.0])
                val = biggest / eqv if eqv > 0 else None
            if k == "size":
                g["current_pct"] = val * 100 if val is not None else None
                lim = g.get("limit_pct")
                g["used_frac"] = (g["current_pct"] / abs(lim)) if val is not None and lim else None
                g["status"] = "TRIPPED" if val is not None and lim and g["current_pct"] > lim + 1e-9 else "OK"
            else:
                g["current_pct"] = val * 100 if val is not None else None
                lim = g.get("limit_pct")
                g["used_frac"] = (max(0.0, -val) / (abs(lim) / 100.0)) if val is not None and lim else None
                tripped = val is not None and lim is not None and val * 100 <= -abs(lim)
                g["status"] = _gb49_status(g["used_frac"], tripped)
        # Keep the actual safety locks and the actual desk mode unchanged.
        G["tripped"] = [g["label"] for g in G.get("gauges") or [] if g.get("status") == "TRIPPED"]
        if st.get("kill_switch"):
            G["tripped"].append("Kill switch")
        G["overall"] = "LIMIT HIT" if G["tripped"] else (
            "GUARDRAILS ARMED" if G.get("risk_integrity_ok") else "RISK CHECK FAILED")
        G["view_mode"] = "LIVE"
    return c


def gb96_live_equity(conn, st, wallet):
    """GB-96: total real-money equity = Hyperliquid + Polymarket cash + open Polymarket positions."""
    hl = st.get("live_equity_usd")
    hl_used = (str(st.get("mode") or "").upper() == "LIVE" or bool(st.get("live_armed_at")))
    if not hl_used:
        try:
            hl_used = conn.execute("SELECT 1 FROM main.positions WHERE UPPER(COALESCE(mode,'PAPER'))='LIVE'"
                                   " AND sleeve!='PREDICTION' LIMIT 1").fetchone() is not None
        except sqlite3.Error:
            hl_used = False
    poly_value = 0.0
    try:
        for p in rows(conn, "SELECT * FROM main.positions WHERE UPPER(COALESCE(mode,'PAPER'))='LIVE'"
                            " AND sleeve='PREDICTION' AND status='OPEN'"):
            frac = p.get("remaining_frac")
            frac = 1.0 if frac is None else float(frac)
            entry = float(p.get("entry_price") or 0)
            last = p.get("last_price")
            px = float(last) if last is not None else entry
            if entry > 0:
                poly_value += float(p.get("size_usd") or 0) * frac * px / entry
    except sqlite3.Error:
        pass
    parts = {}
    if hl_used and hl is not None:
        parts["hyperliquid"] = float(hl)
    if wallet is not None:
        parts["polymarket"] = float(wallet) + poly_value
    if not parts:
        return None, "LIVE equity unavailable", parts
    if "hyperliquid" in parts and "polymarket" in parts:
        label = "LIVE equity (Hyperliquid + Polymarket)"
    elif "hyperliquid" in parts:
        label = "LIVE Hyperliquid equity (Polymarket balance unavailable)"
    elif hl_used:
        label = "LIVE Polymarket equity (Hyperliquid balance unavailable)"
    else:
        label = "LIVE pUSD wallet"
    return round(sum(parts.values()), 6), label, parts


class _MainSignalConnection:
    """Read shared market-analysis signals from the unscoped tables."""
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, args=()):
        sql = re.sub(r"\bFROM (queue_messages|decisions)\b", r"FROM main.\1", sql)
        return self.conn.execute(sql, args)


_SHARED_SIGNAL_AGENTS = ("HOUND", "VAULT", "SHADOW", "ECHO", "BRAIN", "CHIEF", "CASHOUT")


def gb98c_swarm(conn, mode):
    swarm = swarm_snapshot(conn)
    latest = swarm.get("latest") or {}
    for item in latest.values():
        item["mode"] = mode
    shared = swarm_snapshot(_MainSignalConnection(conn))
    sl = shared.get("latest") or {}
    for sender in _SHARED_SIGNAL_AGENTS:
        item = sl.get(sender)
        if item is not None:
            item = dict(item, mode="SYSTEM", shared=True)
            latest[sender] = item
    swarm["latest"] = latest

    # One vote tally is computed by BRAIN and used by both ledgers.
    common = None
    if table_exists(conn, "decisions"):
        for d in rows(conn, "SELECT id, created_at, sleeve, symbol, action, reason FROM main.decisions"
                            " WHERE sleeve='PERPS' AND instr(COALESCE(reason,''),'HOUND=')>0"
                            " ORDER BY id DESC LIMIT 60"):
            votes = dict(_VOTE_RE.findall(d["reason"] or ""))
            if votes:
                reason = re.sub(r"^\[(?:LIVE|PAPER)\]\s+", "", d["reason"] or "")
                m = re.match(r"\s*(?:SKIP:\s*)?(LONG|SHORT) majority", reason)
                side = m.group(1) if m else None
                if side is None:
                    m2 = re.match(r"\s*(LONG|SHORT) majority", reason)
                    side = m2.group(1) if m2 else None
                L = sum(v == "LONG" for v in votes.values())
                S = sum(v == "SHORT" for v in votes.values())
                if side is None:
                    m3 = re.search(r"\b(LONG|SHORT) majority\b", reason)
                    side = m3.group(1) if m3 else None
                common = {"id": d["id"], "at": d["created_at"], "sleeve": d["sleeve"], "symbol": d["symbol"],
                          "action": d["action"], "votes": votes, "long": L, "short": S,
                          "abstain": sum(v == "ABSTAIN" for v in votes.values()), "side": side,
                          "reason": reason[:400], "mode": mode, "shared": True}
                break
    swarm["brain"] = common
    # Last decision: show the most recent one among this ledger and shared analysis.
    last = swarm.get("brain_last_decision")
    candidates = [dict(last, mode=mode)] if isinstance(last, dict) else []
    if table_exists(conn, "decisions"):
        d = conn.execute("SELECT id, created_at, sleeve, symbol, action, reason FROM main.decisions"
                         " WHERE sleeve='PERPS' AND action='SKIP'"
                         " AND instr(COALESCE(reason,''),'[LIVE]')=0"
                         " AND instr(COALESCE(reason,''),'[PAPER]')=0"
                         " AND instr(COALESCE(reason,''),'HOUND=')>0"
                         " ORDER BY id DESC LIMIT 1").fetchone()
        if d is not None and (not candidates or d["id"] > candidates[0]["id"]):
            candidates = [dict(d, mode="SYSTEM", shared=True)]
            candidates[0]["reason"] = (candidates[0]["reason"] or "")[:300]
    swarm["brain_last_decision"] = max(candidates, key=lambda x: x["id"]) if candidates else None
    if swarm["brain_last_decision"] is not None:
        swarm["brain_last_decision"]["reason"] = (swarm["brain_last_decision"].get("reason") or "")[:300]
    return swarm


def _gb98c_agent_details(conn, base, mode, swarm):
    agents = []
    sc = None
    try:
        if table_exists(conn, "prediction_scan"):
            r = conn.execute("SELECT * FROM main.prediction_scan WHERE id=1").fetchone()
            sc = dict(r) if r is not None else None
    except Exception:
        sc = None
    for original in base.get("heartbeats") or []:
        a = dict(original)
        name = a.get("agent")
        detail = str(a.get("detail") or "")
        if name in _SHARED_SIGNAL_AGENTS:
            item = (swarm.get("latest") or {}).get(name)
            if detail:
                a["detail"] = "Shared · " + detail
            elif name == "BRAIN" and swarm.get("brain"):
                br = swarm["brain"]
                a["detail"] = "Shared · %s votes L%d/S%d" % (br.get("symbol") or "", br["long"], br["short"])
            elif item:
                a["detail"] = "Shared · %s" % (item.get("topic") or "signal")
            else:
                a["detail"] = "Shared · %s" % str(a.get("status") or "unknown")
        elif name == "PREDICT" and sc is not None:
            a["detail"] = ("%s · Polymarket 15m/1h/4h: scanned %d, passed %d, edges %d · last scan %s%s"
                           % (mode, int(sc.get("fetched") or 0), int(sc.get("passed") or 0),
                              int(sc.get("candidates") or 0), str(sc.get("scanned_at") or "")[11:19],
                              " · waiting for an eligible trade" if not sc.get("candidates") else ""))
        elif name == "ALARM":
            n = conn.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN'").fetchone()[0]
            a["detail"] = "%s · watching %d open" % (mode, n)
        else:
            item = (swarm.get("latest") or {}).get(name)
            if item:
                pl = item.get("payload") or {}
                a["detail"] = "%s · %s %s" % (mode, item.get("topic") or "signal", pl.get("symbol") or "")
                a["detail"] = a["detail"].strip()
            else:
                a["detail"] = "%s · no %s execution recorded" % (mode, mode)
        agents.append(a)
    return agents


def gb90_ledger_view(conn, base, mode):
    """Complete dashboard data for exactly one ledger."""
    import quant_telemetry
    gb90_scope(conn, mode)
    try:
        now = base.get("server_epoch") or time.time()
        today = base.get("today") or db.now_local().strftime("%Y-%m-%d")
        st = base.get("desk_state") or {}
        ex = db.excluded_bug_clause(conn)
        all_pos = rows(conn, "SELECT * FROM positions" + (" WHERE 1=1" + ex))
        for p in all_pos:
            p["mode"] = mode
        opens = [dict(p) for p in (base.get("positions") or []) if gb90_mode(p.get("mode")) == mode]
        try:
            gb64_attach_alignment(conn, opens, now)
        except Exception:
            pass
        closed = [p for p in all_pos if p.get("status") == "CLOSED"]
        closed.sort(key=lambda p: (str(p.get("closed_at") or ""), p.get("id") or 0), reverse=True)
        recent_closed = _gb90_tag_positions(conn, [dict(p) for p in closed[:30]])

        def sleeve_stats(lst):
            cl = [p for p in lst if p.get("status") == "CLOSED"]
            op = [p for p in lst if p.get("status") == "OPEN"]
            wins = sum(1 for p in cl if float(p.get("pnl_usd") or 0) > 0)
            exposure = 0.0
            unreal = 0.0
            for p in op:
                frac = p.get("remaining_frac")
                exposure += float(p.get("size_usd") or 0) * float(1.0 if frac is None else frac)
                u = unrealized(p)
                unreal += float(u or 0.0)
            return {"closed": len(cl), "wins": wins, "losses": len(cl) - wins,
                    "win_rate": (wins / len(cl) * 100.0) if cl else None,
                    "realized_pnl_usd": round(sum(float(p.get("pnl_usd") or 0) for p in cl), 6),
                    "open": len(op), "open_exposure_usd": round(exposure, 6),
                    "unrealized_pnl_usd": round(unreal, 6),
                    "fees_usd": round(sum(float(p.get("fees_usd") or 0) for p in lst), 6)}

        summary = sleeve_stats(all_pos)
        summary["mode"] = mode
        summary["label"] = "LIVE (REAL MONEY)" if mode == "LIVE" else "PAPER (SIMULATED)"
        summary["perps"] = sleeve_stats([p for p in all_pos if p.get("sleeve") != "PREDICTION"])
        summary["poly"] = sleeve_stats([p for p in all_pos if p.get("sleeve") == "PREDICTION"])
        today_closed = [p for p in closed if str(p.get("closed_at") or "")[:10] == today]
        summary["today_n"] = len(today_closed)
        summary["today_wins"] = sum(1 for p in today_closed if float(p.get("pnl_usd") or 0) > 0)
        summary["today_pnl_usd"] = round(sum(float(p.get("pnl_usd") or 0) for p in today_closed), 6)
        streak = 0
        for p in closed:
            if float(p.get("pnl_usd") or 0) < 0:
                streak += 1
            else:
                break
        summary["consecutive_losses"] = streak
        trade_count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] if table_exists(conn, "trades") else 0
        summary["trade_count"] = trade_count
        summary["position_count"] = len(all_pos)
        summary["empty"] = not all_pos and not trade_count

        if mode == "LIVE":
            wallet = (base.get("poly_live_ledger") or {}).get("wallet_pusd")
            live_eq, live_label, live_parts = gb96_live_equity(conn, st, wallet)
            summary["equity_usd"] = live_eq
            summary["equity_label"] = live_label
            summary["equity_by_venue"] = live_parts
            summary["pnl_usd"] = summary["realized_pnl_usd"]
            curve = gb90_live_curve(conn)
            dd, _ = _gb90_curve_stats(curve)
            summary["max_drawdown_usd"] = dd
            summary["max_drawdown_pct"] = round(dd / float(live_eq) * 100.0, 4) if live_eq else 0.0
        else:
            summary["equity_usd"] = st.get("equity_usd")
            summary["equity_label"] = "PAPER equity"
            summary["pnl_usd"] = base.get("paper_trading_pnl_usd")
            curve = [dict(p, mode="PAPER") for p in (base.get("equity_curve") or [])]
            dd, pct = _gb90_curve_stats(curve)
            summary["max_drawdown_usd"] = dd
            summary["max_drawdown_pct"] = pct

        decisions = rows(conn, "SELECT * FROM decisions ORDER BY id DESC LIMIT 40")
        queue = rows(conn, "SELECT id, created_at, sender, topic, sleeve, payload_json, processed, mode"
                           " FROM queue_messages ORDER BY id DESC LIMIT 40") if table_exists(conn, "queue_messages") else []
        for q in queue:
            pj = q.get("payload_json") or ""
            q["payload_preview"] = pj if len(pj) <= 160 else pj[:157] + "..."
            q.pop("payload_json", None)
        events = rows(conn, "SELECT * FROM events ORDER BY id DESC LIMIT 30") if table_exists(conn, "events") else []
        lessons = rows(conn, "SELECT * FROM lessons ORDER BY id DESC") if table_exists(conn, "lessons") else []
        orders = rows(conn, "SELECT * FROM orders WHERE status='OPEN' ORDER BY id DESC") if table_exists(conn, "orders") else []
        recent_orders = rows(conn, "SELECT * FROM orders ORDER BY id DESC LIMIT 30") if table_exists(conn, "orders") else []

        poly_orders = []
        if table_exists(conn, "prediction_poly_orders"):
            for o in rows(conn, "SELECT * FROM prediction_poly_orders ORDER BY id DESC LIMIT 40"):
                poly_orders.append({
                    "id": o.get("id"), "mode": mode, "created_at": o.get("created_at"),
                    "sleeve": "PREDICTION", "symbol": "poly-%s-%s-%s" % (
                        str(o.get("coin") or "").upper(), str(o.get("timeframe") or "").upper(),
                        str(o.get("direction") or "").upper()),
                    "side": "BUY", "limit_price": o.get("limit_px"), "size_usd": o.get("size_usd"),
                    "status": o.get("status"), "note": o.get("note"), "question": o.get("question"),
                    "live_order_id": o.get("live_order_id")})
        fills = quant_telemetry.poly_clob_fill_summary(conn)
        alo = quant_telemetry.alo_fill_summary(conn)
        fill_summary = {k: fills.get(k) for k in ("total_orders", "filled", "expired", "canceled_other",
                                                  "pending", "fill_rate_pct")}
        fill_summary["mode"] = mode

        counts = {"trades_today": 0, "skips_today": 0, "exits_today": 0, "decisions_total": 0,
                  "queue_total": 0, "closed_positions_total": len(closed)}
        for r in conn.execute("SELECT action, COUNT(*) AS n FROM decisions WHERE substr(created_at,1,10)=? GROUP BY action",
                              (today,)):
            key = {"TRADE": "trades_today", "SKIP": "skips_today", "EXIT": "exits_today"}.get(r["action"])
            if key:
                counts[key] = r["n"]
        counts["decisions_total"] = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
        if table_exists(conn, "queue_messages"):
            counts["queue_total"] = conn.execute("SELECT COUNT(*) FROM queue_messages").fetchone()[0]

        swarm = gb98c_swarm(conn, mode)
        agents = _gb98c_agent_details(conn, base, mode, swarm)

        approvals = []
        for a in base.get("pending_approvals") or []:
            am = quant_telemetry.explicit_ledger_mode(a) or quant_telemetry.explicit_ledger_mode(a.get("payload_json")) or "LIVE"
            if am == mode:
                approvals.append(dict(a, mode=mode))

        base_slots = base.get("slots") or {}
        perps_open = sum(1 for p in opens if p.get("sleeve") != "PREDICTION")
        poly_open = sum(1 for p in opens if p.get("sleeve") == "PREDICTION")
        slots = dict(base_slots)
        slots.update(perps_open=perps_open, poly_open=poly_open,
                     label="Perps %d/%s · Poly %d/%s" % (perps_open, slots.get("perps_max"),
                                                        poly_open, slots.get("poly_max")))
        closed_stats = {"n": summary["closed"], "wins": summary["wins"], "losses": summary["losses"],
                        "realized": summary["realized_pnl_usd"], "today_n": summary["today_n"],
                        "today_wins": summary["today_wins"]}
        poly = poly_arena_snapshot(conn)
        poly.pop("intel", None)  # shared public market data; frontend restores it from the base state
        poly["mode"] = mode
        poly["orders"] = poly_orders
        poly["fills"] = fill_summary

        v = {
            "ledger_mode": mode, "summary": summary,
            "positions": opens, "closed_positions": recent_closed,
            "trades": _gb90_trades(conn, mode), "poly_closed": poly.get("closed") or [],
            "decisions": _gb90_tag_list(decisions, mode), "queue": _gb90_tag_list(queue, mode),
            "events": _gb90_tag_list(events, mode), "lessons": _gb90_tag_list(lessons, mode),
            "orders": _gb90_tag_list(orders, mode), "orders_recent": _gb90_tag_list(recent_orders, mode),
            "poly_orders": poly_orders, "pending_approvals": approvals,
            "counts": counts, "closed_stats": closed_stats, "equity_curve": curve,
            "slots": slots, "poly_arena": poly, "swarm": swarm, "heartbeats": agents,
            "fills": {"poly": fill_summary,
                      "perps": {k: alo.get(k) for k in ("attempts", "filled", "unfilled", "fill_rate_pct")}},
        }

        # The morning research brief is shared market research, used by both ledgers.
        # Keep explicitly mode-specific briefs in their own ledger.
        for key in ("research_brief", "nightly_brief"):
            b = base.get(key)
            if isinstance(b, dict):
                bm = quant_telemetry.explicit_ledger_mode(b)
                v[key] = dict(b, mode=bm) if bm == mode else (
                    dict(b, mode=mode, shared=True) if bm is None else None)
            else:
                v[key] = None

        if mode == "PAPER":
            for key in ("prediction", "scorecard", "scorecard_all", "scorecard_since_reset",
                        "cockpit49", "weekly_pnl", "paper_nights", "paper_faucet_total_usd",
                        "paper_trading_pnl_usd", "excluded_bug_losses", "header_tickers"):
                v[key] = base.get(key)
            v["weekly_pnl"] = db.weekly_realized_pnl_pct(conn, mode="PAPER")
            v["gb50"] = {
                "scorecard": (base.get("gb50") or {}).get("scorecard"),
                "heartbeats": gb50_heartbeats(conn, agents, now),
            }
            if (base.get("gb50") or {}).get("error"):
                v["gb50"]["error"] = base["gb50"]["error"]
        else:
            cutoff = now - 7 * 86400
            weekly_rows = []
            for p in closed:
                ep = _gb50_epoch(p.get("closed_at"))
                if ep is not None and ep >= cutoff:
                    weekly_rows.append(p)
            wp = sum(float(p.get("pnl_usd") or 0) for p in weekly_rows)
            eq = float(summary.get("equity_usd") or 0)
            weekly = {"pnl_usd": round(wp, 4), "pnl_pct": round(wp / eq, 6) if eq > 0 else 0.0,
                      "equity_usd": eq, "closed_count": len(weekly_rows), "window_mode": "LIVE"}
            active = scorecard.compute(conn, include=scorecard.is_active_strategy)
            full = scorecard.compute(conn)
            since = scorecard.compute_scorecard(conn, mode="since_reset")
            live_st = dict(st)
            live_st.update(equity_usd=summary.get("equity_usd"), day_start_equity=None,
                           paper_faucet_total_usd=0.0, consecutive_losses=streak)
            v.update(
                desk_state=live_st,
                prediction=prediction_snapshot(conn),
                scorecard=active, scorecard_all=full, scorecard_since_reset=since,
                weekly_pnl=weekly, paper_nights=[], paper_faucet_total_usd=0.0,
                paper_trading_pnl_usd=None,
                excluded_bug_losses=db.excluded_bug_summary(conn),
                cockpit49=_gb90_live_cockpit(base, conn, st, opens, summary, weekly, now),
                gb50={"scorecard": gb50_scorecard(conn, today),
                      "heartbeats": gb50_heartbeats(conn, agents, now)},
            )
            h = dict(base.get("header_tickers") or {})
            h["soak"] = None
            v["header_tickers"] = h
            # pnl adjustments are PAPER-only; excluded_bug_summary still reads that adjustment total.
            if isinstance(v.get("excluded_bug_losses"), dict):
                v["excluded_bug_losses"] = dict(v["excluded_bug_losses"], equity_adjustment_usd=0.0)

        hb = (v.get("gb50") or {}).get("heartbeats") or {}
        for key in ("active_cooldowns", "poly_cooldowns", "recent_cooldowns", "lessons"):
            if isinstance(hb.get(key), list):
                hb[key] = [dict(x, mode=mode) for x in hb[key]]
        return v
    finally:
        quant_telemetry.unscope_connection(conn)


def build_state():
    base = _build_state_base()
    views = {}
    conn = ro_connect()
    try:
        for mode in ("PAPER", "LIVE"):
            try:
                views[mode] = gb90_ledger_view(conn, base, mode)
            except Exception as e:
                import traceback
                traceback.print_exc()
                views[mode] = {"ledger_mode": mode, "error": type(e).__name__}
    finally:
        conn.close()
    base["ledger_views"] = views
    conn = ro_connect()
    try:
        base["poly_runtime_mode"] = gb91_poly_state(conn)
    except Exception as e:
        base["poly_runtime_mode"] = {"poly_mode": "PAPER", "armed": False,
                                     "blockers": ["Polymarket state unavailable (%s)" % type(e).__name__]}
    finally:
        conn.close()
    return base


def gb90_state_for_mode(base, mode):
    """Project /api/state onto one ledger while preserving actual desk safety controls."""
    if mode == "ALL":
        return base
    v = (base.get("ledger_views") or {}).get(mode)
    if not v or v.get("error"):
        return {"ledger_mode": mode, "error": (v or {}).get("error") or "unavailable"}
    out = dict(base)
    out.update(v)
    out["ledger_mode"] = mode
    out["desk_state"] = base.get("desk_state")  # actual runtime controls; display equity is in summary
    out.pop("ledger_views", None)
    out["mode_views"] = {}
    poly = dict(v.get("poly_arena") or {})
    poly["intel"] = (base.get("poly_arena") or {}).get("intel")
    out["poly_arena"] = poly
    if mode == "LIVE":
        out["quant_telemetry"] = None
    return out


def do_kill():
    conn = db.connect()
    try:
        res = killswitch.trigger(conn, "KILL button from Dashboard UI")
    finally:
        conn.close()
    return {"ok": True, "elapsed_ms": res["elapsed_ms"], "closed": res["closed"],
            "cancelled": res["cancelled"], "within_deadline": res["within_deadline"]}


def do_restart():
    conn = db.connect()
    try:
        st = db.state(conn)
        if not st["kill_switch"]:
            return {"ok": False, "message": "Desk is not killed; nothing to restart."}
        # Same reset CHIEF does for the owner's 'restart' on Telegram. Never changes mode.
        conn.execute("UPDATE desk_state SET kill_switch=0, kill_reason=NULL, killed_at=NULL,"
                     " day_start_equity=equity_usd, updated_at=? WHERE id=1", (db.ts(),))
        db.event(conn, "RESTART", "owner clicked restart in Dashboard UI")
        mode = st["mode"]
    finally:
        conn.close()
    return {"ok": True, "message": "Desk restarted in %s mode." % mode}


def _valid_live_phrases(budget):
    vals = {
        "GO LIVE MAX $%g" % budget,
        "GO LIVE MAX $%.2f" % budget,
    }
    if abs(budget - round(budget)) < 1e-9:
        vals.add("GO LIVE MAX $%d" % int(round(budget)))
    return {v.upper() for v in vals}


# ---------------------------------------------------------------- GB-80: read-only Polymarket LIVE readiness (display only)
try:
    import poly_live_exec  # noqa: E402
except Exception:  # pragma: no cover - dashboard must still start
    poly_live_exec = None

POLY_RD_NOTE = ("Polymarket LIVE has its own independent gate (POLYMARKET_LIVE_ENABLED, prediction_poly.PAPER_ONLY, "
                "POLYMARKET_LIVE_MAX_USD budget, wallet key, geoblock, kill switch, CLOB V2 SDK). It does not depend on "
                "the desk PAPER\u2192LIVE switch, and Hyperliquid Perps stays PAPER unless the desk switch itself is changed.")
POLY_RD_TTL = 15.0  # seconds; snapshot reused between /api/state polls
_poly_rd_lock = threading.Lock()
_poly_rd = {"at": 0.0, "payload": None, "busy": False, "geo": None, "geo_at": 0.0}


def _poly_rd_fallback(reason):
    return {
        "ready": False,
        "status": "LOCKED IN PAPER",
        "checks": [{"id": "poly_readiness", "label": "Polymarket readiness", "ok": False,
                    "detail": "Unavailable (%s)" % reason, "severity": "warn"}],
        "blockers": ["Polymarket readiness unavailable (%s)" % reason],
        "note": POLY_RD_NOTE,
        "read_only": True,
    }


def _poly_rd_build(rd, geo):
    """Shape poly_live_exec.live_readiness() output into display checks. Never includes secret values."""
    blockers = [str(b) for b in (rd.get("blockers") or [])]
    checks = []
    wallet_ok = bool(rd.get("wallet_configured"))
    checks.append({"id": "poly_wallet", "label": "Polymarket Wallet Key", "ok": wallet_ok,
                   "detail": "POLYMARKET_PRIVATE_KEY configured" if wallet_ok else "POLYMARKET_PRIVATE_KEY not set (no Polymarket wallet connected)",
                   "severity": "ok" if wallet_ok else "err"})
    sdk_ok = bool(rd.get("sdk_installed"))
    sdk_ver = str(rd.get("sdk_version") or "unknown")
    checks.append({"id": "poly_sdk", "label": "Polymarket CLOB SDK", "ok": sdk_ok,
                   "detail": ("Polymarket CLOB SDK installed (%s%s)" % ("" if sdk_ver.startswith("v2") else "v", sdk_ver)) if sdk_ok else ("py-clob-client %s" % sdk_ver),
                   "severity": "ok" if sdk_ok else "err"})
    if geo is None:
        checks.append({"id": "poly_geoblock", "label": "Polymarket Geoblock", "ok": False,
                       "detail": "Checking Polymarket geoblock in the background\u2026", "severity": "warn"})
        geo_clear = False
    else:
        where = "%s/%s" % (geo.get("country") or "?", geo.get("region") or "?")
        if not geo.get("ok"):
            checks.append({"id": "poly_geoblock", "label": "Polymarket Geoblock", "ok": False,
                           "detail": "Geoblock check error (%s) \u2014 treated as blocked" % (geo.get("error") or "unknown"),
                           "severity": "warn"})
            geo_clear = False
        elif geo.get("blocked"):
            checks.append({"id": "poly_geoblock", "label": "Polymarket Geoblock", "ok": False,
                           "detail": "Blocked in %s" % where, "severity": "err"})
            geo_clear = False
        else:
            checks.append({"id": "poly_geoblock", "label": "Polymarket Geoblock", "ok": True,
                           "detail": "Clear (%s)" % where, "severity": "ok"})
            geo_clear = True
    env_locked = any("POLYMARKET_LIVE_ENABLED" in b for b in blockers)
    checks.append({"id": "poly_env_lock", "label": "POLYMARKET_LIVE_ENABLED env lock", "ok": not env_locked,
                   "detail": "Locked / off (POLYMARKET_LIVE_ENABLED is not '1')" if env_locked else "POLYMARKET_LIVE_ENABLED=1",
                   "severity": "warn" if env_locked else "ok"})
    paper_only = bool(rd.get("poly_paper_only", True))
    checks.append({"id": "poly_paper_only", "label": "prediction_poly.PAPER_ONLY code lock", "ok": not paper_only,
                   "detail": "Locked (PAPER_ONLY=True \u2014 Polymarket simulated)" if paper_only else "PAPER_ONLY=False",
                   "severity": "warn" if paper_only else "ok"})
    if "poly_live_max_usd" in rd:
        budget = float(rd.get("poly_live_max_usd") or 0.0)
        bet = float(rd.get("poly_live_max_bet_usd") or 0.0)
        checks.append({"id": "poly_live_budget", "label": "POLYMARKET_LIVE_MAX_USD budget cap",
                       "ok": budget > 0.0,
                       "detail": ("$%.2f total open live exposure cap (per-bet cap $%.2f)" % (budget, bet)) if budget > 0.0
                       else "Locked ($0.00 \u2014 Polymarket LIVE budget not set)",
                       "severity": "ok" if budget > 0.0 else "warn"})
    cc = rd.get("contract_compat")
    if isinstance(cc, dict):
        cc_ok = bool(cc.get("compatible"))
        checks.append({"id": "poly_clob_sdk_compat", "label": "CLOB V2 order signing (SDK contracts)", "ok": cc_ok,
                       "detail": ("Compatible: " if cc_ok else "Not compatible: ") + str(cc.get("reason") or ""),
                       "severity": "ok" if cc_ok else "warn"})
    perps_mode = str(rd.get("perps_mode") or rd.get("mode") or "PAPER").upper()
    checks.append({"id": "poly_perps_isolation", "label": "Hyperliquid Perps mode (independent)", "ok": True,
                   "detail": "Perps desk mode is %s \u00b7 Polymarket LIVE gate ignores it%s" % (
                       perps_mode, " \u00b7 Perps stays PAPER" if perps_mode == "PAPER" else ""),
                   "severity": "ok"})
    ks = bool(rd.get("kill_switch"))
    checks.append({"id": "poly_kill_switch", "label": "Kill Switch", "ok": not ks,
                   "detail": "ACTIVE \u2014 desk halted" if ks else "Clear",
                   "severity": "err" if ks else "ok"})
    ready = bool(rd.get("ready")) and geo_clear and not blockers
    return {
        "ready": ready,
        "status": "READY" if ready else "LOCKED IN PAPER",
        "checks": checks,
        "blockers": blockers,
        "note": POLY_RD_NOTE,
        "mode": rd.get("mode"),
        "read_only": True,
        "checked_at": db.ts(),
    }


def _poly_rd_refresh():
    """Background worker: runs the (possibly networked) geoblock check off the /api/state path."""
    try:
        conn = ro_connect()
        try:
            rd = poly_live_exec.live_readiness(conn, check_geo=True)
        finally:
            conn.close()
        geo = rd.get("geoblock") or {}
        if geo.get("skipped"):
            geo = None
        payload = _poly_rd_build(rd, geo)
        with _poly_rd_lock:
            _poly_rd["payload"] = payload
            _poly_rd["at"] = time.monotonic()
            if geo is not None:
                _poly_rd["geo"] = geo
                _poly_rd["geo_at"] = time.monotonic()
    except Exception as e:
        with _poly_rd_lock:
            if _poly_rd["payload"] is None:
                _poly_rd["payload"] = _poly_rd_fallback(type(e).__name__)
                _poly_rd["at"] = time.monotonic()
    finally:
        with _poly_rd_lock:
            _poly_rd["busy"] = False


def poly_live_readiness_snapshot():
    """GB-80: read-only Polymarket LIVE readiness for the mode modal. Never blocks on network, never raises."""
    if poly_live_exec is None:
        return _poly_rd_fallback("poly_live_exec not importable")
    now = time.monotonic()
    with _poly_rd_lock:
        cached = _poly_rd["payload"]
        if cached is not None and (now - _poly_rd["at"]) < POLY_RD_TTL:
            return cached
        start = not _poly_rd["busy"]
        if start:
            _poly_rd["busy"] = True
        geo = _poly_rd["geo"]
    if start:
        try:
            threading.Thread(target=_poly_rd_refresh, name="gb80-poly-readiness", daemon=True).start()
        except Exception:
            with _poly_rd_lock:
                _poly_rd["busy"] = False
    if cached is not None:
        return cached  # stale but complete; background refresh will replace it
    try:
        conn = ro_connect()
        try:
            rd = poly_live_exec.live_readiness(conn, check_geo=False)  # local checks only, no network
        finally:
            conn.close()
        return _poly_rd_build(rd, geo)
    except Exception as e:
        return _poly_rd_fallback(type(e).__name__)



def do_set_mode(body):
    target = str((body or {}).get("target_mode") or "").strip().upper()
    if target not in ("PAPER", "LIVE"):
        return 400, {"ok": False, "error": "target_mode must be PAPER or LIVE", "blockers": ["Invalid target_mode"]}
    conn = db.connect()
    try:
        if target == "PAPER":
            res = db.set_runtime_mode(conn, "PAPER", 0.0, "dashboard")
            return 200, {
                "ok": True,
                "mode": res["mode"],
                "live_max_usd": res["live_max_usd"],
                "message": "Switched to PAPER mode (LIVE budget reset to $0).",
            }
        # target == "LIVE": enforce every hard readiness gate server-side
        blockers = []
        try:
            budget = float((body or {}).get("live_max_usd") or 0.0)
        except Exception:
            budget = 0.0
        if budget <= 0.0:
            blockers.append("Max Live Budget must be greater than $0")

        conf = " ".join(str((body or {}).get("confirmation") or "").strip().split()).upper()
        if budget > 0.0 and conf not in _valid_live_phrases(budget):
            expected = ("GO LIVE MAX $%d" % int(round(budget))) if abs(budget - round(budget)) < 1e-9 else ("GO LIVE MAX $%.2f" % budget)
            blockers.append("Confirmation text must match exactly: %s" % expected)

        st = db.state(conn)
        if st["kill_switch"]:
            blockers.append("Kill switch is ACTIVE — restart the desk before arming LIVE")

        rd = db.get_live_readiness(conn)
        if not rd:
            blockers.append("Live readiness snapshot not available yet (wait ~60s for desk check)")
        else:
            age_s = time.time() - float(rd.get("checked_epoch") or 0.0)
            if age_s > 300.0:
                blockers.append("Live readiness snapshot is stale (%.0fs old)" % age_s)
            for chk in (rd.get("checks") or []):
                if chk.get("hard") and chk.get("id") != "live_budget" and not chk.get("ok"):
                    blockers.append("%s: %s" % (chk.get("label") or chk.get("id"), chk.get("detail") or "failed"))
            acct = rd.get("account_summary") or {}
            if not acct.get("ok") or float(acct.get("total_equity_usd") or 0.0) < 10.0:
                msg = "Live Hyperliquid balance is $%.2f (need >= $10.00)" % float(acct.get("total_equity_usd") or 0.0)
                if not any("balance" in b.lower() or "equity" in b.lower() for b in blockers):
                    blockers.append(msg)

        if blockers:
            db.event(conn, "MODE_CHANGE_BLOCKED", "LIVE ($%.2f) blocked: %s" % (budget, "; ".join(blockers)[:300]))
            return 400, {
                "ok": False,
                "error": "Cannot switch to LIVE: " + "; ".join(blockers),
                "blockers": blockers,
                "mode": st["mode"],
                "live_max_usd": st["live_max_usd"],
            }

        live_level = str(body.get("live_level") or "L1").strip().upper()
        if live_level not in ("L1", "L2"):
            return 400, {"ok": False, "error": "Invalid live_level (must be L1 or L2)"}
        res = db.set_runtime_mode(conn, "LIVE", budget, "dashboard", live_level=live_level)
        return 200, {
            "ok": True,
            "mode": res["mode"],
            "live_max_usd": res["live_max_usd"],
            "message": "LIVE mode armed (max budget $%.2f)." % budget,
        }
    finally:
        conn.close()


# ------------------------------------------------------------------ GB-91 independent sleeve mode controls
import math as _gb91_math
import secrets as _gb91_secrets

_gb91_lock = threading.RLock()
_gb91_tokens = {}
GB91_TOKEN_TTL = 120.0


def _gb91_err(msg, code=400, blockers=None):
    return code, {"ok": False, "error": msg, "blockers": list(blockers or [msg])}


def _gb91_num(v):
    if isinstance(v, bool) or v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not _gb91_math.isfinite(x):
        return None
    return x


def _gb91_phrase(cap):
    return "go live, max $" + ("%.2f" % cap).rstrip("0").rstrip(".")


def _gb91_phrase_ok(text, cap):
    t = str(text or "").strip().lower()
    allowed = {_gb91_phrase(cap), "go live, max $%.2f" % cap}
    if cap.is_integer():
        allowed.add("go live, max $%d" % int(cap))
    return t in allowed


def _gb91_parse(body, default_sleeve=None):
    if not isinstance(body, dict):
        return None, "Invalid request body"
    sleeve = str(body.get("sleeve") or default_sleeve or "").strip().upper()
    if sleeve not in ("PERPS", "POLYMARKET"):
        return None, "sleeve must be PERPS or POLYMARKET"
    target = str(body.get("target_mode") or "").strip().upper()
    if target not in ("PAPER", "LIVE"):
        return None, "target_mode must be PAPER or LIVE"
    req = {"sleeve": sleeve, "target": target, "cap": 0.0, "bet": 0.0, "level": "L1"}
    if target == "PAPER":
        return req, None
    raw = body.get("poly_live_max_usd", body.get("live_max_usd")) if sleeve == "POLYMARKET" else body.get("live_max_usd")
    cap = _gb91_num(raw)
    if cap is None or cap <= 0 or cap > 1000000:
        return None, "Max Live Budget must be a finite amount greater than $0"
    if abs(cap - round(cap, 2)) > 1e-8:
        return None, "Max Live Budget can have at most 2 decimal places"
    req["cap"] = round(cap, 2)
    if sleeve == "POLYMARKET":
        rawbet = body.get("poly_live_max_bet_usd")
        if rawbet is None or rawbet == "":
            bet = round(min(10.0, cap / 3.0), 2)
        else:
            bet = _gb91_num(rawbet)
        if bet is None or bet <= 0:
            return None, "Per-bet cap must be a finite amount greater than $0"
        if bet > cap:
            return None, "Per-bet cap cannot exceed the total Polymarket cap"
        if bet < 5.0:
            return None, "Per-bet cap must be at least $5.00 (Polymarket minimum executable order)"
        req["bet"] = round(bet, 2)
        if req["bet"] > cap or req["bet"] < 5.0:
            return None, "Invalid per-bet cap"
    else:
        level = str(body.get("live_level") or "L1").strip().upper()
        if level not in ("L1", "L2"):
            return None, "Invalid live_level (must be L1 or L2)"
        req["level"] = level
        if "live_perp_max_margin_usd" in body:
            rawbet = body.get("live_perp_max_margin_usd")
            if rawbet is None or rawbet == "":
                req["bet"] = 0.0  # blank: existing risk.py limit only
            else:
                bet = _gb91_num(rawbet)
                if bet is None or bet <= 0:
                    return None, "Per-position margin cap must be a finite amount greater than $0"
                if abs(bet - round(bet, 2)) > 1e-8:
                    return None, "Per-position margin cap can have at most 2 decimal places"
                limit = round(min(cap, cap * risk.MAX_EQUITY_PER_TRADE), 2)
                if bet > min(cap, cap * risk.MAX_EQUITY_PER_TRADE) + 1e-9:
                    return None, ("Per-position margin cap cannot exceed $%.2f (%.0f%% of the total Hyperliquid cap)"
                                  % (limit, risk.MAX_EQUITY_PER_TRADE * 100))
                req["bet"] = round(bet, 2)
        else:
            conn = db.connect()
            try:
                saved = db.perp_position_cap(conn)
            finally:
                conn.close()
            # Omitted by an older client: preserve the saved cap.
            req["bet"] = float(saved) if saved is not None else 0.0
            req["preserve_perp_cap"] = True
    return req, None


def gb91_prepare_mode(body):
    """First confirmation step: validate the requested change and issue a one-time token."""
    req, err = _gb91_parse(body)
    if err:
        return _gb91_err(err)
    conn = db.connect()
    try:
        st = db.state(conn)
        if req["target"] == "LIVE" and (st is None or st["kill_switch"]):
            return _gb91_err("Kill switch is ACTIVE — cannot arm LIVE")
    finally:
        conn.close()
    now = time.time()
    token = _gb91_secrets.token_urlsafe(24)
    with _gb91_lock:
        for k in [k for k, v in _gb91_tokens.items() if v["expires"] < now]:
            _gb91_tokens.pop(k, None)
        if len(_gb91_tokens) > 100:
            _gb91_tokens.clear()
        _gb91_tokens[token] = dict(req, expires=now + GB91_TOKEN_TTL)
    name = "Polymarket" if req["sleeve"] == "POLYMARKET" else "Hyperliquid Perps"
    return 200, {"ok": True, "confirmation_token": token, "sleeve": req["sleeve"],
                 "target_mode": req["target"], "live_max_usd": req["cap"],
                 "poly_live_max_bet_usd": req["bet"],
                 "live_perp_max_margin_usd": req["bet"] if req["sleeve"] == "PERPS" else None,
                 "required_confirmation": _gb91_phrase(req["cap"]) if req["target"] == "LIVE" else "",
                 "message": "Confirm switching %s to %s." % (name, req["target"])}


def _gb91_consume(body, req):
    token = body.get("confirmation_token")
    if body.get("second_confirmation") is not True or not isinstance(token, str) or not token:
        return "Two confirmations are required: review the change, then confirm it"
    with _gb91_lock:
        saved = _gb91_tokens.pop(token, None)
    if not saved or saved["expires"] < time.time():
        return "Confirmation expired or was already used; start the switch again"
    for k in ("sleeve", "target", "cap", "bet", "level"):
        if saved[k] != req[k]:
            return "The requested settings changed after the first confirmation; start the switch again"
    return None


def gb91_poly_state(conn):
    """Local, non-blocking Polymarket control state for the dashboard."""
    out = {"poly_mode": "PAPER", "poly_live_max_usd": 0.0, "poly_live_max_bet_usd": 0.0,
           "poly_mode_changed_at": None, "poly_mode_changed_by": None,
           "armed": False, "blockers": [], "hard_locks": []}
    if poly_live_exec is None:
        out["blockers"] = ["Polymarket execution module unavailable"]
        return out
    try:
        ple = poly_live_exec
        rd = ple.live_readiness(conn, check_geo=False)
        rt = ple.runtime_poly_state(conn)
        if rt is not None:
            out.update(rt)
        elif rd.get("ready"):
            out.update(poly_mode="LIVE", poly_live_max_usd=rd.get("poly_live_max_usd") or 0.0,
                       poly_live_max_bet_usd=rd.get("poly_live_max_bet_usd") or 0.0)
        out["armed"] = bool(rd.get("ready"))
        out["blockers"] = list(rd.get("blockers") or [])
        out["hard_locks"] = ple.hard_lock_blockers()
    except Exception as e:
        out["armed"] = False
        out["blockers"] = ["Polymarket state unavailable (%s)" % type(e).__name__]
    return out


def do_set_poly_mode(body):
    if not isinstance(body, dict):
        return _gb91_err("Invalid request body")
    body = dict(body)
    if body.get("sleeve") not in (None, "", "POLYMARKET", "polymarket"):
        return _gb91_err("This endpoint only controls Polymarket")
    body["sleeve"] = "POLYMARKET"
    req, err = _gb91_parse(body)
    if err:
        return _gb91_err(err)
    if poly_live_exec is None:
        return _gb91_err("Polymarket execution module unavailable", 503)
    ple = poly_live_exec
    if req["target"] == "LIVE" and not _gb91_phrase_ok(body.get("confirmation"), req["cap"]):
        return _gb91_err("Confirmation text must match exactly: %s" % _gb91_phrase(req["cap"]))
    err = _gb91_consume(body, req)
    if err:
        return _gb91_err(err)
    conn = db.connect()
    try:
        ple.migrate_runtime_state(conn)
        if req["target"] == "PAPER":
            # Persist the stop first, before any network cancellation.
            conn.execute("BEGIN IMMEDIATE")
            try:
                prev = db.get_poly_runtime(conn) or {}
                now = db.ts()
                conn.execute("UPDATE desk_state SET poly_mode='PAPER', poly_live_max_usd=0.0,"
                             " poly_live_max_bet_usd=0.0, poly_mode_changed_at=?, poly_mode_changed_by='dashboard'"
                             " WHERE id=1", (now,))
                db.event(conn, "POLY_MODE_CHANGE", "Polymarket %s ($%.2f) -> PAPER ($0.00) by dashboard%s"
                         % (prev.get("poly_mode", "PAPER"), float(prev.get("poly_live_max_usd") or 0.0),
                            " [LIVE]" if prev.get("poly_mode") == "LIVE" else ""))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            _gb91_invalidate()
            cancel = ple.cancel_resting_live_orders(conn, "Polymarket switched to PAPER")
            msg = "Polymarket switched to PAPER. No new live Polymarket orders will be placed."
            if cancel["cancelled"]:
                msg += " Cancelled %d resting live order(s)." % cancel["cancelled"]
            if cancel["failed"]:
                msg += " %d cancellation(s) failed; the desk will retry." % cancel["failed"]
            return 200, dict(ok=True, sleeve="POLYMARKET", message=msg, cancellations=cancel,
                             **(db.get_poly_runtime(conn) or {}))

        st = db.state(conn)
        if st is None or st["kill_switch"]:
            db.event(conn, "POLY_MODE_CHANGE_BLOCKED", "Polymarket LIVE blocked: kill switch is ACTIVE [LIVE]")
            return _gb91_err("Kill switch is ACTIVE — cannot arm Polymarket LIVE")
        try:
            pre = ple.arming_preflight(conn)
        except Exception as e:
            pre = {"ready": False, "blockers": ["Readiness check failed (%s)" % type(e).__name__]}
        blockers = list(pre.get("blockers") or [])
        if not pre.get("ready") and not blockers:
            blockers.append("Polymarket readiness check failed")
        if not blockers:
            try:
                bal = _gb91_num(pre.get("wallet_pusd")) or 0.0
                exposure = ple.open_live_exposure(conn)
                if req["cap"] > bal + exposure + 0.001:
                    blockers.append("Total cap $%.2f exceeds available Polymarket funds $%.2f"
                                    % (req["cap"], bal + exposure))
                if bal < req["bet"]:
                    blockers.append("Per-bet cap $%.2f exceeds the Polymarket wallet balance $%.2f"
                                    % (req["bet"], bal))
            except Exception as e:
                blockers.append("Polymarket exposure unavailable (%s)" % type(e).__name__)
        if blockers:
            db.event(conn, "POLY_MODE_CHANGE_BLOCKED", "Polymarket LIVE ($%.2f) blocked: %s [LIVE]"
                     % (req["cap"], "; ".join(blockers)[:300]))
            return _gb91_err("Cannot switch Polymarket to LIVE: " + "; ".join(blockers), blockers=blockers)

        conn.execute("BEGIN IMMEDIATE")
        try:
            st = db.state(conn)
            late = ple.hard_lock_blockers()
            if st is None or st["kill_switch"]:
                late.append("Kill switch is ACTIVE")
            if late:
                conn.execute("ROLLBACK")
                return _gb91_err("Cannot switch Polymarket to LIVE: " + "; ".join(late), blockers=late)
            prev = db.get_poly_runtime(conn) or {}
            now = db.ts()
            conn.execute("UPDATE desk_state SET poly_mode='LIVE', poly_live_max_usd=?, poly_live_max_bet_usd=?,"
                         " poly_mode_changed_at=?, poly_mode_changed_by='dashboard' WHERE id=1",
                         (req["cap"], req["bet"], now))
            db.event(conn, "POLY_MODE_CHANGE",
                     "Polymarket %s -> LIVE (max $%.2f, per-bet $%.2f) by dashboard [LIVE]"
                     % (prev.get("poly_mode", "PAPER"), req["cap"], req["bet"]))
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        _gb91_invalidate()
        return 200, dict(ok=True, sleeve="POLYMARKET",
                         message="Polymarket LIVE armed (max $%.2f, per-bet $%.2f)." % (req["cap"], req["bet"]),
                         **(db.get_poly_runtime(conn) or {}))
    finally:
        conn.close()


def _gb91_invalidate():
    invalidate_state_cache()
    try:
        with _poly_rd_lock:
            _poly_rd["at"] = 0.0
            _poly_rd["payload"] = None
    except Exception:
        pass


def gb91_dispatch_mode(body):
    if not isinstance(body, dict):
        return _gb91_err("Invalid request body")
    if "sleeve" not in body:
        return do_set_mode(body)  # legacy Perps endpoint
    req, err = _gb91_parse(body)
    if err:
        return _gb91_err(err)
    if req["sleeve"] == "POLYMARKET":
        return do_set_poly_mode(body)
    if req["target"] == "LIVE" and not _gb91_phrase_ok(body.get("confirmation"), req["cap"]):
        return _gb91_err("Confirmation text must match exactly: %s" % _gb91_phrase(req["cap"]))
    err = _gb91_consume(body, req)
    if err:
        return _gb91_err(err)
    forwarded = {"target_mode": req["target"]}
    if req["target"] == "LIVE":
        forwarded.update(live_max_usd=req["cap"], confirmation="GO LIVE MAX $%.2f" % req["cap"],
                         live_level=req["level"])
    change_cap = (req["target"] == "LIVE" and "live_perp_max_margin_usd" in body)
    previous = None
    if change_cap:
        # Persist before arming so a new LIVE entry can never run without the confirmed cap.
        conn = db.connect()
        try:
            previous = db.perp_position_cap(conn)
            db.set_perp_position_cap(conn, req["bet"] if req["bet"] > 0 else None)
        except Exception as e:
            return _gb91_err("Could not save Hyperliquid per-position cap: %s" % type(e).__name__, 500)
        finally:
            conn.close()
    try:
        code, res = do_set_mode(forwarded)
    except Exception:
        if change_cap:
            _gb98c_restore_perp_cap(previous)
        raise
    res = dict(res, sleeve="PERPS")
    if change_cap and not res.get("ok"):
        _gb98c_restore_perp_cap(previous)
    if res.get("ok"):
        res["message"] = ("Hyperliquid Perps LIVE armed (max $%.2f)." % req["cap"] if req["target"] == "LIVE"
                          else "Hyperliquid Perps switched to PAPER.")
        if req["target"] == "LIVE":
            conn = db.connect()
            try:
                saved_cap = db.perp_position_cap(conn)
                res["live_perp_max_margin_usd"] = saved_cap
                if change_cap:
                    db.event(conn, "LIVE_PERP_CAP", "Hyperliquid per-position margin cap: %s" % (
                        "$%.2f" % saved_cap if saved_cap else "existing risk limit"))
                if saved_cap:
                    res["message"] += " Up to $%.2f margin per position." % saved_cap
            finally:
                conn.close()
    return code, res


def _gb98c_restore_perp_cap(previous):
    conn = db.connect()
    try:
        db.set_perp_position_cap(conn, previous)
    finally:
        conn.close()


def gb91_poly_preflight():
    if poly_live_exec is None:
        return _gb91_err("Polymarket execution module unavailable", 503)
    conn = db.connect()
    try:
        return 200, dict(ok=True, **poly_live_exec.arming_preflight(conn))
    finally:
        conn.close()


HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TIMELESS//DESK — Matrix Tactical Cockpit</title>
<style>
:root{
  --bg:#040706;--bg2:#060c0a;--card:rgba(7,14,11,0.90);--card2:rgba(10,20,16,0.92);
  --line:rgba(0,255,136,0.16);--line2:rgba(0,240,255,0.28);
  --ink:#e6fff3;--mut:#7aa696;--dim:#496b5e;
  --grn:#00ff88;--cyn:#00f0ff;--vio:#c850ff;--mag:#ff2a85;--amb:#ffb800;--red:#ff335c;
  --prism:linear-gradient(90deg,#00ff88 0%,#00f0ff 36%,#c850ff 70%,#ff2a85 100%);
  --mono:ui-monospace,"JetBrains Mono","Cascadia Code","Fira Code",Consolas,monospace;
  --sans:Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{background:var(--bg);color:var(--ink);font:13px/1.45 var(--sans);min-height:100vh;overflow-x:hidden}
body{background:radial-gradient(900px 520px at 10% -5%,rgba(0,255,136,0.09),transparent 60%),radial-gradient(800px 500px at 92% 0%,rgba(200,80,255,0.09),transparent 60%),radial-gradient(700px 500px at 50% 100%,rgba(0,240,255,0.06),transparent 65%),var(--bg)}
#matrixRain{position:fixed;inset:0;width:100%;height:100%;z-index:0;pointer-events:none;opacity:0.13;transition:opacity .3s ease}
body.fx-off #matrixRain{opacity:0}
.scanlines{position:fixed;inset:0;z-index:1;pointer-events:none;background:repeating-linear-gradient(to bottom,rgba(0,255,136,0.018) 0px,rgba(0,255,136,0.018) 1px,transparent 1px,transparent 3px)}
.app{position:relative;z-index:2;max-width:1660px;margin:0 auto;padding:8px 12px 28px}
.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
.up{color:var(--grn)!important;text-shadow:0 0 10px rgba(0,255,136,0.35)}
.dn{color:var(--mag)!important;text-shadow:0 0 10px rgba(255,42,133,0.35)}
.cyn{color:var(--cyn)!important}.vio{color:var(--vio)!important}.amb{color:var(--amb)!important}.muted{color:var(--mut)}.dim{color:var(--dim)}
::-webkit-scrollbar{width:6px;height:6px}
::-webkit-scrollbar-track{background:rgba(4,9,7,0.7)}
::-webkit-scrollbar-thumb{background:rgba(0,255,136,0.28);border-radius:3px}
::-webkit-scrollbar-thumb:hover{background:rgba(0,240,255,0.5)}
.topbar{position:sticky;top:6px;z-index:30;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;background:rgba(5,11,9,0.94);backdrop-filter:blur(10px);border:1px solid var(--line);border-radius:8px;padding:7px 11px;box-shadow:0 8px 28px rgba(0,0,0,0.55),inset 0 1px 0 rgba(0,255,136,0.18)}
.topbar::before{content:"";position:absolute;left:0;right:0;top:0;height:2px;background:var(--prism);border-radius:8px 8px 0 0;opacity:0.9}
.brand-grp,.kpi-strip,.act-grp{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.logo{display:flex;align-items:center;gap:7px;font:800 14px/1 var(--mono);letter-spacing:1.2px;color:#fff;white-space:nowrap}
.logo-mark{width:24px;height:24px;border-radius:5px;display:grid;place-items:center;font:900 14px/1 var(--mono);color:#040706;background:linear-gradient(135deg,#00ff88,#00f0ff 55%,#c850ff);box-shadow:0 0 14px rgba(0,255,136,0.45),0 0 24px rgba(200,80,255,0.25)}
.logo .sl{color:var(--cyn);margin:0 1px}
.livedot{width:8px;height:8px;border-radius:50%;background:var(--grn);box-shadow:0 0 10px var(--grn);animation:pulse 1.8s infinite}
.livedot.off{background:var(--mag);box-shadow:0 0 10px var(--mag);animation:none}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.45;transform:scale(.82)}}
.pill{display:inline-flex;align-items:center;gap:5px;padding:3px 8px;border-radius:5px;font:600 11px/1.2 var(--mono);letter-spacing:.3px;border:1px solid var(--line);background:rgba(10,22,18,0.85);color:var(--ink);white-space:nowrap}
.pill small{color:var(--mut);font-weight:500;text-transform:uppercase;font-size:9.5px}
.mode-btn{cursor:pointer;transition:all .15s}.mode-btn:hover{border-color:var(--cyn);box-shadow:0 0 10px rgba(0,240,255,0.25)}
.p-paper{border-color:rgba(0,240,255,0.45);color:var(--cyn);background:rgba(0,240,255,0.08)}
.p-live{border-color:rgba(255,42,133,0.65);color:#ff6ba9;background:rgba(255,42,133,0.14);box-shadow:0 0 12px rgba(255,42,133,0.28)}
.p-calm{border-color:rgba(0,255,136,0.4);color:var(--grn)}.p-careful{border-color:rgba(255,184,0,0.5);color:var(--amb)}
.p-nobuys,.p-kill,.p-macro-blk{border-color:rgba(255,42,133,0.6);color:#ff6ba9;background:rgba(255,42,133,0.14)}
.p-macro-ok{border-color:rgba(0,255,136,0.22);color:#9ce8c7}
.kpi-pill{display:flex;align-items:baseline;gap:6px;padding:3px 9px;border-radius:5px;background:rgba(8,18,14,0.92);border:1px solid rgba(0,255,136,0.15);font-family:var(--mono);font-variant-numeric:tabular-nums}
.kpi-pill .kl{font-size:9.5px;color:var(--mut);text-transform:uppercase;letter-spacing:.6px}
.kpi-pill .kv{font-size:12.5px;font-weight:700;color:#fff}.kpi-pill .ks{font-size:10px;color:var(--mut)}
.kpi-pill.glow-eq{border-color:rgba(0,255,136,0.35);box-shadow:inset 0 0 12px rgba(0,255,136,0.06)}
.btn{cursor:pointer;border:1px solid var(--line);border-radius:5px;padding:4px 9px;font:600 11px/1.2 var(--mono);color:var(--ink);background:rgba(10,22,18,0.9);transition:all .15s;white-space:nowrap}
.btn:hover{border-color:var(--cyn);color:#fff;box-shadow:0 0 10px rgba(0,240,255,0.2)}.btn:disabled{opacity:.42;cursor:not-allowed}
.btn-faucet{border-color:rgba(0,240,255,0.38);color:var(--cyn);background:rgba(0,240,255,0.07);padding:3px 7px;font-size:10.5px}
.btn-faucet:hover{background:rgba(0,240,255,0.16);box-shadow:0 0 12px rgba(0,240,255,0.3)}
.btn-fx{border-color:rgba(200,80,255,0.45);color:#dfa3ff;background:rgba(200,80,255,0.1)}.btn-fx.off{border-color:var(--dim);color:var(--mut);background:transparent}
.btn-warn{border-color:rgba(255,184,0,0.45);color:var(--amb);background:rgba(255,184,0,0.08)}
.btn-restart{border-color:rgba(0,255,136,0.55);color:var(--grn);background:rgba(0,255,136,0.12)}
.btn-kill{border-color:rgba(255,42,133,0.7);color:#fff;background:linear-gradient(135deg,#d91b5c,#ff2a85);box-shadow:0 0 14px rgba(255,42,133,0.35)}
.btn-kill:hover{box-shadow:0 0 20px rgba(255,42,133,0.65);border-color:#ff7ab6}
.btn-paper{border-color:rgba(0,255,136,0.5);color:var(--grn);background:rgba(0,255,136,0.12)}
.btn-live{border-color:rgba(255,42,133,0.65);color:#fff;background:rgba(255,42,133,0.28)}
.btn-ghost{border-color:var(--dim);color:var(--mut);background:transparent}
.faucet-grp{display:inline-flex;align-items:center;gap:4px;padding:2px 5px;border-radius:6px;border:1px dashed rgba(0,240,255,0.32);background:rgba(0,240,255,0.04)}
.faucet-lbl{font:700 9.5px/1 var(--mono);color:var(--cyn);letter-spacing:.6px;margin-right:2px}
#approvalBanner{display:none;margin-top:8px;padding:10px 14px;border-radius:8px;border:1px solid rgba(255,184,0,0.55);background:rgba(40,28,6,0.92);box-shadow:0 0 20px rgba(255,184,0,0.15)}
.panel{position:relative;background:var(--card);border:1px solid var(--line);border-radius:8px;box-shadow:0 10px 30px rgba(0,0,0,0.45);overflow:hidden}
.panel::before{content:"";position:absolute;left:0;right:0;top:0;height:1.5px;background:var(--prism);opacity:.55}
.panel-hd{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:8px 12px;border-bottom:1px solid rgba(0,255,136,0.12);background:rgba(6,15,12,0.85)}
.panel-title{font:700 11.5px/1 var(--mono);letter-spacing:1.1px;text-transform:uppercase;color:#d6ffec;display:flex;align-items:center;gap:7px}
.panel-title .tag{font-size:10px;padding:2px 6px;border-radius:4px;border:1px solid rgba(0,240,255,0.3);color:var(--cyn);background:rgba(0,240,255,0.08)}
.cockpit{display:grid;grid-template-columns:minmax(0,1.95fr) minmax(340px,1fr);gap:10px;margin-top:10px;align-items:stretch}
.hero-panel{display:flex;flex-direction:column;min-height:700px}
.hud-tabs{display:flex;align-items:center;gap:5px}
.htab{cursor:pointer;border:1px solid rgba(0,255,136,0.2);border-radius:5px;padding:5px 11px;font:700 11px/1 var(--mono);letter-spacing:.7px;color:var(--mut);background:rgba(5,12,10,0.9);transition:all .15s}
.htab:hover{color:#fff;border-color:var(--cyn)}
.htab.on{color:#040706;border-color:transparent;background:linear-gradient(90deg,#00ff88,#00f0ff);box-shadow:0 0 14px rgba(0,255,136,0.4)}
.hero-body{flex:1;padding:10px 12px 12px;display:flex;flex-direction:column;gap:10px}
.stage-pane{display:none;flex-direction:column;gap:10px;flex:1}.stage-pane.on{display:flex}
.bf-grid{display:flex;flex-direction:column;gap:9px}
.bf-card{background:rgba(4,10,8,0.94);border:1px solid rgba(0,255,136,0.2);border-radius:7px;padding:8px 10px 6px;position:relative;overflow:hidden}
.bf-card.neg{border-color:rgba(255,42,133,0.32)}.bf-card.pos{border-color:rgba(0,255,136,0.35)}
.bf-head{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:5px}
.bf-left,.bf-right{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.bf-sym{font:800 14px/1 var(--mono);color:#fff;letter-spacing:.5px}
.side-chip{font:800 10px/1 var(--mono);padding:2px 6px;border-radius:4px;letter-spacing:.6px}
.side-LONG{background:rgba(0,255,136,0.16);color:var(--grn);border:1px solid rgba(0,255,136,0.45)}
.side-SHORT{background:rgba(255,42,133,0.16);color:var(--mag);border:1px solid rgba(255,42,133,0.48)}
.side-long{background:rgba(0,255,136,0.16);color:var(--grn);border:1px solid rgba(0,255,136,0.45)}
.side-short{background:rgba(255,42,133,0.16);color:var(--mag);border:1px solid rgba(255,42,133,0.48)}
.sp{font:700 9.5px/1 var(--mono);padding:2px 5px;border-radius:3px;text-transform:uppercase}
.sp-PERPS{background:rgba(0,255,136,0.12);color:#6dffbe;border:1px solid rgba(0,255,136,0.3)}
.sp-PREDICTION{background:rgba(0,240,255,0.12);color:var(--cyn);border:1px solid rgba(0,240,255,0.35)}
.sp-MEMES,.sp-MEME{background:rgba(200,80,255,0.14);color:#e29dff;border:1px solid rgba(200,80,255,0.35)}
.bf-stat{font:600 11px/1 var(--mono);color:var(--mut)}.bf-stat b{color:var(--ink)}
.bf-pnl{font:800 13.5px/1 var(--mono)}
.bf-svg-wrap{width:100%;height:132px;border-radius:5px;background:radial-gradient(ellipse at 50% 50%,rgba(0,255,136,0.035),rgba(3,7,6,0.98));border:1px solid rgba(0,255,136,0.1)}
.bf-svg-wrap svg{width:100%;height:100%;display:block}
.bf-standby{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:8px;min-height:240px;border:1px dashed rgba(0,255,136,0.25);border-radius:8px;background:radial-gradient(circle at 50% 50%,rgba(0,255,136,0.06),transparent 65%);text-align:center;padding:24px}
.eq-box{position:relative;background:rgba(4,10,8,0.92);border:1px solid rgba(0,240,255,0.18);border-radius:7px;padding:8px 10px 6px}
.eq-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:4px;font:700 10.5px/1 var(--mono);color:var(--mut);text-transform:uppercase;letter-spacing:.8px}
#chartWrap{position:relative;width:100%;height:190px}#chart{width:100%;height:100%;display:block;cursor:crosshair}
#tip{display:none;position:absolute;top:8px;left:12px;pointer-events:none;background:rgba(4,10,8,0.95);border:1px solid var(--cyn);border-radius:5px;padding:5px 9px;font:600 11px/1.35 var(--mono);color:#fff;box-shadow:0 0 16px rgba(0,240,255,0.22)}
/* ===== GB-44 Agent Swarm cyber HUD ===== */
.swarm-wrap{position:relative;background:linear-gradient(180deg,rgba(5,11,12,0.96),rgba(2,5,6,0.98));border:1px solid rgba(200,80,255,0.26);border-radius:10px;padding:10px 10px 10px;gap:10px;box-shadow:inset 0 0 40px rgba(0,240,255,0.03),0 0 26px rgba(200,80,255,0.06)}
.swarm-wrap:before,.swarm-wrap:after{content:"";position:absolute;width:14px;height:14px;pointer-events:none}
.swarm-wrap:before{left:-1px;top:-1px;border-left:2px solid #00f0ff;border-top:2px solid #00f0ff;border-radius:10px 0 0 0;filter:drop-shadow(0 0 4px #00f0ff)}
.swarm-wrap:after{right:-1px;bottom:-1px;border-right:2px solid #c850ff;border-bottom:2px solid #c850ff;border-radius:0 0 10px 0;filter:drop-shadow(0 0 4px #c850ff)}
.sw-top{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;padding:0 4px}
.sw-top-title{display:flex;align-items:center;gap:9px;font:800 11.5px/1 var(--mono);letter-spacing:1.8px;color:#7ff7ff;text-shadow:0 0 10px rgba(0,240,255,0.5)}
.sw-top-title i{display:inline-block;width:8px;height:8px;transform:rotate(45deg);background:linear-gradient(135deg,#00ff88,#00f0ff);box-shadow:0 0 10px #00f0ff}
.sw-top-right{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.sw-legend{display:flex;align-items:center;gap:10px;font:700 9px/1 var(--mono);letter-spacing:1px;color:var(--mut)}
.sw-legend span{display:inline-flex;align-items:center;gap:5px}
.sw-legend b{display:inline-block;width:14px;height:3px;border-radius:2px}
#swarmSvg{width:100%;min-height:420px;border-radius:8px;overflow:hidden;border:1px solid rgba(0,240,255,0.10);background:#03070a}
#swarmSvg svg{width:100%;height:auto;display:block}
#swarmSvg svg text{font-family:var(--mono)}
.sw2-lk{transition:opacity .25s ease}
.sw2-nd{transition:opacity .25s ease}
.sw2-flow{stroke-dasharray:3 15;animation:sw2Flow 1.5s linear infinite}
@keyframes sw2Flow{to{stroke-dashoffset:-36}}
.sw2-rot{transform-box:fill-box;transform-origin:center;animation:sw2Spin 22s linear infinite}
.sw2-rot2{transform-box:fill-box;transform-origin:center;animation:sw2SpinR 34s linear infinite}
@keyframes sw2Spin{to{transform:rotate(360deg)}}
@keyframes sw2SpinR{to{transform:rotate(-360deg)}}
.sw2-hb{transform-box:fill-box;transform-origin:center;animation:sw2Beat 1.8s ease-out infinite}
@keyframes sw2Beat{0%{transform:scale(.7);opacity:.9}70%{transform:scale(1.9);opacity:0}100%{transform:scale(1.9);opacity:0}}
.sw2-halo{animation:sw2Halo 3.2s ease-in-out infinite}
@keyframes sw2Halo{0%,100%{opacity:.35}50%{opacity:.85}}
.sw2-sweep{transform-box:view-box;transform-origin:540px 312px;animation:sw2Spin 7s linear infinite}
.sw2-arc{transition:stroke-dasharray .6s ease,stroke-dashoffset .6s ease}
.sw2-pk{opacity:.95}
#swarmSvg svg.focus .sw2-lk:not(.hot){opacity:.13}
#swarmSvg svg.focus .sw2-nd:not(.hot):not(.nbr){opacity:.34}
#swarmSvg svg.focus .sw2-nd.nbr{opacity:.82}
#swarmSvg svg.focus .sw2-lk.hot .sw2-base{stroke-opacity:1}
.sw2-nd .sw2-sel{opacity:0;transition:opacity .2s}
.sw2-nd.pin .sw2-sel{opacity:1}
.sw2-nd:hover .sw2-body{filter:url(#sw2Glow)}
#swarmHud{background:transparent;border:0;border-radius:0;padding:0;min-height:0;font:500 11.5px/1.45 var(--mono);color:#c7f5e2}
.sw-hud3{display:grid;grid-template-columns:minmax(0,0.95fr) minmax(0,1.25fr) minmax(0,1.45fr);gap:10px}
.sw-pn{position:relative;overflow:hidden;border-radius:8px;padding:10px 12px 11px;background:linear-gradient(160deg,rgba(8,14,16,0.98),rgba(3,6,8,0.98) 65%);border:1px solid rgba(255,255,255,0.07);min-height:128px}
.sw-pn:before{content:"";position:absolute;left:0;right:0;top:0;height:2px;background:linear-gradient(90deg,transparent,var(--pc,#00f0ff) 25%,var(--pc,#00f0ff) 75%,transparent);box-shadow:0 0 10px var(--pc,#00f0ff);opacity:.9}
.sw-pn-h{display:flex;align-items:center;justify-content:space-between;gap:4px 8px;flex-wrap:wrap;font:800 9px/1 var(--mono);letter-spacing:1.6px;color:var(--mut);margin-bottom:9px}
.sw-pn-h em{font-style:normal;white-space:nowrap;margin-left:auto;color:var(--pc,#00f0ff);letter-spacing:1.2px}
.sw-pn-id{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin-bottom:9px}
.sw-pn-name{font:900 21px/1 var(--mono);color:#fff;letter-spacing:1.2px;text-shadow:0 0 12px rgba(255,255,255,0.25)}
.sw-pill{display:inline-flex;align-items:center;gap:5px;font:800 9.5px/1 var(--mono);letter-spacing:.8px;padding:4px 8px;border-radius:10px;white-space:nowrap;max-width:100%;overflow:hidden;text-overflow:ellipsis;border:1px solid currentColor}
.sw-kv{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:4px 0;border-top:1px dashed rgba(255,255,255,0.06);font:600 10.5px/1.3 var(--mono)}
.sw-kv span{color:var(--mut);letter-spacing:.6px}
.sw-kv b{color:#e6fff3;text-align:right}
.sw-hbdot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;vertical-align:middle;box-shadow:0 0 8px currentColor}
.sw-chips{display:flex;flex-wrap:wrap;gap:6px}
.sw-chip{display:inline-flex;flex-direction:column;gap:3px;padding:5px 8px 5px;border-radius:5px;background:rgba(0,240,255,0.045);border:1px solid rgba(0,240,255,0.18);max-width:100%;min-width:0}
.sw-chip i{font:700 8px/1 var(--mono);font-style:normal;letter-spacing:1.1px;color:#6fae9c;text-transform:uppercase}
.sw-chip b{font:700 10.5px/1.25 var(--mono);color:#eafff6;overflow-wrap:anywhere;max-width:330px}
.sw-detail{margin-top:8px;font:500 10.5px/1.45 var(--mono);color:#9fc7b8;overflow-wrap:anywhere}
.sw-detail span{color:#5d8a7a}
.sw-last{margin-top:6px;font:500 10.5px/1.4 var(--mono);color:#9fc7b8;overflow-wrap:anywhere}
.sw-vbar{display:flex;height:12px;border-radius:6px;overflow:hidden;background:rgba(255,255,255,0.05);box-shadow:inset 0 0 0 1px rgba(255,255,255,0.06);margin:2px 0 7px}
.sw-vbar i{display:block;height:100%;transition:width .5s ease}
.sw-vleg{display:flex;gap:12px;flex-wrap:wrap;font:800 9.5px/1 var(--mono);letter-spacing:.8px;margin-bottom:7px}
@media (max-width:1100px){.sw-hud3{grid-template-columns:1fr}}
.poly-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(275px,1fr));gap:9px}
.poly-card{background:rgba(5,12,10,0.94);border:1px solid rgba(0,240,255,0.22);border-radius:7px;padding:9px 11px;display:flex;flex-direction:column;gap:6px}
.poly-card.edge{border-color:rgba(0,255,136,0.55);box-shadow:0 0 16px rgba(0,255,136,0.12)}
.poly-top{display:flex;align-items:center;justify-content:space-between;gap:6px}.poly-id{font:800 13px/1 var(--mono);color:#fff}
.poly-q{font-size:11px;color:var(--mut);line-height:1.3}
.tug-bar{height:10px;border-radius:5px;overflow:hidden;display:flex;background:#0a1714;border:1px solid rgba(255,255,255,0.08)}
.tug-up{background:linear-gradient(90deg,#00ff88,#00f0ff);box-shadow:0 0 10px rgba(0,255,136,0.45)}
.tug-dn{background:linear-gradient(90deg,#c850ff,#ff2a85);box-shadow:0 0 10px rgba(255,42,133,0.45)}
.tug-lbls{display:flex;justify-content:space-between;font:700 11px/1 var(--mono)}
.poly-meta{display:flex;flex-wrap:wrap;gap:6px;font:600 10px/1.2 var(--mono);color:var(--mut)}
.poly-meta span{padding:2px 5px;border-radius:3px;background:rgba(255,255,255,0.04);border:1px solid rgba(255,255,255,0.06)}
.fee0{color:var(--grn)!important;border-color:rgba(0,255,136,0.35)!important;background:rgba(0,255,136,0.08)!important}
.sidebar{display:flex;flex-direction:column;gap:10px;height:100%;max-height:880px}
.side-panel{flex:1;min-height:0;display:flex;flex-direction:column}
.filter-row{display:flex;align-items:center;gap:4px;flex-wrap:wrap}
.chip{cursor:pointer;border:1px solid rgba(0,255,136,0.18);border-radius:4px;padding:2px 7px;font:700 10px/1.2 var(--mono);color:var(--mut);background:rgba(5,12,10,0.85)}
.chip:hover{color:#fff;border-color:var(--cyn)}.chip.on{color:#040706;background:var(--grn);border-color:var(--grn)}
.feed-scroll{flex:1;overflow-y:auto;padding:6px 9px;display:flex;flex-direction:column;gap:5px}
.kf-row{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 8px;border-radius:5px;background:rgba(6,14,11,0.9);border:1px solid rgba(255,255,255,0.06);border-left:3px solid var(--dim)}
.kf-row.win{border-left-color:var(--grn);background:rgba(0,255,136,0.04)}.kf-row.loss{border-left-color:var(--mag);background:rgba(255,42,133,0.04)}
.kf-main{min-width:0;flex:1}.kf-top{display:flex;align-items:center;gap:5px;flex-wrap:wrap;font:700 11.5px/1.2 var(--mono);color:#fff}
.kf-sub{font:500 10px/1.3 var(--mono);color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.kf-pnl{font:800 12.5px/1 var(--mono);text-align:right;white-space:nowrap}.kf-tm{font:500 9.5px/1.2 var(--mono);color:var(--dim);text-align:right;margin-top:2px}
.disp-row{padding:5px 8px;border-radius:5px;background:rgba(5,12,10,0.88);border:1px solid rgba(0,255,136,0.08);font:500 10.5px/1.35 var(--mono)}
.disp-hd{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:2px}
.act-badge{font:800 9.5px/1 var(--mono);padding:1px 5px;border-radius:3px}
.ab-BUY,.ab-LONG,.ab-TRADE,.ab-FILLED{background:rgba(0,255,136,0.18);color:var(--grn)}
.ab-SHORT,.ab-SELL,.ab-BLOCK,.ab-REJECT{background:rgba(255,42,133,0.18);color:var(--mag)}
.ab-SCAN{background:rgba(0,240,255,0.16);color:var(--cyn)}.ab-SKIP{background:rgba(200,80,255,0.16);color:#dfa3ff}
.disp-msg{color:#b7d9ca;word-break:break-word}
.deck-row1{display:grid;grid-template-columns:1.05fr 1fr 1.15fr;gap:10px;margin-top:10px}
.deck-row2{display:grid;grid-template-columns:1.4fr 1fr;gap:10px;margin-top:10px}
.deck-body{padding:10px 12px}
.gauge-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;align-items:center}
.gauge-box{display:flex;flex-direction:column;align-items:center;gap:4px;background:rgba(4,10,8,0.85);border:1px solid rgba(0,255,136,0.12);border-radius:6px;padding:8px 6px}
.slot-bars{width:100%;display:flex;flex-direction:column;gap:5px;margin-top:6px}
.srow{display:flex;align-items:center;justify-content:space-between;gap:6px;font:700 10px/1 var(--mono)}
.spips{display:flex;gap:4px;flex:1}.spip{height:8px;flex:1;border-radius:2px;background:rgba(255,255,255,0.08);border:1px solid rgba(255,255,255,0.08)}
.spip.on-p{background:var(--grn);border-color:var(--grn);box-shadow:0 0 8px rgba(0,255,136,0.55)}
.spip.on-y{background:var(--cyn);border-color:var(--cyn);box-shadow:0 0 8px rgba(0,240,255,0.55)}
.meter{margin-bottom:8px}.meter-hd{display:flex;justify-content:space-between;font:600 10.5px/1.2 var(--mono);color:var(--mut);margin-bottom:3px}
.meter-track{height:7px;border-radius:4px;background:#091410;border:1px solid rgba(255,255,255,0.08);overflow:hidden}
.meter-fill{height:100%;border-radius:4px;transition:width .3s}
.kv-list{display:grid;grid-template-columns:1fr 1fr;gap:4px 12px;margin-top:6px}
.kv{display:flex;justify-content:space-between;gap:6px;padding:3px 0;border-bottom:1px dashed rgba(0,255,136,0.1);font:500 11px/1.25 var(--mono)}
.kv span{color:var(--mut)}.kv b{color:var(--ink)}
.ag-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:5px;margin-bottom:8px}
.ag-pill{display:flex;align-items:center;justify-content:space-between;padding:4px 7px;border-radius:5px;background:rgba(5,12,10,0.9);border:1px solid rgba(0,255,136,0.12);font:600 10.5px/1 var(--mono)}
.dot{width:7px;height:7px;border-radius:50%;display:inline-block;margin-right:5px}
.d-fresh{background:var(--grn);box-shadow:0 0 7px var(--grn)}.d-aging{background:var(--amb);box-shadow:0 0 7px var(--amb)}.d-stale{background:var(--mag);box-shadow:0 0 7px var(--mag)}
.lesson-list{max-height:115px;overflow-y:auto;display:flex;flex-direction:column;gap:4px}
.lesson-item{padding:4px 7px;border-radius:4px;background:rgba(255,42,133,0.06);border:1px solid rgba(255,42,133,0.2);font:500 10px/1.3 var(--mono);color:#f3c6d9}
.sc-tbl{width:100%;border-collapse:collapse;font:600 11px/1.35 var(--mono)}
.sc-tbl th{text-align:left;color:var(--mut);font-size:10px;text-transform:uppercase;padding:4px 6px;border-bottom:1px solid rgba(0,255,136,0.18)}
.sc-tbl td{padding:4px 6px;border-bottom:1px solid rgba(255,255,255,0.05)}.sc-tbl .r{text-align:right}
.div-bars{display:flex;flex-direction:column;gap:4px;margin-bottom:8px}
.dbar-row{display:grid;grid-template-columns:86px 1fr 70px;align-items:center;gap:6px;font:600 10.5px/1 var(--mono)}
.dbar-track{position:relative;height:9px;background:#08120e;border-radius:3px;overflow:hidden}
.dbar-mid{position:absolute;left:50%;top:0;bottom:0;width:1px;background:rgba(255,255,255,0.2)}
.dbar-fill{position:absolute;top:1px;bottom:1px;border-radius:2px}
.ov{display:none;position:fixed;inset:0;z-index:80;background:rgba(2,5,4,0.82);backdrop-filter:blur(5px);align-items:center;justify-content:center;padding:16px}
.ov.on{display:flex}
.modal{width:100%;max-width:520px;background:#07110e;border:1px solid var(--cyn);border-radius:10px;padding:18px 20px;box-shadow:0 0 40px rgba(0,240,255,0.2);color:var(--ink)}
.modal.m-kill{border-color:var(--mag);box-shadow:0 0 40px rgba(255,42,133,0.28)}
.modal h3{font:800 15px/1.2 var(--mono);margin-bottom:8px;color:#fff}
.modal p,.modal li{font-size:12.5px;color:#b8dbcd;line-height:1.45}.modal ul{margin:8px 0 12px 18px}
.modal .acts{display:flex;justify-content:flex-end;gap:8px;margin-top:14px}
.chk-list{display:flex;flex-direction:column;gap:5px;max-height:180px;overflow-y:auto;margin:8px 0}
.chk-row{display:flex;align-items:flex-start;gap:8px;padding:6px 8px;border-radius:5px;background:rgba(255,255,255,0.03);font-size:11.5px}
.chk-dot{width:8px;height:8px;border-radius:50%;margin-top:4px;flex-shrink:0}
.chk-ok .chk-dot{background:var(--grn)}.chk-warn .chk-dot{background:var(--amb)}.chk-err .chk-dot{background:var(--mag)}
.chk-row b{display:block;color:#fff}.chk-row span{color:var(--mut)}
.mode-box{margin-top:10px;padding:10px;border-radius:6px;border:1px solid rgba(255,184,0,0.3);background:rgba(255,184,0,0.05)}
.mode-box label{display:block;font:600 11px/1.2 var(--mono);color:var(--mut);margin:7px 0 3px}
.mode-input{width:100%;padding:6px 8px;border-radius:5px;border:1px solid var(--line2);background:#040a08;color:#fff;font:600 12px var(--mono)}
.mode-phrase{color:var(--amb);font-family:var(--mono);font-weight:800}
.modal.m-mode{max-height:calc(100vh - 32px);overflow-y:auto}
.rd-hd{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:10px 0 0;font:800 11px/1.2 var(--mono);letter-spacing:.6px;text-transform:uppercase;color:var(--cyn)}
.rd-pill{font:800 9.5px/1 var(--mono);letter-spacing:.6px;padding:3px 7px;border-radius:10px;border:1px solid currentColor;white-space:nowrap}
.rd-pill.rd-lock{color:var(--amb)}.rd-pill.rd-ready{color:var(--grn)}
#modeChecks{max-height:150px}#polyModeChecks{max-height:none;overflow:visible;margin:6px 0 4px}
.poly-note{font-size:11px;color:var(--mut);line-height:1.35;margin:2px 0 4px}
.mode-err{display:none;margin-top:8px;padding:6px 8px;border-radius:4px;background:rgba(255,42,133,0.16);border:1px solid var(--mag);color:#ff9ac4;font-size:11.5px}
#toast{display:none;position:fixed;bottom:16px;right:16px;z-index:95;max-width:440px;padding:10px 14px;border-radius:7px;background:#071410;border:1px solid var(--grn);color:#e6fff3;font:600 12px/1.35 var(--mono);box-shadow:0 0 24px rgba(0,255,136,0.3)}
.empty{padding:18px;text-align:center;color:var(--mut);font:600 11.5px/1.4 var(--mono)}
@media(max-width:1120px){.cockpit{grid-template-columns:1fr}.sidebar{height:520px}.deck-row1,.deck-row2{grid-template-columns:1fr}}

/* GB-27 INTEL tab */
.in-pills{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.in-pill{cursor:pointer;display:flex;align-items:center;gap:7px;border:1px solid rgba(0,255,136,0.2);border-radius:6px;padding:5px 10px;font:700 11px/1 var(--mono);color:var(--mut);background:rgba(8,18,14,0.9);transition:all .15s}
.in-pill:hover{color:#fff;border-color:var(--cyn)}
.in-pill.on{color:#fff;border-color:var(--cyn);box-shadow:0 0 12px rgba(0,240,255,0.35),inset 0 0 10px rgba(0,240,255,0.08)}
.in-pill .pv{font-weight:800}
.in-dot{width:7px;height:7px;border-radius:50%;background:#3a4a44}
.in-grid3{display:grid;grid-template-columns:1.05fr 1.25fr .8fr;gap:10px}
.in-grid2{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.in-card{position:relative;background:rgba(6,14,11,0.85);border:1px solid var(--line);border-radius:8px;padding:10px 12px;min-width:0}
.in-h{display:flex;justify-content:space-between;align-items:center;gap:8px;font:700 10.5px/1.2 var(--mono);letter-spacing:.8px;color:var(--cyn);margin-bottom:8px;text-transform:uppercase}
.in-h .sub{color:var(--mut);font-weight:500;letter-spacing:0;text-transform:none}
.in-lean{display:inline-block;padding:3px 9px;border-radius:5px;font:800 11px/1 var(--mono);letter-spacing:.8px;border:1px solid currentColor}
.in-comp{display:grid;grid-template-columns:88px 1fr 46px;gap:6px;align-items:center;font:600 10.5px/1 var(--mono);margin:5px 0;color:var(--mut)}
.in-track{position:relative;height:8px;border-radius:4px;background:rgba(255,255,255,0.05);overflow:hidden}
.in-track i{position:absolute;top:0;bottom:0;border-radius:4px}
.in-track b{position:absolute;top:-2px;bottom:-2px;left:50%;width:1px;background:rgba(255,255,255,0.35)}
.in-read{font:500 12.5px/1.55 var(--mono);color:#d8ffe9}
.in-read b{color:#fff}
.in-kv{display:flex;justify-content:space-between;gap:8px;font:600 11px/1.3 var(--mono);padding:4px 0;border-bottom:1px dashed rgba(0,255,136,0.1)}
.in-kv span:first-child{color:var(--mut)}
.in-band{display:grid;grid-template-columns:52px 1fr 62px 1fr 52px;gap:6px;align-items:center;font:600 10.5px/1 var(--mono);margin:7px 0}
.in-bar{height:14px;border-radius:3px;background:rgba(255,255,255,0.04);position:relative;overflow:hidden}
.in-bar i{position:absolute;top:0;bottom:0}
.in-bar.l i{right:0;background:linear-gradient(270deg,#00ff88,#00f0ff);box-shadow:0 0 10px rgba(0,255,136,0.5)}
.in-bar.r i{left:0;background:linear-gradient(90deg,#c850ff,#ff2a85);box-shadow:0 0 10px rgba(255,42,133,0.5)}
.in-flow{display:flex;height:18px;border-radius:4px;overflow:hidden;background:rgba(255,255,255,0.05);font:800 10px/18px var(--mono);color:#040706}
.in-flow div{white-space:nowrap;overflow:hidden;padding:0 6px}
table.in-walls{width:100%;border-collapse:collapse;font:600 11px/1.2 var(--mono)}
table.in-walls th{text-align:left;color:var(--mut);font-weight:600;padding:4px 6px;border-bottom:1px solid var(--line);font-size:10px}
table.in-walls td{padding:5px 6px;border-bottom:1px dashed rgba(0,255,136,0.08)}
.in-em{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:6px}
.in-em div{border:1px solid rgba(0,240,255,0.2);border-radius:6px;padding:6px;text-align:center;font:600 10px/1.3 var(--mono);color:var(--mut)}
.in-em b{display:block;font-size:14px;color:#fff;margin:3px 0}
@media (max-width:1100px){.in-grid3,.in-grid2{grid-template-columns:1fr}}
/* GB-32 Polymarket Intel */

.pi-cards{display:grid;grid-template-columns:minmax(0,1fr);gap:8px}
.pi-card{cursor:pointer;border:1px solid rgba(0,229,255,0.14);border-radius:8px;background:rgba(8,12,20,0.9);padding:8px 10px;min-width:0;transition:border-color .15s}
.pi-card:hover{border-color:rgba(0,229,255,0.45)}
.pi-card.sel{border-color:rgba(168,85,247,0.75);box-shadow:0 0 12px rgba(168,85,247,0.25)}
.pi-top{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px}
.pi-top .l{display:flex;align-items:center;gap:4px;min-width:0}
.pi-cd{font:800 12px/1 var(--mono);color:#00e5ff;margin-left:6px}
.pi-line{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;font:600 11px/1.25 var(--mono)}
.pi-line>div{min-width:0;overflow:hidden}
.pi-lab{display:block;font:600 9px/1.2 var(--mono);letter-spacing:.6px;color:var(--mut);text-transform:uppercase;white-space:nowrap}
.pi-val{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.pi-line2{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,.6fr) minmax(0,1fr);gap:6px;margin-top:7px;padding-top:6px;border-top:1px dashed rgba(0,229,255,0.1);font:600 11px/1.25 var(--mono)}
.pi-line2>div{min-width:0;overflow:hidden}
.pi-reason{margin-top:6px;font:600 10px/1.35 var(--mono);color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pi-detail-card{grid-column:1/-1;border:1px solid rgba(168,85,247,0.4);border-radius:8px;background:rgba(12,9,24,0.95);padding:10px 12px}
.pi-press{width:90px}
@media (max-width:1100px){.pi-cards{grid-template-columns:1fr}}
.pi-switch{display:flex;gap:6px;align-items:center;padding:3px;border:1px solid rgba(168,85,247,0.35);border-radius:8px;background:rgba(10,8,20,0.85);box-shadow:0 0 14px rgba(168,85,247,0.12)}
.pi-sw{cursor:pointer;border:1px solid transparent;border-radius:6px;padding:6px 12px;font:800 11px/1 var(--mono);letter-spacing:.8px;color:var(--mut);background:transparent;transition:all .15s}
.pi-sw:hover{color:#fff}
.pi-sw.on[data-iv="perps"]{color:#fff;border-color:#00e5ff;box-shadow:0 0 12px rgba(0,229,255,0.4),inset 0 0 10px rgba(0,229,255,0.1)}
.pi-sw.on[data-iv="poly"]{color:#fff;border-color:#a855f7;box-shadow:0 0 12px rgba(168,85,247,0.55),inset 0 0 10px rgba(168,85,247,0.14)}
#intelPerpsView,#intelPolyView{display:flex;flex-direction:column;gap:10px}
#intelPerpsView[hidden],#intelPolyView[hidden]{display:none}
.pi-strip{display:grid;grid-template-columns:repeat(7,1fr);gap:8px}
.pi-stat{border:1px solid var(--line);border-radius:8px;padding:8px 10px;background:rgba(6,9,14,0.85);min-width:0}
.pi-stat span{display:block;font:600 9.5px/1.2 var(--mono);letter-spacing:.7px;color:var(--mut);text-transform:uppercase;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pi-stat b{display:block;font:800 18px/1.2 var(--mono);color:#fff;margin-top:4px;white-space:nowrap}
.pi-wrap{overflow-x:auto}
table.pi-tbl{width:100%;border-collapse:separate;border-spacing:0 4px;font:600 11px/1.25 var(--mono)}
table.pi-tbl th{text-align:left;color:var(--mut);font-weight:700;font-size:9.5px;letter-spacing:.7px;padding:2px 8px 4px;text-transform:uppercase;white-space:nowrap}
table.pi-tbl td{padding:7px 8px;background:rgba(8,12,20,0.9);border-top:1px solid rgba(0,229,255,0.08);border-bottom:1px solid rgba(0,229,255,0.08);vertical-align:middle;white-space:nowrap}
table.pi-tbl td:first-child{border-left:1px solid rgba(0,229,255,0.08);border-radius:7px 0 0 7px}
table.pi-tbl td:last-child{border-right:1px solid rgba(0,229,255,0.08);border-radius:0 7px 7px 0}
table.pi-tbl tr.pi-row{cursor:pointer}
table.pi-tbl tr.pi-row:hover td{background:rgba(14,22,34,0.95)}
table.pi-tbl tr.pi-row.sel td{border-color:rgba(168,85,247,0.6);background:rgba(20,14,36,0.95)}
.pi-coin{font-weight:800;color:#fff;font-size:12px}
.pi-tf{display:inline-block;margin-left:5px;padding:2px 5px;border-radius:4px;font-size:9.5px;font-weight:800;border:1px solid rgba(0,229,255,0.45);color:#00e5ff}
.pi-tf.h1{border-color:rgba(168,85,247,0.55);color:#c084fc}
.pi-tf.h4,.pa-tf.h4{border-color:rgba(255,184,0,0.6);color:#ffcf4d}
.pi-sub{display:block;font-size:9.5px;color:var(--mut);font-weight:600;margin-top:2px}
.pi-up{color:#00ff9d}.pi-dn{color:#ff2d78}.pi-cy{color:#00e5ff}.pi-pu{color:#c084fc}.pi-mu{color:var(--mut)}
.pi-badge{display:inline-block;padding:2px 6px;border-radius:4px;font:800 9.5px/1.2 var(--mono);letter-spacing:.5px;border:1px solid currentColor}
.pi-press{position:relative;height:10px;width:120px;border-radius:5px;background:rgba(255,255,255,0.06);overflow:hidden;display:inline-block;vertical-align:middle}
.pi-press i{position:absolute;top:0;bottom:0}
.pi-press b{position:absolute;top:0;bottom:0;left:50%;width:1px;background:rgba(255,255,255,0.45)}
.pi-detail td{white-space:normal!important;background:rgba(12,9,24,0.95)!important;border-color:rgba(168,85,247,0.35)!important;border-radius:7px!important}
.pi-dgrid{display:grid;grid-template-columns:1.1fr 1fr 1.3fr;gap:12px}
.pi-dgrid h4{margin:0 0 6px;font:800 10px/1.2 var(--mono);letter-spacing:.8px;color:#c084fc;text-transform:uppercase}
.pi-dk{display:flex;justify-content:space-between;gap:8px;padding:3px 0;border-bottom:1px dashed rgba(168,85,247,0.15);font-size:10.5px}
.pi-dk span:first-child{color:var(--mut)}
.pi-dbar{display:grid;grid-template-columns:78px 1fr 64px;gap:6px;align-items:center;margin:4px 0;font-size:10.5px}
.pi-dbar .t{height:10px;border-radius:3px;background:rgba(255,255,255,0.05);overflow:hidden}
.pi-dbar .t i{display:block;height:100%}
@media (max-width:1100px){.pi-strip{grid-template-columns:repeat(4,1fr)}.pi-dgrid{grid-template-columns:1fr}}

/* ===== GB-43 Battlefield HUD ===== */
.bf-grid{gap:12px}
.hud-bay{position:relative;border-radius:10px;padding:9px 10px 10px;background:linear-gradient(180deg,rgba(6,12,14,0.92),rgba(3,6,8,0.96));border:1px solid rgba(255,255,255,0.06)}
.hud-bay.bay-perps{border-color:rgba(0,240,255,0.22);box-shadow:inset 0 0 28px rgba(0,240,255,0.035)}
.hud-bay.bay-poly{border-color:rgba(200,80,255,0.26);box-shadow:inset 0 0 28px rgba(200,80,255,0.045)}
.hud-bay-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:0 2px 9px;font:800 11px/1 var(--mono);letter-spacing:1.6px}
.hud-bay-title{display:flex;align-items:center;gap:8px}
.hud-bay-title i{display:inline-block;width:8px;height:8px;border-radius:2px;transform:rotate(45deg)}
.bay-perps .hud-bay-title{color:#7ff7ff;text-shadow:0 0 10px rgba(0,240,255,0.55)}
.bay-perps .hud-bay-title i{background:#00f0ff;box-shadow:0 0 10px #00f0ff}
.bay-poly .hud-bay-title{color:#e2a8ff;text-shadow:0 0 10px rgba(200,80,255,0.6)}
.bay-poly .hud-bay-title i{background:#c850ff;box-shadow:0 0 10px #c850ff}
.hud-bay-slots{display:flex;gap:4px;align-items:center}
.hud-bay-slots b{font:700 10px/1 var(--mono);color:var(--mut);letter-spacing:1px;margin-right:4px}
.hud-slot{width:16px;height:5px;border-radius:2px;background:rgba(255,255,255,0.07);border:1px solid rgba(255,255,255,0.08)}
.bay-perps .hud-slot.on{background:linear-gradient(90deg,#00ff88,#00f0ff);border-color:transparent;box-shadow:0 0 8px rgba(0,240,255,0.7)}
.bay-poly .hud-slot.on{background:linear-gradient(90deg,#c850ff,#ff2a85);border-color:transparent;box-shadow:0 0 8px rgba(200,80,255,0.7)}
.hud-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:10px}
.hud-empty{grid-column:1/-1;display:flex;align-items:center;justify-content:center;gap:12px;min-height:62px;border-radius:8px;border:1px dashed rgba(255,255,255,0.12);font:700 11px/1 var(--mono);letter-spacing:1.6px;position:relative;overflow:hidden}
.bay-perps .hud-empty{color:rgba(127,247,255,0.75);border-color:rgba(0,240,255,0.25);background:repeating-linear-gradient(90deg,rgba(0,240,255,0.025) 0 1px,transparent 1px 22px),radial-gradient(ellipse at 50% 50%,rgba(0,240,255,0.06),transparent 70%)}
.bay-poly .hud-empty{color:rgba(226,168,255,0.8);border-color:rgba(200,80,255,0.28);background:repeating-linear-gradient(90deg,rgba(200,80,255,0.03) 0 1px,transparent 1px 22px),radial-gradient(ellipse at 50% 50%,rgba(200,80,255,0.07),transparent 70%)}
.hud-empty .radar{width:26px;height:26px;border-radius:50%;border:1px solid currentColor;position:relative;opacity:.8;flex:none}
.hud-empty .radar:before{content:"";position:absolute;inset:7px;border-radius:50%;border:1px solid currentColor;opacity:.6}
.hud-empty .radar:after{content:"";position:absolute;left:50%;top:50%;width:12px;height:1.5px;background:currentColor;transform-origin:0 50%;animation:hudSweep 3.2s linear infinite;box-shadow:0 0 6px currentColor}
@keyframes hudSweep{to{transform:rotate(360deg)}}
.hud-card{position:relative;overflow:hidden;border-radius:9px;padding:11px 12px 10px;background:linear-gradient(160deg,rgba(8,14,16,0.98),rgba(3,6,8,0.98) 60%);border:1px solid rgba(255,255,255,0.07);isolation:isolate}
.hud-card:before{content:"";position:absolute;left:0;right:0;top:0;height:2px;z-index:2}
.hud-card:after{content:"";position:absolute;right:-40px;top:-50px;width:220px;height:150px;border-radius:50%;z-index:-1;pointer-events:none;filter:blur(6px)}
.hud-card.mood-pos{border-color:rgba(0,255,136,0.26);box-shadow:0 0 0 1px rgba(0,255,136,0.05),0 0 22px rgba(0,255,136,0.13),inset 0 0 30px rgba(0,255,136,0.025)}
.hud-card.mood-pos:before{background:linear-gradient(90deg,transparent,#00ff88 18%,#7dffc4 50%,#00f0ff 82%,transparent);box-shadow:0 0 12px rgba(0,255,136,0.8)}
.hud-card.mood-pos:after{background:radial-gradient(circle,rgba(0,255,136,0.20),transparent 68%)}
.hud-card.mood-neg{border-color:rgba(255,42,133,0.30);box-shadow:0 0 0 1px rgba(255,42,133,0.05),0 0 22px rgba(255,42,133,0.15),inset 0 0 30px rgba(255,42,133,0.03)}
.hud-card.mood-neg:before{background:linear-gradient(90deg,transparent,#ff335c 18%,#ff2a85 50%,#c850ff 82%,transparent);box-shadow:0 0 12px rgba(255,42,133,0.8)}
.hud-card.mood-neg:after{background:radial-gradient(circle,rgba(255,42,133,0.22),transparent 68%)}
.hud-corner{position:absolute;width:9px;height:9px;pointer-events:none;opacity:.7}
.hud-corner.tl{left:4px;top:5px;border-left:1px solid rgba(255,255,255,0.35);border-top:1px solid rgba(255,255,255,0.35)}
.hud-corner.br{right:4px;bottom:4px;border-right:1px solid rgba(255,255,255,0.35);border-bottom:1px solid rgba(255,255,255,0.35)}
.hud-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px;margin-bottom:9px}
.hud-idl{display:flex;flex-direction:column;gap:6px;min-width:0}
.hud-idrow{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.hud-sym{font:900 19px/1 var(--mono);color:#fff;letter-spacing:1px;text-shadow:0 0 12px rgba(255,255,255,0.25)}
.hud-dir{font:800 10px/1 var(--mono);padding:4px 7px;border-radius:4px;letter-spacing:.9px;white-space:nowrap}
.hud-dir.d-long{color:#00ff88;background:rgba(0,255,136,0.12);border:1px solid rgba(0,255,136,0.55);box-shadow:0 0 10px rgba(0,255,136,0.25),inset 0 0 8px rgba(0,255,136,0.08)}
.hud-dir.d-short{color:#ff4f96;background:rgba(255,42,133,0.12);border:1px solid rgba(255,42,133,0.6);box-shadow:0 0 10px rgba(255,42,133,0.28),inset 0 0 8px rgba(255,42,133,0.08)}
.hud-sub{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.hud-chip{font:700 9.5px/1 var(--mono);padding:3px 6px;border-radius:3px;color:#9fb3c8;background:rgba(255,255,255,0.04);border:1px solid rgba(255,255,255,0.09);letter-spacing:.6px;white-space:nowrap}
.hud-chip.q{max-width:250px;overflow:hidden;text-overflow:ellipsis}
.hud-hero{text-align:right;flex:none;font-variant-numeric:tabular-nums}
.hud-hero .lab{font:700 8.5px/1 var(--mono);letter-spacing:1.6px;color:var(--mut);margin-bottom:4px}
.hud-hero .pnl{font:900 24px/1 var(--mono);letter-spacing:.3px;font-variant-numeric:tabular-nums}
.hud-hero .pct{font:800 12px/1 var(--mono);margin-top:4px;font-variant-numeric:tabular-nums;opacity:.95}
.hud-hero.pos .pnl{color:#00ff9d;text-shadow:0 0 14px rgba(0,255,136,0.65),0 0 2px rgba(0,255,136,0.9)}
.hud-hero.pos .pct{color:#6dffbe}
.hud-hero.neg .pnl{color:#ff4f96;text-shadow:0 0 14px rgba(255,42,133,0.65),0 0 2px rgba(255,42,133,0.9)}
.hud-hero.neg .pct{color:#ff7fb3}
.hud-track{position:relative;margin:2px 6px 0;padding-top:17px}
.hud-rail{position:relative;height:7px;border-radius:4px;background:rgba(255,255,255,0.05);box-shadow:inset 0 0 0 1px rgba(255,255,255,0.06)}
.hud-rail .fill{position:absolute;top:0;bottom:0;border-radius:4px}
.hud-rail.perps{background:linear-gradient(90deg,rgba(255,51,92,0.85),rgba(255,42,133,0.45) 22%,rgba(255,184,0,0.35) 38%,rgba(0,240,255,0.35) 58%,rgba(0,255,136,0.55) 78%,rgba(0,255,136,0.95));box-shadow:0 0 10px rgba(0,240,255,0.12),inset 0 0 0 1px rgba(255,255,255,0.06)}
.hud-rail.poly{background:linear-gradient(90deg,rgba(255,42,133,0.9),rgba(200,80,255,0.55) 45%,rgba(0,240,255,0.55) 60%,rgba(0,255,136,0.9));box-shadow:0 0 10px rgba(200,80,255,0.15),inset 0 0 0 1px rgba(255,255,255,0.06)}
.hud-tick{position:absolute;top:-4px;width:2px;height:15px;border-radius:1px;transform:translateX(-50%)}
.hud-tick.entry{background:#ffd24a;box-shadow:0 0 8px rgba(255,184,0,0.9);width:2px}
.hud-tick.be{background:#00f0ff;box-shadow:0 0 6px rgba(0,240,255,0.8);opacity:.9}
.hud-tick.tp{background:#00ff88;box-shadow:0 0 6px rgba(0,255,136,0.8)}
.hud-tick.tp2{background:#c8ff6b;box-shadow:0 0 6px rgba(200,255,107,0.8)}
.hud-tick.stop{background:#ff335c;box-shadow:0 0 6px rgba(255,51,92,0.8)}
.hud-tick.edge{background:rgba(255,255,255,0.55)}
.hud-lab{position:absolute;top:0;transform:translateX(-50%);font:800 8.5px/1 var(--mono);letter-spacing:.6px;white-space:nowrap}
.hud-lab.l{transform:none;left:0!important}
.hud-lab.r{transform:none;left:auto!important;right:0}
.hud-reticle{position:absolute;top:50%;width:16px;height:16px;transform:translate(-50%,-50%);pointer-events:none;z-index:3}
.hud-reticle:before{content:"";position:absolute;inset:0;border-radius:50%;border:1.5px solid var(--rc);box-shadow:0 0 10px var(--rc),inset 0 0 6px var(--rc);animation:hudPulse 1.8s ease-in-out infinite}
.hud-reticle:after{content:"";position:absolute;left:50%;top:50%;width:6px;height:6px;border-radius:50%;background:#fff;transform:translate(-50%,-50%);box-shadow:0 0 8px var(--rc)}
.hud-reticle i{position:absolute;background:var(--rc);opacity:.85}
.hud-reticle i.v{left:50%;top:-6px;width:1px;height:28px;transform:translateX(-50%)}
@keyframes hudPulse{0%,100%{transform:scale(1);opacity:1}50%{transform:scale(1.28);opacity:.65}}
.hud-below{position:relative;height:15px;margin-top:5px}
.hud-below span{position:absolute;top:0;transform:translateX(-50%);font:800 8.5px/1 var(--mono);letter-spacing:.5px;white-space:nowrap}
.hud-pills{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:7px}
/* GB-64: Perps vs Polymarket 1H alignment badge */
.hud-pill.pa64{letter-spacing:.7px;max-width:100%;overflow:hidden;text-overflow:ellipsis}
.hud-pill.pa64-conflict{color:#ffb3c9;border-color:rgba(255,42,133,0.65);background:rgba(255,42,133,0.13);box-shadow:0 0 8px rgba(255,42,133,0.22)}
.hud-pill.pa64-aligned{color:#7dffbe;border-color:rgba(0,255,136,0.55);background:rgba(0,255,136,0.10);box-shadow:0 0 8px rgba(0,255,136,0.18)}
.hud-pill.pa64-neutral{color:#9fb3c8;border-color:rgba(200,214,229,0.22);background:rgba(255,255,255,0.035)}
.hud-pill.pa64-unavailable{color:#6f8296;border-color:rgba(200,214,229,0.14);background:transparent;opacity:.75}
@media (max-width:520px){.hud-pill.pa64{font-size:8.5px;padding:3px 6px;white-space:normal}}

.hud-pill{font:800 9.5px/1 var(--mono);padding:4px 7px;border-radius:10px;letter-spacing:.6px;white-space:nowrap;font-variant-numeric:tabular-nums;border:1px solid rgba(255,255,255,0.1);color:#c9d6e3;background:rgba(255,255,255,0.035)}
.hud-pill.stop{color:#ff6f95;border-color:rgba(255,51,92,0.45);background:rgba(255,51,92,0.08)}
.hud-pill.tp{color:#6dffbe;border-color:rgba(0,255,136,0.4);background:rgba(0,255,136,0.07)}
.hud-pill.tier{color:#7ff7ff;border-color:rgba(0,240,255,0.4);background:rgba(0,240,255,0.07)}
.hud-pill.hold{color:#d9a6ff;border-color:rgba(168,85,247,0.65);background:rgba(168,85,247,0.14);box-shadow:0 0 10px rgba(168,85,247,0.3)}
.hud-pill.cd{color:#7ff7ff;border-color:rgba(0,240,255,0.45);background:rgba(0,240,255,0.07)}
.hud-pill.win{color:#00ff9d;border-color:rgba(0,255,136,0.4);background:rgba(0,255,136,0.07)}
.hud-pill.risk{color:#ff6f95;border-color:rgba(255,42,133,0.45);background:rgba(255,42,133,0.08)}
.hud-spark{position:relative;height:64px;margin-top:8px;border-radius:6px;overflow:hidden;border:1px solid rgba(255,255,255,0.06);background:linear-gradient(180deg,rgba(255,255,255,0.015),rgba(0,0,0,0.25)),repeating-linear-gradient(0deg,rgba(255,255,255,0.025) 0 1px,transparent 1px 16px),repeating-linear-gradient(90deg,rgba(255,255,255,0.02) 0 1px,transparent 1px 40px)}
.hud-spark svg{width:100%;height:100%;display:block}
.hud-spark .cap{position:absolute;left:6px;top:4px;font:700 8px/1 var(--mono);letter-spacing:1.2px;color:rgba(159,179,200,0.6);pointer-events:none}
.hud-foot{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:8px}
.hud-cell{border-radius:5px;padding:5px 8px 6px;background:rgba(255,255,255,0.028);border:1px solid rgba(255,255,255,0.06);min-width:0}
.hud-cell span{display:block;font:700 8.5px/1 var(--mono);letter-spacing:1.4px;color:var(--mut);margin-bottom:4px}
.hud-cell b{display:block;font:800 12.5px/1 var(--mono);color:#f2f7fb;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hud-cell.live b{color:var(--lc,#fff);text-shadow:0 0 8px var(--lc,transparent)}
.hud-below span.l,.hud-below span.r{}
/* ===== GB-45 Poly Arena cyber HUD ===== */
.pa-wrap{position:relative;display:flex;flex-direction:column;gap:10px;border-radius:10px;padding:10px;background:linear-gradient(180deg,rgba(5,11,12,0.96),rgba(2,5,6,0.98));border:1px solid rgba(200,80,255,0.26);box-shadow:inset 0 0 40px rgba(0,240,255,0.03),0 0 26px rgba(200,80,255,0.06)}
.pa-wrap:before,.pa-wrap:after{content:"";position:absolute;width:14px;height:14px;pointer-events:none}
.pa-wrap:before{left:-1px;top:-1px;border-left:2px solid #00f0ff;border-top:2px solid #00f0ff;border-radius:10px 0 0 0;filter:drop-shadow(0 0 4px #00f0ff)}
.pa-wrap:after{right:-1px;bottom:-1px;border-right:2px solid #c850ff;border-bottom:2px solid #c850ff;border-radius:0 0 10px 0;filter:drop-shadow(0 0 4px #c850ff)}
.pa-strip{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;padding:2px 4px 0}
.pa-title{display:flex;align-items:center;gap:9px;font:800 11.5px/1 var(--mono);letter-spacing:1.8px;color:#e2a8ff;text-shadow:0 0 10px rgba(200,80,255,0.6);white-space:nowrap}
.pa-title i{display:inline-block;width:8px;height:8px;transform:rotate(45deg);background:linear-gradient(135deg,#c850ff,#00f0ff);box-shadow:0 0 10px #c850ff}
.pa-rules,.pa-summ{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.pa-badge{font:800 9.5px/1 var(--mono);letter-spacing:.9px;padding:5px 8px;border-radius:4px;white-space:nowrap;border:1px solid rgba(255,255,255,0.1);color:#c9d6e3;background:rgba(255,255,255,0.03);font-variant-numeric:tabular-nums}
.pa-badge.band{color:#7ff7ff;border-color:rgba(0,240,255,0.5);background:rgba(0,240,255,0.07);box-shadow:0 0 10px rgba(0,240,255,0.18)}
.pa-badge.hold{color:#d9a6ff;border-color:rgba(168,85,247,0.65);background:rgba(168,85,247,0.14);box-shadow:0 0 10px rgba(168,85,247,0.3)}
.pa-badge.fee{color:#6dffbe;border-color:rgba(0,255,136,0.45);background:rgba(0,255,136,0.07)}
.pa-badge.veto{color:#ffd24a;border-color:rgba(255,184,0,0.5);background:rgba(255,184,0,0.07)}
.pa-badge.cap{color:#ff9ad0;border-color:rgba(255,42,133,0.45);background:rgba(255,42,133,0.07)}
.pa-badge.slots{color:#fff;border-color:rgba(200,80,255,0.55);background:rgba(200,80,255,0.12);display:inline-flex;align-items:center;gap:6px}
.pa-badge.slots i{display:inline-block;width:12px;height:5px;border-radius:2px;background:rgba(255,255,255,0.08)}
.pa-badge.slots i.on{background:#c850ff;box-shadow:0 0 8px #c850ff}
.pa-badge.pnl.pos{color:#00ff9d;border-color:rgba(0,255,136,0.45);background:rgba(0,255,136,0.07);text-shadow:0 0 8px rgba(0,255,136,0.5)}
.pa-badge.pnl.neg{color:#ff4f96;border-color:rgba(255,42,133,0.5);background:rgba(255,42,133,0.08);text-shadow:0 0 8px rgba(255,42,133,0.5)}
.pa-badge.wr{color:#e6f1ff;border-color:rgba(255,255,255,0.16)}
.pa-bay-meta{font:700 9.5px/1 var(--mono);letter-spacing:1px;color:var(--mut);white-space:nowrap}
.pa-radar{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:9px}
.pa-mk{position:relative;overflow:hidden;border-radius:8px;padding:9px 10px 8px;background:linear-gradient(160deg,rgba(8,14,18,0.97),rgba(3,6,9,0.98) 65%);border:1px solid rgba(0,240,255,0.16);display:flex;flex-direction:column;gap:7px;min-width:0}
.pa-mk:before{content:"";position:absolute;left:0;right:0;top:0;height:2px;background:linear-gradient(90deg,transparent,rgba(0,240,255,0.55),transparent);opacity:.7}
.pa-mk.inband{border-color:rgba(0,255,136,0.5);box-shadow:0 0 18px rgba(0,255,136,0.16),inset 0 0 22px rgba(0,255,136,0.03)}
.pa-mk.inband:before{background:linear-gradient(90deg,transparent,#00ff88,#00f0ff,transparent);box-shadow:0 0 10px rgba(0,255,136,0.8);opacity:1}
.pa-mk.veto{border-color:rgba(255,184,0,0.55);box-shadow:0 0 18px rgba(255,184,0,0.14)}
.pa-mk.veto:before{background:linear-gradient(90deg,transparent,#ffb800,#ff2a85,transparent);opacity:1}
.pa-mk.held{border-color:rgba(200,80,255,0.55);box-shadow:0 0 18px rgba(200,80,255,0.16)}
.pa-mk.held:before{background:linear-gradient(90deg,transparent,#c850ff,#00f0ff,transparent);opacity:1}
.pa-mk-top{display:flex;align-items:center;justify-content:space-between;gap:6px}
.pa-mk-id{display:flex;align-items:center;gap:7px;min-width:0}
.pa-coin{font:900 17px/1 var(--mono);color:#fff;letter-spacing:1px;text-shadow:0 0 10px rgba(255,255,255,0.25)}
.pa-tf{font:800 9.5px/1 var(--mono);padding:3px 6px;border-radius:3px;letter-spacing:1px;color:#7ff7ff;border:1px solid rgba(0,240,255,0.45);background:rgba(0,240,255,0.07)}
.pa-tf.h1{color:#e2a8ff;border-color:rgba(200,80,255,0.5);background:rgba(200,80,255,0.09)}
.pa-cd{font:800 11px/1 var(--mono);color:#7ff7ff;letter-spacing:.5px;font-variant-numeric:tabular-nums;white-space:nowrap}
.pa-q{font:600 9.5px/1.2 var(--mono);color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pa-split{position:relative;padding-top:15px}
.pa-split-lab{position:absolute;top:0;font:800 10px/1 var(--mono);letter-spacing:.5px;font-variant-numeric:tabular-nums}
.pa-split-lab.u{left:0;color:#00ff9d}
.pa-split-lab.d{right:0;color:#ff4f96}
.pa-bar{position:relative;display:flex;height:9px;border-radius:5px;overflow:visible;background:rgba(255,255,255,0.05);box-shadow:inset 0 0 0 1px rgba(255,255,255,0.06)}
.pa-bar .u{height:100%;background:linear-gradient(90deg,rgba(0,255,136,0.55),#00ff88);border-radius:5px 0 0 5px;box-shadow:0 0 8px rgba(0,255,136,0.35)}
.pa-bar .d{height:100%;background:linear-gradient(90deg,#ff2a85,rgba(255,42,133,0.55));border-radius:0 5px 5px 0;box-shadow:0 0 8px rgba(255,42,133,0.35)}
.pa-zone{position:absolute;top:-3px;height:15px;border:1px dashed rgba(0,240,255,0.85);border-radius:3px;background:rgba(0,240,255,0.10);pointer-events:none;box-shadow:0 0 6px rgba(0,240,255,0.25)}
.pa-zone.hit{border-style:solid;border-color:#00ff88;background:rgba(0,255,136,0.16);box-shadow:0 0 10px rgba(0,255,136,0.55)}
.pa-scale{position:relative;height:11px;margin-top:4px}
.pa-scale span{position:absolute;top:0;transform:translateX(-50%);font:700 8px/1 var(--mono);letter-spacing:.4px;color:rgba(127,247,255,0.75);white-space:nowrap}
.pa-scale span.l{left:0;transform:none;color:rgba(159,179,200,0.55)}
.pa-scale span.r{right:0;transform:none;color:rgba(159,179,200,0.55)}
.pa-mk-bot{display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap}
.pa-st{font:800 9.5px/1 var(--mono);padding:4px 7px;border-radius:10px;letter-spacing:.8px;white-space:nowrap;border:1px solid rgba(255,255,255,0.12);color:#9fb3c8;background:rgba(255,255,255,0.03)}
.pa-st.inband{color:#00ff9d;border-color:rgba(0,255,136,0.6);background:rgba(0,255,136,0.1);box-shadow:0 0 10px rgba(0,255,136,0.35)}
.pa-st.veto{color:#ffd24a;border-color:rgba(255,184,0,0.65);background:rgba(255,184,0,0.1);box-shadow:0 0 10px rgba(255,184,0,0.3)}
.pa-st.cool{color:#ff9ad0;border-color:rgba(255,42,133,0.5);background:rgba(255,42,133,0.08)}
.pa-st.held{color:#e2a8ff;border-color:rgba(200,80,255,0.65);background:rgba(200,80,255,0.12);box-shadow:0 0 10px rgba(200,80,255,0.3)}
.pa-clob{font:700 9.5px/1 var(--mono);color:var(--mut);letter-spacing:.4px;font-variant-numeric:tabular-nums;white-space:nowrap}
.pa-clob b{font-weight:800}
.pa-why{font:600 9px/1.25 var(--mono);color:rgba(159,179,200,0.75);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;border-top:1px dashed rgba(255,255,255,0.06);padding-top:5px}
.pa-log{width:100%;border-collapse:separate;border-spacing:0 4px;font:700 10.5px/1.2 var(--mono);font-variant-numeric:tabular-nums}
.pa-log th{font:800 8.5px/1 var(--mono);letter-spacing:1.4px;color:var(--mut);text-align:left;padding:2px 10px 4px}
.pa-log td{padding:7px 10px;background:rgba(255,255,255,0.022);border-top:1px solid rgba(255,255,255,0.05);border-bottom:1px solid rgba(255,255,255,0.05);color:#d6e2ee;white-space:nowrap}
.pa-log td:first-child{border-left:3px solid var(--rc,rgba(255,255,255,0.1));border-radius:5px 0 0 5px}
.pa-log td:last-child{border-right:1px solid rgba(255,255,255,0.05);border-radius:0 5px 5px 0;text-align:right}
.pa-log th:last-child{text-align:right}
.pa-log tr.win td:first-child{--rc:#00ff88}
.pa-log tr.loss td:first-child{--rc:#ff2a85}
.pa-log .mkt{color:#fff;font-weight:800;letter-spacing:.5px}
.pa-log .sd{font-weight:800;padding:3px 6px;border-radius:3px;font-size:9.5px;letter-spacing:.8px}
.pa-log .sd.up{color:#00ff88;background:rgba(0,255,136,0.1);border:1px solid rgba(0,255,136,0.45)}
.pa-log .sd.dn{color:#ff4f96;background:rgba(255,42,133,0.1);border:1px solid rgba(255,42,133,0.5)}
.pa-log .win-x{color:#00ff9d;font-weight:800}
.pa-log .loss-x{color:#ff4f96;font-weight:800}
.pa-log .pnl{font-weight:900;font-size:12px}
.pa-log .pnl.up{color:#00ff9d;text-shadow:0 0 8px rgba(0,255,136,0.45)}
.pa-log .pnl.dn{color:#ff4f96;text-shadow:0 0 8px rgba(255,42,133,0.45)}
.pa-log .fee0{color:#6dffbe}
.pa-log .feeT{color:#ffd24a}
.pa-log .xt{color:var(--mut);font-size:9.5px;letter-spacing:.6px}
.pa-standby{display:flex;align-items:center;justify-content:center;gap:14px;min-height:70px;border-radius:8px;border:1px dashed rgba(200,80,255,0.35);color:#d9a6ff;font:800 11px/1 var(--mono);letter-spacing:1.8px;background:radial-gradient(ellipse at 50% 50%,rgba(200,80,255,0.06),transparent 70%)}
@media (max-width:1300px){.pa-radar{grid-template-columns:repeat(2,minmax(0,1fr))}}


/* ================= GB-46 INTEL + SHELL CYBER-COCKPIT ================= */
.topbar{border-radius:12px;padding:9px 14px;border-color:rgba(0,240,255,0.2);background:linear-gradient(180deg,rgba(9,20,18,0.95),rgba(4,9,9,0.97));box-shadow:0 10px 34px rgba(0,0,0,0.6),inset 0 1px 0 rgba(0,255,136,0.22),inset 0 -1px 0 rgba(200,80,255,0.12),0 0 30px rgba(0,240,255,0.05);overflow:hidden}
.topbar::before{height:2px;border-radius:12px 12px 0 0}
.topbar::after{content:"";position:absolute;inset:0;pointer-events:none;background:linear-gradient(90deg,transparent,rgba(0,240,255,0.05),transparent) 0 0/40% 100% no-repeat,repeating-linear-gradient(90deg,rgba(255,255,255,0.012) 0 1px,transparent 1px 26px);animation:gb46sweep 9s linear infinite}
@keyframes gb46sweep{0%{background-position:-40% 0,0 0}100%{background-position:140% 0,0 0}}
body.fx-off .topbar::after{animation:none}
.topbar>*{position:relative;z-index:1}
.logo{font-size:15px;letter-spacing:1.6px}
.logo-mark{width:28px;height:28px;border-radius:7px;clip-path:polygon(18% 0,100% 0,100% 82%,82% 100%,0 100%,0 18%)}
.livedot{width:9px;height:9px;position:relative}
.livedot::after{content:"";position:absolute;inset:-5px;border-radius:50%;border:1px solid rgba(0,255,136,0.55);animation:gb46ring 1.8s ease-out infinite}
.livedot.off::after{border-color:rgba(255,42,133,0.55);animation:none}
@keyframes gb46ring{0%{transform:scale(.5);opacity:1}100%{transform:scale(1.35);opacity:0}}
.topbar .pill{border-radius:6px;padding:4px 9px}
.p-paper{box-shadow:0 0 12px rgba(0,240,255,0.14),inset 0 0 10px rgba(0,240,255,0.06)}
.kpi-strip{gap:6px}.act-grp{margin-left:auto;justify-content:flex-end}
.kpi-pill{position:relative;flex-direction:column;align-items:flex-start;justify-content:center;gap:1px;padding:5px 11px 5px 12px;min-height:40px;border-radius:7px;overflow:hidden;background:linear-gradient(180deg,rgba(10,22,19,0.92),rgba(5,11,10,0.95));border:1px solid rgba(0,255,136,0.16);box-shadow:inset 0 1px 0 rgba(255,255,255,0.035)}
.kpi-pill::before{content:"";position:absolute;left:0;top:0;bottom:0;width:2px;background:linear-gradient(180deg,#00f0ff,#00ff88);opacity:.8}
.kpi-pill::after{content:"";position:absolute;left:0;right:0;top:0;height:1px;background:linear-gradient(90deg,rgba(0,240,255,0.55),transparent 70%)}
.kpi-pill .kl{font-size:8.5px;letter-spacing:1.4px;color:#6f9a8a;line-height:1}
.kpi-pill .kv{font-size:14px;font-weight:800;line-height:1.2;letter-spacing:.2px}
.kpi-pill .ks{font-size:9.5px;line-height:1.1}
.kpi-pill .ks:empty{display:none}
.kpi-pill.glow-eq{border-color:rgba(0,255,136,0.38);box-shadow:inset 0 0 16px rgba(0,255,136,0.07),0 0 14px rgba(0,255,136,0.08)}
.kpi-pill.glow-eq::before{background:linear-gradient(180deg,#00ff88,#7dffbe);box-shadow:0 0 8px #00ff88}
.btn{border-radius:6px;padding:6px 10px;letter-spacing:.4px;background:linear-gradient(180deg,rgba(13,26,22,0.95),rgba(6,13,11,0.95))}
.btn:hover{transform:translateY(-1px)}
.btn-kill{background:linear-gradient(135deg,#c9164f,#ff2a85 60%,#ff5aa0)}
.panel{border-radius:11px;border-color:rgba(0,255,136,0.17);background:linear-gradient(180deg,rgba(7,15,13,0.93),rgba(4,9,8,0.95));box-shadow:0 12px 34px rgba(0,0,0,0.5),inset 0 1px 0 rgba(255,255,255,0.03)}
.panel::before{height:1.5px;opacity:.6}
.panel-hd{padding:9px 13px;background:linear-gradient(90deg,rgba(0,255,136,0.05),rgba(6,15,13,0.9) 45%,rgba(200,80,255,0.035));border-bottom-color:rgba(0,240,255,0.1)}
.panel-title{letter-spacing:1.5px}
.panel-title::before{content:"";display:inline-block;width:7px;height:7px;transform:rotate(45deg);background:linear-gradient(135deg,#00ff88,#00f0ff);box-shadow:0 0 8px rgba(0,240,255,0.7);flex:none}
.hud-tabs{gap:2px;padding:3px;border-radius:9px;background:rgba(3,8,7,0.85);border:1px solid rgba(0,240,255,0.16);box-shadow:inset 0 0 18px rgba(0,0,0,0.45)}
.htab{position:relative;border:1px solid transparent;border-radius:6px;padding:7px 13px 8px;background:transparent;letter-spacing:1px;transition:all .16s}
.htab:hover{color:#fff;border-color:rgba(0,240,255,0.25);background:rgba(0,240,255,0.05);transform:translateY(-1px)}
.htab.on,.htab.on:hover{color:#eafff6;border-color:rgba(0,255,136,0.3);background:linear-gradient(180deg,rgba(0,255,136,0.16),rgba(0,240,255,0.05));box-shadow:inset 0 0 14px rgba(0,255,136,0.08),0 0 14px rgba(0,255,136,0.12);text-shadow:0 0 10px rgba(0,255,136,0.55);transform:none}
.htab.on::after{content:"";position:absolute;left:10px;right:10px;bottom:1px;height:2px;border-radius:2px;background:var(--prism);box-shadow:0 0 10px rgba(0,240,255,0.75)}
.chip{border-radius:5px;transition:all .14s}
.chip.on{color:#00ff88;background:rgba(0,255,136,0.12);border-color:rgba(0,255,136,0.55);box-shadow:0 0 10px rgba(0,255,136,0.18)}
.eq-box{border-radius:10px;border-color:rgba(0,240,255,0.18);background:linear-gradient(180deg,rgba(4,11,11,0.94),rgba(3,7,7,0.97))}
.eq-head{letter-spacing:1.4px}
.kf-row,.disp-row{border-radius:6px}
.gauge-box,.ag-pill{border-radius:7px;border-color:rgba(0,240,255,0.13)}
.deck-body table{font-variant-numeric:tabular-nums}
.deck-body th{letter-spacing:1px;font-size:9.5px}
::-webkit-scrollbar-thumb{background:linear-gradient(180deg,rgba(0,255,136,0.4),rgba(0,240,255,0.4))}
/* ---- intel ---- */
.i46-strip{position:relative;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;padding:10px;border-radius:11px;border:1px solid rgba(0,240,255,0.22);background:linear-gradient(135deg,rgba(6,16,15,0.95),rgba(8,8,18,0.95) 55%,rgba(16,7,20,0.95));box-shadow:inset 0 1px 0 rgba(0,255,136,0.18),0 10px 28px rgba(0,0,0,0.45);overflow:hidden}
.i46-strip::before{content:"";position:absolute;left:0;right:0;top:0;height:2px;background:var(--prism);opacity:.85}
.i46-blk{display:flex;flex-direction:column;gap:6px;padding:8px 11px;border-radius:8px;background:rgba(3,8,8,0.6);border:1px solid rgba(255,255,255,0.05);min-width:0}
.i46-blk .t{display:flex;align-items:center;gap:7px;font:800 9.5px/1 var(--mono);letter-spacing:1.6px;color:#8fb5a8;text-transform:uppercase}
.i46-blk .t i{width:7px;height:7px;border-radius:50%;background:var(--ac,#00ff88);box-shadow:0 0 8px var(--ac,#00ff88)}
.i46-blk .v{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;font:800 17px/1.1 var(--mono);color:#fff;font-variant-numeric:tabular-nums}
.i46-blk .s{display:flex;gap:5px;flex-wrap:wrap}
.i46-tag{display:inline-flex;align-items:center;gap:4px;padding:2px 7px;border-radius:4px;font:700 9.5px/1.3 var(--mono);letter-spacing:.6px;border:1px solid rgba(255,255,255,0.1);color:#b9d6ca;background:rgba(255,255,255,0.03);white-space:nowrap}
.i46-tag.g{color:#00ff88;border-color:rgba(0,255,136,0.45);background:rgba(0,255,136,0.08)}
.i46-tag.m{color:#ff5aa0;border-color:rgba(255,42,133,0.5);background:rgba(255,42,133,0.09)}
.i46-tag.c{color:#00f0ff;border-color:rgba(0,240,255,0.42);background:rgba(0,240,255,0.07)}
.i46-tag.p{color:#d9a6ff;border-color:rgba(200,80,255,0.45);background:rgba(200,80,255,0.09)}
.i46-tag.a{color:#ffd24a;border-color:rgba(255,184,0,0.45);background:rgba(255,184,0,0.08)}
.i46-bay .hud-bay-title{color:#d9fff0}
.i46-meta{font:600 10px/1 var(--mono);color:var(--mut);letter-spacing:.4px}
.i46-perps{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px}
.i46-poly{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:9px}
.i46-card{position:relative;cursor:pointer;border-radius:9px;padding:9px 10px 9px 12px;background:linear-gradient(180deg,rgba(7,16,15,0.96),rgba(3,8,8,0.98));border:1px solid rgba(0,240,255,0.16);overflow:hidden;transition:border-color .15s,transform .15s,box-shadow .15s;min-width:0}
.i46-card::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--vc,#5d8a9a);box-shadow:0 0 10px var(--vc,#5d8a9a);opacity:.9}
.i46-card:hover{transform:translateY(-1px);border-color:rgba(0,240,255,0.45);box-shadow:0 8px 22px rgba(0,0,0,0.45),0 0 16px rgba(0,240,255,0.1)}
.i46-card.sel{border-color:rgba(0,255,136,0.6);box-shadow:inset 0 0 18px rgba(0,255,136,0.06),0 0 14px rgba(0,255,136,0.18)}
.i46-card.v-long{--vc:#00ff88}.i46-card.v-short{--vc:#ff2a85}.i46-card.v-neutral{--vc:#3d7f96}
.i46-card.s-veto{--vc:#ff2a85}.i46-card.s-band{--vc:#00ff88}.i46-card.s-clear{--vc:#00f0ff}
.i46-poly .i46-card{cursor:default;border-color:rgba(200,80,255,0.2)}
.i46-hd{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:7px}
.i46-sym{display:flex;align-items:baseline;gap:6px;font:800 15px/1 var(--mono);color:#fff;letter-spacing:.6px;min-width:0}
.i46-sym small{font:600 9.5px/1 var(--mono);color:var(--mut);letter-spacing:.2px}
.i46-vote{font:800 9.5px/1 var(--mono);letter-spacing:1px;padding:3px 7px;border-radius:4px;white-space:nowrap}
.i46-vote.long{color:#00ff88;background:rgba(0,255,136,0.12);border:1px solid rgba(0,255,136,0.5);box-shadow:0 0 10px rgba(0,255,136,0.2)}
.i46-vote.short{color:#ff5aa0;background:rgba(255,42,133,0.12);border:1px solid rgba(255,42,133,0.55);box-shadow:0 0 10px rgba(255,42,133,0.22)}
.i46-vote.neutral{color:#8fc6d8;background:rgba(90,150,175,0.1);border:1px solid rgba(110,170,195,0.38)}
.i46-vote.band{color:#00ff88;background:rgba(0,255,136,0.12);border:1px solid rgba(0,255,136,0.5)}
.i46-vote.clear{color:#00f0ff;background:rgba(0,240,255,0.09);border:1px solid rgba(0,240,255,0.45)}
.i46-vote.veto{color:#ff5aa0;background:rgba(255,42,133,0.14);border:1px solid rgba(255,42,133,0.6);box-shadow:0 0 10px rgba(255,42,133,0.25)}
.i46-tf{font:800 9px/1 var(--mono);padding:2px 5px;border-radius:3px;color:#d9a6ff;border:1px solid rgba(200,80,255,0.45);background:rgba(200,80,255,0.1);letter-spacing:.6px}
.i46-mrow{display:flex;align-items:center;justify-content:space-between;gap:6px;font:600 9px/1 var(--mono);color:#6f9a8a;letter-spacing:1px;margin-bottom:3px}
.i46-mrow b{font-size:12px;font-weight:800;letter-spacing:0}
.i46-meter{position:relative;height:9px;border-radius:5px;background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.06);margin:2px 0 2px}
.i46-meter .fill{position:absolute;top:1px;bottom:1px;border-radius:4px}
.i46-meter .fill.pos{background:linear-gradient(90deg,rgba(0,240,255,0.7),#00ff88);box-shadow:0 0 9px rgba(0,255,136,0.6)}
.i46-meter .fill.neg{background:linear-gradient(270deg,rgba(200,80,255,0.7),#ff2a85);box-shadow:0 0 9px rgba(255,42,133,0.6)}
.i46-meter .zero{position:absolute;left:50%;top:-3px;bottom:-3px;width:1px;background:rgba(255,255,255,0.55)}
.i46-meter .tk{position:absolute;top:-2px;bottom:-2px;width:1px;background:rgba(255,210,74,0.75)}
.i46-meter .dot{position:absolute;top:50%;width:7px;height:7px;border-radius:50%;background:#fff;transform:translate(-50%,-50%);box-shadow:0 0 8px #fff}
.i46-scale{display:flex;justify-content:space-between;font:600 8px/1 var(--mono);color:#4f7568;margin-bottom:7px;padding:0 1px}
.i46-lean{font:700 9.5px/1 var(--mono);letter-spacing:.8px}
.i46-tele{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:5px}
.i46-tele div{padding:4px 6px;border-radius:5px;background:rgba(255,255,255,0.028);border:1px solid rgba(255,255,255,0.05);min-width:0}
.i46-tele span{display:block;font:700 8px/1.2 var(--mono);letter-spacing:1px;color:#6f9a8a;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.i46-tele b span{display:inline;letter-spacing:0}.i46-tele b{display:block;margin-top:2px;font:800 11px/1.15 var(--mono);color:#e6fff3;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.i46-ud{display:grid;grid-template-columns:1fr 1fr;gap:5px;margin-bottom:7px}
.i46-ud div{display:flex;align-items:center;justify-content:space-between;padding:4px 7px;border-radius:5px;font:800 12px/1 var(--mono);font-variant-numeric:tabular-nums}
.i46-ud .u{color:#00ff88;background:rgba(0,255,136,0.07);border:1px solid rgba(0,255,136,0.25)}
.i46-ud .d{color:#ff5aa0;background:rgba(255,42,133,0.07);border:1px solid rgba(255,42,133,0.28)}
.i46-ud span{font:700 8.5px/1 var(--mono);letter-spacing:1px;opacity:.8}
.i46-foot{display:flex;justify-content:space-between;gap:6px;margin-top:6px;font:600 9px/1.2 var(--mono);color:var(--mut)}
.pi-switch{padding:3px;border-radius:8px;background:rgba(3,8,7,0.8);border:1px solid rgba(0,240,255,0.14)}
.in-card{border-radius:10px;border-color:rgba(0,255,136,0.15);background:linear-gradient(180deg,rgba(6,15,13,0.9),rgba(3,8,7,0.94))}
.in-h{letter-spacing:1.3px}
@media (max-width:1300px){.i46-poly{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:1100px){.i46-perps{grid-template-columns:repeat(2,minmax(0,1fr))}.i46-strip{grid-template-columns:1fr}}

/* ---- GB-48 morning brief HUD ---- */
.mb48{display:flex;flex-direction:column;gap:9px;font-variant-numeric:tabular-nums;min-width:0}
.mb48-pills{display:flex;align-items:center;gap:5px;flex-wrap:wrap}
.mb48-pill{font:700 9.5px/1 var(--mono);letter-spacing:.8px;padding:3px 7px;border-radius:4px;border:1px solid rgba(0,240,255,0.32);color:#bff6ff;background:rgba(0,240,255,0.07);white-space:nowrap}
.mb48-pill.next{border-color:rgba(200,80,255,0.4);color:#e3c2ff;background:rgba(200,80,255,0.08)}
.mb48-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px}
.mb48-kpi{position:relative;padding:6px 8px 6px 10px;border-radius:7px;border:1px solid rgba(0,240,255,0.14);background:linear-gradient(180deg,rgba(7,18,17,0.9),rgba(4,9,10,0.95));overflow:hidden;min-width:0}
.mb48-kpi::before{content:"";position:absolute;left:0;top:0;bottom:0;width:2px;background:var(--cyn);box-shadow:0 0 8px rgba(0,240,255,0.6)}
.mb48-kpi.k-ok::before{background:var(--grn);box-shadow:0 0 8px rgba(0,255,136,0.6)}
.mb48-kpi.k-bad::before{background:var(--mag);box-shadow:0 0 8px rgba(255,42,133,0.6)}
.mb48-kpi.k-amb::before{background:var(--amb);box-shadow:0 0 8px rgba(255,184,0,0.6)}
.mb48-kpi span{display:block;font:700 8.5px/1.2 var(--mono);letter-spacing:1px;color:var(--mut);text-transform:uppercase;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mb48-kpi b{display:block;margin-top:3px;font:800 17px/1.1 var(--mono);color:#eafff6;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mb48-kpi b.small{font-size:12px;line-height:1.45}
.mb48-kpi b.up{color:var(--grn)}.mb48-kpi b.amb{color:var(--amb)}
.mb48-sec{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-top:1px}
.mb48-sec .t{font:700 9.5px/1 var(--mono);letter-spacing:1.4px;color:#9fe9d0;text-transform:uppercase}
.mb48-sec .s{font:600 9px/1 var(--mono);color:var(--mut);letter-spacing:.5px}
.mb48-rej{display:flex;flex-direction:column;gap:4px}
.mb48-rrow{display:grid;grid-template-columns:104px minmax(0,1fr) 86px;align-items:center;gap:8px;font:600 10.5px/1.2 var(--mono)}
.mb48-rrow .nm{color:#cfe6dd;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mb48-rrow.top .nm{color:#ffd1e6}
.mb48-track{position:relative;height:7px;border-radius:4px;background:rgba(255,255,255,0.05);border:1px solid rgba(0,240,255,0.08);overflow:hidden}
.mb48-fill{position:absolute;left:0;top:0;bottom:0;border-radius:4px;background:linear-gradient(90deg,rgba(0,240,255,0.55),rgba(0,240,255,0.95));box-shadow:0 0 8px rgba(0,240,255,0.45)}
.mb48-rrow.top .mb48-fill{background:linear-gradient(90deg,rgba(255,42,133,0.6),rgba(255,42,133,1));box-shadow:0 0 9px rgba(255,42,133,0.55)}
.mb48-rrow.mid .mb48-fill{background:linear-gradient(90deg,rgba(255,184,0,0.5),rgba(255,184,0,0.95));box-shadow:0 0 8px rgba(255,184,0,0.4)}
.mb48-rrow .ct{text-align:right;color:#eafff6;white-space:nowrap}
.mb48-rrow .ct i{font-style:normal;color:var(--mut)}
.mb48-cands{display:flex;flex-direction:column;gap:4px;min-width:0}
.mb48-chd,.mb48-crow{display:grid;grid-template-columns:22px minmax(0,1fr) repeat(var(--mc,5),minmax(42px,auto)) minmax(96px,auto);align-items:center;column-gap:6px}
.mb48-chd{padding:0 7px 1px;font:700 8.5px/1 var(--mono);letter-spacing:.9px;color:var(--mut);text-align:right}
.mb48-chd span:nth-child(2){text-align:left}
.mb48-crow{padding:5px 7px;border-radius:6px;background:rgba(6,14,14,0.75);border:1px solid rgba(0,240,255,0.09);font:600 10.5px/1.25 var(--mono);color:#dff3ea;text-align:right;min-width:0}
.mb48-crow.best{background:linear-gradient(90deg,rgba(0,240,255,0.11),rgba(6,14,14,0.8));border-color:rgba(0,240,255,0.32)}
.mb48-crow .rk{text-align:center;color:var(--mut)}
.mb48-crow.best .rk{color:var(--cyn);font-weight:800}
.mb48-crow .st{text-align:left;min-width:0;overflow:hidden}
.mb48-crow .st>div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mb48-crow .vd{text-align:right}
.mb48-crow .m{white-space:nowrap}
.mb48-tbl th{font:700 8.5px/1 var(--mono);letter-spacing:.9px;color:var(--mut);text-align:right;padding:2px 5px 3px;white-space:nowrap}
.mb48-tbl th.l{text-align:left}
.mb48-tbl td{padding:5px 5px;text-align:right;color:#dff3ea;background:rgba(6,14,14,0.75);border-top:1px solid rgba(0,240,255,0.09);border-bottom:1px solid rgba(0,240,255,0.09);white-space:nowrap;vertical-align:middle}
.mb48-tbl td:first-child{border-left:1px solid rgba(0,240,255,0.09);border-radius:6px 0 0 6px;text-align:center;color:var(--mut);width:26px}
.mb48-tbl td:last-child{border-right:1px solid rgba(0,240,255,0.09);border-radius:0 6px 6px 0}
.mb48-tbl td.l{text-align:left}
.mb48-tbl tr.best td{background:linear-gradient(90deg,rgba(0,240,255,0.11),rgba(6,14,14,0.8));border-color:rgba(0,240,255,0.32)}
.mb48-tbl tr.best td:first-child{color:var(--cyn);font-weight:800}
.mb48-name{color:#fff;font-weight:700}
.mb48-coin{display:inline-block;margin-left:5px;padding:1px 5px;border-radius:3px;font-size:9px;letter-spacing:.6px;color:#bff6ff;border:1px solid rgba(0,240,255,0.35);background:rgba(0,240,255,0.08)}
.mb48-best{display:inline-block;margin-left:5px;padding:1px 5px;border-radius:3px;font-size:8.5px;letter-spacing:.8px;color:#04120c;background:var(--cyn);font-weight:800;box-shadow:0 0 8px rgba(0,240,255,0.5)}
.mb48-sub{display:block;margin-top:2px;font-size:8.5px;line-height:1.35;color:var(--mut);font-weight:600;letter-spacing:.2px;white-space:normal;overflow-wrap:anywhere}
.mb48-vd{display:inline-block;padding:2px 6px;border-radius:4px;font:800 8.5px/1.2 var(--mono);letter-spacing:.6px;white-space:nowrap}
.mb48-vd.rej{color:#ff8fb8;border:1px solid rgba(255,42,133,0.5);background:rgba(255,42,133,0.1)}
.mb48-vd.ok{color:#04120c;background:var(--grn);box-shadow:0 0 8px rgba(0,255,136,0.45)}
.mb48-pos{color:var(--grn)}.mb48-neg{color:#ff6b9a}
.mb48-foot{padding:6px 9px;border-radius:6px;border:1px solid rgba(0,255,136,0.16);background:rgba(0,255,136,0.04);font:600 10.5px/1.45 var(--mono);color:#b9d6cb}
.mb48-foot b{color:#eafff6}
.mb48-scroll{overflow-x:auto;max-width:100%}
@media (max-width:520px){.mb48-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.mb48-rrow{grid-template-columns:84px minmax(0,1fr) 78px}}

/* GB-49: Telemetry & Sleeve Slots + Risk Guardrails cockpit */
.g49{display:flex;flex-direction:column;gap:9px;font-variant-numeric:tabular-nums;min-width:0}
.g49-hd{display:flex;align-items:center;gap:5px;flex-wrap:wrap;justify-content:flex-end}
.g49-pill{font:700 9.5px/1 var(--mono);letter-spacing:.8px;padding:3px 7px;border-radius:4px;border:1px solid rgba(0,240,255,0.32);color:#bff6ff;background:rgba(0,240,255,0.07);white-space:nowrap}
.g49-pill.ok{border-color:rgba(0,255,136,0.45);color:#7dffbe;background:rgba(0,255,136,0.08)}
.g49-pill.warn{border-color:rgba(255,184,0,0.5);color:#ffd36b;background:rgba(255,184,0,0.09)}
.g49-pill.bad{border-color:rgba(255,42,133,0.55);color:#ff8fb8;background:rgba(255,42,133,0.1)}
.g49-pill.pur{border-color:rgba(200,80,255,0.4);color:#e3c2ff;background:rgba(200,80,255,0.08)}
.g49-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px}
.g49-kpi{position:relative;padding:6px 8px 6px 10px;border-radius:7px;border:1px solid rgba(0,240,255,0.14);background:linear-gradient(180deg,rgba(7,18,17,0.9),rgba(4,9,10,0.95));overflow:hidden;min-width:0}
.g49-kpi::before{content:"";position:absolute;left:0;top:0;bottom:0;width:2px;background:var(--cyn);box-shadow:0 0 8px rgba(0,240,255,0.6)}
.g49-kpi.k-ok::before{background:var(--grn);box-shadow:0 0 8px rgba(0,255,136,0.6)}
.g49-kpi.k-bad::before{background:var(--mag);box-shadow:0 0 8px rgba(255,42,133,0.6)}
.g49-kpi.k-amb::before{background:var(--amb);box-shadow:0 0 8px rgba(255,184,0,0.6)}
.g49-kpi span{display:block;font:700 8.5px/1.2 var(--mono);letter-spacing:1px;color:var(--mut);text-transform:uppercase;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g49-kpi b{display:block;margin-top:3px;font:800 17px/1.1 var(--mono);color:#eafff6;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g49-kpi b.small{font-size:13px;line-height:1.4}
.g49-kpi b.up{color:var(--grn)}.g49-kpi b.amb{color:var(--amb)}.g49-kpi b.neg{color:#ff6b9a}.g49-kpi b.cyn{color:var(--cyn)}
.g49-sec{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-top:1px}
.g49-sec .t{font:700 9.5px/1 var(--mono);letter-spacing:1.4px;color:#9fe9d0;text-transform:uppercase}
.g49-sec .s{font:600 9px/1 var(--mono);color:var(--mut);letter-spacing:.5px;white-space:nowrap}
.g49-sl{display:flex;flex-direction:column;gap:6px}
.g49-srow{padding:6px 8px 7px;border-radius:6px;background:rgba(6,14,14,0.75);border:1px solid rgba(0,240,255,0.09);min-width:0}
.g49-srow.over{border-color:rgba(255,184,0,0.38);background:linear-gradient(90deg,rgba(255,184,0,0.07),rgba(6,14,14,0.8))}
.g49-stop{display:flex;align-items:center;justify-content:space-between;gap:6px;font:700 10.5px/1.2 var(--mono);color:#dff3ea}
.g49-stop .l{display:flex;align-items:center;gap:6px;min-width:0;white-space:nowrap}
.g49-stop .r{display:flex;align-items:center;gap:8px;white-space:nowrap;font-weight:600}
.g49-stop .r i{font-style:normal;color:var(--mut)}
.g49-nm.perps{color:#7dffbe}.g49-nm.poly{color:#bff6ff}
.g49-segs{display:flex;gap:3px;margin-top:6px;height:9px}
.g49-seg{flex:1 1 0;border-radius:3px;background:rgba(255,255,255,0.05);border:1px solid rgba(0,240,255,0.1)}
.g49-seg.on.perps{background:linear-gradient(90deg,rgba(0,255,136,0.55),rgba(0,255,136,0.95));border-color:transparent;box-shadow:0 0 8px rgba(0,255,136,0.45)}
.g49-seg.on.poly{background:linear-gradient(90deg,rgba(0,240,255,0.55),rgba(0,240,255,0.95));border-color:transparent;box-shadow:0 0 8px rgba(0,240,255,0.45)}
.g49-seg.on.over{background:linear-gradient(90deg,rgba(255,184,0,0.55),rgba(255,184,0,0.98));border-color:transparent;box-shadow:0 0 8px rgba(255,184,0,0.5)}
.g49-seg.cap{border-left:2px solid rgba(255,255,255,0.35)}
.g49-ssub{margin-top:5px;font:600 9px/1.3 var(--mono);color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g49-ssub b{color:#cfe6dd;font-weight:700}
.g49-gg{display:flex;flex-direction:column;gap:6px}
.g49-grow{display:grid;grid-template-columns:118px minmax(0,1fr) 118px 52px;align-items:center;gap:7px;font:600 10.5px/1.2 var(--mono)}
.g49-grow .nm{color:#cfe6dd;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g49-grow .nm small{display:block;font:600 8.5px/1.2 var(--mono);color:var(--mut);letter-spacing:.3px;margin-top:2px}
.g49-track{position:relative;height:7px;border-radius:4px;background:rgba(255,255,255,0.05);border:1px solid rgba(0,240,255,0.08);overflow:hidden}
.g49-fill{position:absolute;left:0;top:0;bottom:0;border-radius:4px;background:linear-gradient(90deg,rgba(0,255,136,0.5),rgba(0,255,136,0.95));box-shadow:0 0 8px rgba(0,255,136,0.4)}
.g49-fill.warn{background:linear-gradient(90deg,rgba(255,184,0,0.5),rgba(255,184,0,0.95));box-shadow:0 0 8px rgba(255,184,0,0.4)}
.g49-fill.bad{background:linear-gradient(90deg,rgba(255,42,133,0.6),rgba(255,42,133,1));box-shadow:0 0 9px rgba(255,42,133,0.55)}
.g49-grow .vl{text-align:right;color:#eafff6;white-space:nowrap}
.g49-grow .vl i{font-style:normal;color:var(--mut)}
.g49-st{justify-self:end;display:inline-block;padding:2px 5px;border-radius:4px;font:800 8.5px/1.2 var(--mono);letter-spacing:.6px;white-space:nowrap}
.g49-st.OK{color:#7dffbe;border:1px solid rgba(0,255,136,0.45);background:rgba(0,255,136,0.08)}
.g49-st.WARN{color:#ffd36b;border:1px solid rgba(255,184,0,0.5);background:rgba(255,184,0,0.09)}
.g49-st.TRIPPED{color:#04120c;background:var(--mag);box-shadow:0 0 8px rgba(255,42,133,0.45)}
.g49-locks{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:5px}
.g49-lock{display:flex;align-items:center;justify-content:space-between;gap:6px;padding:5px 8px;border-radius:6px;background:rgba(6,14,14,0.75);border:1px solid rgba(0,240,255,0.09);font:600 10px/1.2 var(--mono);min-width:0}
.g49-lock .k{color:var(--mut);letter-spacing:.8px;font-size:9px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g49-lock .v{display:flex;align-items:center;gap:5px;white-space:nowrap}
.g49-lock .v b{color:#eafff6}
.g49-foot{padding:6px 9px;border-radius:6px;border:1px solid rgba(0,255,136,0.16);background:rgba(0,255,136,0.04);font:600 10px/1.45 var(--mono);color:#b9d6cb;overflow-wrap:anywhere}
.g49-foot.warn{border-color:rgba(255,184,0,0.3);background:rgba(255,184,0,0.05)}
.g49-foot b{color:#eafff6}
.g49-foot .amb{color:var(--amb)}
@media (max-width:520px){.g49-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.g49-grow{grid-template-columns:92px minmax(0,1fr) 100px 48px}.g49-locks{grid-template-columns:1fr}}

/* GB-50 Scorecard + Heartbeats & Loss Memory cockpit */
.g50{display:flex;flex-direction:column;gap:8px;min-width:0}
.gb81-slot{display:contents}
.g50 .g49-kpis{gap:6px}
.g50-sl{display:flex;flex-direction:column;gap:6px}
.g50-srow{padding:6px 8px 6px;border-radius:6px;background:rgba(6,14,14,0.75);border:1px solid rgba(0,240,255,0.09);min-width:0}
.g50-stop{display:flex;align-items:center;justify-content:space-between;gap:6px;font:700 10.5px/1.2 var(--mono);color:#dff3ea}
.g50-stop .l{display:flex;align-items:center;gap:6px;min-width:0;white-space:nowrap}
.g50-stop .r{display:flex;align-items:center;gap:8px;white-space:nowrap;font-weight:600}
.g50-stop .r i,.g50-ssub i{font-style:normal;color:var(--mut)}
.g50-track{position:relative;height:8px;border-radius:4px;background:rgba(255,255,255,0.05);border:1px solid rgba(0,240,255,0.08);overflow:hidden;margin-top:6px}
.g50-fill{position:absolute;left:0;top:0;bottom:0;border-radius:4px}
.g50-fill.perps{background:linear-gradient(90deg,rgba(0,255,136,0.5),rgba(0,255,136,0.95));box-shadow:0 0 8px rgba(0,255,136,0.45)}
.g50-fill.poly{background:linear-gradient(90deg,rgba(0,240,255,0.5),rgba(0,240,255,0.95));box-shadow:0 0 8px rgba(0,240,255,0.45)}
.g50-fill.memes{background:linear-gradient(90deg,rgba(200,80,255,0.5),rgba(200,80,255,0.95))}
.g50-fill.tot{background:linear-gradient(90deg,rgba(200,80,255,0.5),rgba(0,240,255,0.95));box-shadow:0 0 8px rgba(0,240,255,0.4)}
.g50-mid{position:absolute;left:50%;top:0;bottom:0;width:1px;background:rgba(255,255,255,0.35)}
.g50-ssub{margin-top:5px;display:flex;justify-content:space-between;gap:8px;font:600 9px/1.3 var(--mono);color:var(--mut);white-space:nowrap;overflow:hidden}
.g50-ssub b{color:#cfe6dd;font-weight:700}
.g50-pos{color:var(--grn)!important}.g50-neg{color:#ff6b9a!important}
.g50-edge{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:5px}
.g50-e{padding:5px 8px;border-radius:6px;background:rgba(6,14,14,0.75);border:1px solid rgba(0,240,255,0.09);min-width:0;font:600 10px/1.25 var(--mono)}
.g50-e span{display:block;font:700 8.5px/1.2 var(--mono);letter-spacing:1px;color:var(--mut);text-transform:uppercase}
.g50-e b{display:block;margin-top:2px;font:800 12.5px/1.2 var(--mono);color:#eafff6;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g50-e small{display:block;margin-top:1px;font:600 8.5px/1.25 var(--mono);color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g50-coins{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:5px}
.g50-coin{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:6px;padding:4px 7px;border-radius:5px;background:rgba(6,14,14,0.75);border:1px solid rgba(0,240,255,0.09);font:600 10px/1.2 var(--mono);min-width:0}
.g50-coin .s{color:#fff;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g50-coin .s small{display:block;color:var(--mut);font-weight:600;font-size:8.5px;margin-top:1px}
.g50-coin .v{white-space:nowrap;font-weight:700}
.g50-hb{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:5px}
.g50-ag{display:grid;grid-template-columns:auto minmax(0,1fr) auto;align-items:center;gap:7px;padding:5px 8px;border-radius:6px;background:rgba(6,14,14,0.75);border:1px solid rgba(0,240,255,0.09);font:600 10.5px/1.2 var(--mono);min-width:0}
.g50-ag.aging{border-color:rgba(255,184,0,0.38)}
.g50-ag.stale,.g50-ag.unknown{border-color:rgba(255,42,133,0.45);background:linear-gradient(90deg,rgba(255,42,133,0.08),rgba(6,14,14,0.8))}
.g50-dot{width:8px;height:8px;border-radius:50%;background:var(--grn);box-shadow:0 0 8px rgba(0,255,136,0.85);flex:none}
.g50-dot.aging{background:var(--amb);box-shadow:0 0 8px rgba(255,184,0,0.85)}
.g50-dot.stale,.g50-dot.unknown{background:var(--mag);box-shadow:0 0 8px rgba(255,42,133,0.85)}
.g50-ag .n{min-width:0;overflow:hidden}
.g50-ag .n b{display:block;color:#fff;font-weight:700;letter-spacing:.6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g50-ag .n small{display:block;color:var(--mut);font-size:8.5px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:1px}
.g50-ag .a{font-weight:800;color:#7dffbe;white-space:nowrap}
.g50-ag.aging .a{color:#ffd36b}.g50-ag.stale .a,.g50-ag.unknown .a{color:#ff8fb8}
.g50-list{display:flex;flex-direction:column;gap:4px;min-width:0}
.g50-cd{display:grid;grid-template-columns:auto minmax(0,1fr) auto;align-items:center;gap:7px;padding:5px 8px;border-radius:6px;background:linear-gradient(90deg,rgba(255,184,0,0.08),rgba(6,14,14,0.8));border:1px solid rgba(255,184,0,0.35);font:600 10px/1.25 var(--mono);min-width:0}
.g50-side{display:inline-block;padding:2px 5px;border-radius:4px;font:800 8.5px/1.2 var(--mono);letter-spacing:.6px}
.g50-side.LONG{color:#7dffbe;border:1px solid rgba(0,255,136,0.45);background:rgba(0,255,136,0.08)}
.g50-side.SHORT{color:#ff8fb8;border:1px solid rgba(255,42,133,0.5);background:rgba(255,42,133,0.1)}
.g50-slv{display:inline-block;padding:2px 5px;border-radius:4px;font:800 8.5px/1.2 var(--mono);letter-spacing:.6px;white-space:nowrap}
.g50-slv.POLY{color:#bff6ff;border:1px solid rgba(0,240,255,0.55);background:rgba(0,240,255,0.10);box-shadow:0 0 6px rgba(0,240,255,0.25)}
.g50-slv.PERPS{color:#ffd36b;border:1px solid rgba(255,184,0,0.55);background:rgba(255,184,0,0.10)}
.g50-cd.poly{background:linear-gradient(90deg,rgba(0,240,255,0.08),rgba(6,14,14,0.8));border-color:rgba(0,240,255,0.35)}
.g50-cd.poly .t{color:#8ff4ff}
.g50-cd .m .g50-side{margin:0 2px}
.g50-cd .m{min-width:0;overflow:hidden}
.g50-cd .m b{color:#fff}
.g50-cd .m small{display:block;color:var(--mut);font-size:8.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g50-cd .t{text-align:right;color:#ffd36b;font-weight:800;white-space:nowrap}
.g50-cd .t small{display:block;color:var(--mut);font-weight:600;font-size:8.5px}
.g50-ls{display:grid;grid-template-columns:auto minmax(0,1fr) auto;align-items:start;gap:7px;padding:4px 8px;border-radius:6px;background:rgba(255,42,133,0.05);border:1px solid rgba(255,42,133,0.18);font:600 9.5px/1.3 var(--mono);color:#e8c9d6;min-width:0}
.g50-ls .sl{display:inline-block;padding:1px 5px;border-radius:3px;font-size:8px;letter-spacing:.6px;font-weight:800;margin-top:1px}
.g50-ls .sl.PERPS{color:#7dffbe;border:1px solid rgba(0,255,136,0.4)}
.g50-ls .sl.PREDICTION{color:#bff6ff;border:1px solid rgba(0,240,255,0.35)}
.g50-ls .x{min-width:0}
.g50-ls .x b{color:#fff}
.g50-ls .x span{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#d9b3c3}
.g50-ls .tm{color:var(--mut);white-space:nowrap;font-size:8.5px;margin-top:1px}
.g50-clear{display:flex;align-items:center;gap:8px;padding:7px 9px;border-radius:6px;border:1px solid rgba(0,255,136,0.22);background:rgba(0,255,136,0.05);font:700 10px/1.3 var(--mono);letter-spacing:.8px;color:#7dffbe}
.g50-scroll{max-height:150px;overflow-y:auto;overflow-x:hidden;padding-right:2px}
@media (max-width:520px){.g50-edge{grid-template-columns:repeat(2,minmax(0,1fr))}.g50-coins{grid-template-columns:repeat(2,minmax(0,1fr))}}
/* GB-51 Kill & Trade Feed + Live Dispatches sidebar HUD */
.g51-seg{gap:2px;padding:3px;border-radius:7px;background:rgba(3,8,7,0.85);border:1px solid rgba(0,240,255,0.16);flex-wrap:nowrap}
.g51-seg .chip{border-color:transparent;background:transparent;border-radius:5px;padding:3px 7px;font-size:9.5px;letter-spacing:.7px}
.g51-sum{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr) minmax(0,1.1fr);gap:5px;padding:7px 9px 1px}
.g51-kpi{position:relative;padding:5px 7px 5px 9px;border-radius:6px;border:1px solid rgba(0,240,255,0.14);background:linear-gradient(180deg,rgba(7,18,17,0.9),rgba(4,9,10,0.95));overflow:hidden;min-width:0}
.g51-kpi::before{content:"";position:absolute;left:0;top:0;bottom:0;width:2px;background:var(--cyn);box-shadow:0 0 8px rgba(0,240,255,0.6)}
.g51-kpi.k-ok::before{background:var(--grn);box-shadow:0 0 8px rgba(0,255,136,0.6)}
.g51-kpi.k-bad::before{background:var(--mag);box-shadow:0 0 8px rgba(255,42,133,0.6)}
.g51-kpi span{display:block;font:700 8px/1.2 var(--mono);letter-spacing:.9px;color:var(--mut);text-transform:uppercase;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g51-kpi b{display:block;margin-top:3px;font:800 12.5px/1.1 var(--mono);color:#eafff6;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-variant-numeric:tabular-nums}
.g51-kpi b i{font-style:normal;color:var(--mut);font-weight:600}
.g51-kpi b span{display:inline}.g51-kpi b .w{color:var(--grn)}.g51-kpi b .l{color:#ff6b9a}
.g51-kpi b.up{color:var(--grn)}.g51-kpi b.neg{color:#ff6b9a}
.g51-scroll{gap:5px;scrollbar-width:thin;scrollbar-color:rgba(0,240,255,0.35) transparent}
.g51-card{position:relative;padding:6px 8px 6px 11px;border-radius:6px;background:rgba(6,14,14,0.78);border:1px solid rgba(0,240,255,0.09);min-width:0;overflow:hidden;flex:none}
.g51-card::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--dim)}
.g51-card.win{background:linear-gradient(90deg,rgba(0,255,136,0.07),rgba(6,14,14,0.8) 60%)}
.g51-card.win::before{background:var(--grn);box-shadow:0 0 8px rgba(0,255,136,0.75)}
.g51-card.loss{background:linear-gradient(90deg,rgba(255,42,133,0.07),rgba(6,14,14,0.8) 60%)}
.g51-card.loss::before{background:var(--mag);box-shadow:0 0 8px rgba(255,42,133,0.75)}
.g51-card.c-grn::before{background:var(--grn);box-shadow:0 0 8px rgba(0,255,136,0.7)}
.g51-card.c-mag::before{background:var(--mag);box-shadow:0 0 8px rgba(255,42,133,0.7)}
.g51-card.c-cyn::before{background:var(--cyn);box-shadow:0 0 8px rgba(0,240,255,0.7)}
.g51-card.c-vio::before{background:#c850ff;box-shadow:0 0 8px rgba(200,80,255,0.6)}
.g51-card.c-amb::before{background:var(--amb);box-shadow:0 0 8px rgba(255,184,0,0.65)}
.g51-top{display:flex;align-items:center;justify-content:space-between;gap:8px;min-width:0}
.g51-l{display:flex;align-items:center;gap:5px;min-width:0;font:700 11px/1.2 var(--mono);color:#fff}
.g51-sym{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;letter-spacing:.3px}
.g51-sym small{color:var(--mut);font-weight:600;font-size:9px;margin-left:3px}
.g51-r{display:flex;align-items:baseline;gap:6px;white-space:nowrap;font-variant-numeric:tabular-nums}
.g51-pnl{font:800 12.5px/1 var(--mono)}.g51-pnl.up{color:var(--grn)}.g51-pnl.dn{color:#ff4d94}
.g51-ret{font:700 9.5px/1 var(--mono);color:var(--mut);min-width:46px;text-align:right}
.g51-ret.up{color:rgba(0,255,136,0.75)}.g51-ret.dn{color:rgba(255,77,148,0.8)}
.g51-bot{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-top:4px;font:600 9.5px/1.3 var(--mono);color:var(--mut);min-width:0}
.g51-tele{min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-variant-numeric:tabular-nums}
.g51-tele b{color:#cfe6dd;font-weight:700}
.g51-meta{display:flex;align-items:center;gap:6px;white-space:nowrap;flex:none}
.g51-xr{display:inline-block;padding:1px 5px;border-radius:3px;font:800 8.5px/1.3 var(--mono);letter-spacing:.6px;border:1px solid rgba(0,240,255,0.25);color:#bff6ff;background:rgba(0,240,255,0.06)}
.g51-xr.win{border-color:rgba(0,255,136,0.35);color:#7dffbe;background:rgba(0,255,136,0.07)}
.g51-xr.loss{border-color:rgba(255,42,133,0.38);color:#ff8fb8;background:rgba(255,42,133,0.08)}
.g51-xr.amb{border-color:rgba(255,184,0,0.4);color:#ffd36b;background:rgba(255,184,0,0.07)}
.g51-tm{color:var(--dim);font-size:9px;letter-spacing:.3px}
.g51-ab{display:inline-block;font:800 9px/1 var(--mono);letter-spacing:.6px;padding:2px 5px;border-radius:3px;white-space:nowrap}
.g51-ab.c-grn{background:rgba(0,255,136,0.16);color:var(--grn)}
.g51-ab.c-mag{background:rgba(255,42,133,0.16);color:#ff6b9a}
.g51-ab.c-cyn{background:rgba(0,240,255,0.14);color:var(--cyn)}
.g51-ab.c-vio{background:rgba(200,80,255,0.15);color:#dfa3ff}
.g51-ab.c-amb{background:rgba(255,184,0,0.14);color:#ffd36b}
.g51-ab.c-dim{background:rgba(255,255,255,0.06);color:var(--mut)}
.g51-msg{margin-top:3px;font:500 10px/1.4 var(--mono);color:#b7d9ca;overflow-wrap:anywhere;word-break:normal}
.g51-msg b{color:#eafff6;font-weight:700}
.g51-msg .q{color:#8fb8aa}
.g51-side{font:700 9px/1 var(--mono);color:#9fe9d0;letter-spacing:.5px}

/* GB-52: PAPER-only SETTLE control on open Perps cards */
.hud-sub .stl52{margin-left:auto;display:inline-flex;align-items:center;gap:4px;flex:none;height:18px}
.stl52 button{font:800 9px/1 var(--mono);letter-spacing:.9px;height:18px;padding:0 8px;border-radius:999px;cursor:pointer;white-space:nowrap;transition:background .15s,border-color .15s,box-shadow .15s,color .15s}
.stl52 .stl52-go{color:#c9b27a;background:rgba(255,184,0,0.05);border:1px solid rgba(255,184,0,0.32);box-shadow:inset 0 0 8px rgba(255,184,0,0.05)}
.stl52 .stl52-go:hover{color:#fff;border-color:rgba(255,42,133,0.75);background:linear-gradient(90deg,rgba(255,184,0,0.22),rgba(255,42,133,0.22));box-shadow:0 0 10px rgba(255,42,133,0.35)}
.stl52 .stl52-ok{color:#1a0800;border:1px solid #ffb800;background:linear-gradient(90deg,#ffc233,#ff4f96);box-shadow:0 0 12px rgba(255,42,133,0.55),0 0 4px rgba(255,184,0,0.8);animation:stl52pulse 1.2s ease-in-out infinite}
.stl52 .stl52-x{color:#c8d6e5;padding:0 7px;background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.24)}
.stl52 .stl52-x:hover{color:#fff;border-color:rgba(0,240,255,0.6);box-shadow:0 0 8px rgba(0,240,255,0.3)}
.stl52 .stl52-busy{color:#00f0ff;cursor:default;background:rgba(0,240,255,0.08);border:1px solid rgba(0,240,255,0.45)}
.stl52 .stl52-err{color:#ff6b9a;cursor:default;background:rgba(255,42,133,0.10);border:1px solid rgba(255,42,133,0.6);max-width:150px;overflow:hidden;text-overflow:ellipsis}
@keyframes stl52pulse{0%,100%{filter:brightness(1)}50%{filter:brightness(1.18)}}
/* GB-53: header second row — market ticker, PAPER soak progress, desk pulse */
.brand-grp.gb53-brand{flex-direction:column;align-items:flex-start;justify-content:center;gap:6px;flex:1 1 100%;min-width:0}
.gb53-row1{display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0}
.gb53-strip{display:flex;align-items:center;gap:5px;flex-wrap:wrap;max-width:100%;min-width:0;font-family:var(--mono);font-variant-numeric:tabular-nums}
.gb53-ticks,.gb53-soak,.gb53-pulse{display:inline-flex;align-items:center;gap:0;height:24px;border-radius:6px;border:1px solid rgba(0,240,255,0.14);background:linear-gradient(180deg,rgba(8,20,19,0.92),rgba(4,10,10,0.95));box-shadow:inset 0 1px 0 rgba(255,255,255,0.03);white-space:nowrap;overflow:hidden;max-width:100%}
.gb53-soak{border-color:rgba(0,255,136,0.18)}
.gb53-pulse{border-color:rgba(200,80,255,0.18)}
.gb53-lbl{padding:0 7px 0 8px;font:700 8.5px/24px var(--mono);letter-spacing:1.3px;color:#6f9a8a;border-right:1px solid rgba(255,255,255,0.06);height:100%}
.gb53-tk{display:inline-flex;align-items:baseline;gap:4px;padding:0 6px;height:100%;line-height:24px;border-right:1px solid rgba(255,255,255,0.05)}
.gb53-tk:last-child{border-right:0}
.gb53-tk b{font:800 9.5px/24px var(--mono);letter-spacing:.8px;color:#9fe9ff}
.gb53-tk .p{font:700 11px/24px var(--mono);color:#eafff6}
.gb53-tk .c{font:700 9.5px/24px var(--mono)}
.gb53-tk .c.up{color:var(--grn)}.gb53-tk .c.dn{color:var(--mag)}
.gb53-tk.stale .p{color:#7f9a90}
.gb53-pips{display:inline-flex;align-items:center;gap:3px;padding:0 5px 0 7px}
.gb53-pip{width:7px;height:7px;border-radius:50%;border:1px solid rgba(0,255,136,0.45);background:transparent;box-sizing:border-box}
.gb53-pip.on{background:var(--grn);border-color:var(--grn);box-shadow:0 0 7px rgba(0,255,136,0.75)}
.gb53-soak .t{font:800 10px/24px var(--mono);letter-spacing:.6px;color:#d9ffe9;padding-right:6px}
.gb53-soak .t em{font-style:normal;color:var(--grn)}
.gb53-soak .m{font:600 9.5px/24px var(--mono);color:#7fa394;padding:0 7px 0 6px;border-left:1px solid rgba(255,255,255,0.06)}
.gb53-dot{width:7px;height:7px;border-radius:50%;margin:0 6px 0 8px;background:var(--grn);box-shadow:0 0 7px rgba(0,255,136,0.8);flex:none}
.gb53-dot.amb{background:var(--amb);box-shadow:0 0 7px rgba(255,184,0,0.8)}
.gb53-dot.bad{background:var(--mag);box-shadow:0 0 7px rgba(255,42,133,0.8)}
.gb53-pulse .t{font:800 10px/24px var(--mono);letter-spacing:.9px;color:#d9ffe9;padding-right:7px}
.gb53-pulse .u{font:600 9.5px/24px var(--mono);color:#9fb8ad;padding:0 6px;border-left:1px solid rgba(255,255,255,0.06)}
.gb53-pulse .k{font:800 10px/24px var(--mono);color:#9fe9ff;padding:0 8px 0 7px;border-left:1px solid rgba(255,255,255,0.06);letter-spacing:.6px}
@media (max-width:1300px){.gb53-tk{padding:0 6px}.gb53-soak .m{display:none}}

/* GB-53 layout: keep KPI/actions on the right; the brand column owns the empty left area */
@media (min-width:1800px){
.topbar{display:grid;grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"gb53brand gb53kpi" "gb53brand gb53act";align-items:center;column-gap:14px;row-gap:6px}
.topbar>.gb53-brand{grid-area:gb53brand;align-self:stretch}
.topbar>.kpi-strip{grid-area:gb53kpi;justify-self:end}
.topbar>.act-grp{grid-area:gb53act;justify-self:end;margin-left:0}
}
.gb53-brand{width:100%}
@media (max-width:1300px){.topbar{grid-template-columns:minmax(0,1fr);grid-template-areas:"gb53brand" "gb53kpi" "gb53act"}.topbar>.kpi-strip,.topbar>.act-grp{justify-self:start}}

/* GB-53: strip sits on the lower band beside the action buttons, so it may extend past the KPI column start */
.topbar>.gb53-brand{justify-content:space-between}
.gb53-strip{width:max-content;max-width:none;flex-wrap:nowrap}
@media (max-width:1300px){.gb53-strip{width:100%;max-width:100%;flex-wrap:wrap}}

/* GB-65 FUNDAMENTALS · MACRO CALENDAR & NEWS SHOCK */
.i46-fund-grid{display:grid;grid-template-columns:minmax(260px,0.9fr) minmax(0,1.4fr);gap:12px}
@media(max-width:980px){.i46-fund-grid{grid-template-columns:1fr}}
.i46-fund-col{background:rgba(6,14,14,0.78);border:1px solid rgba(0,240,255,0.14);border-radius:8px;padding:10px 12px;display:flex;flex-direction:column;gap:8px;min-width:0}
.i46-fund-hd{display:flex;align-items:center;justify-content:space-between;gap:8px;font:700 10px/1 var(--mono);letter-spacing:1.1px;color:#9fe9d0;text-transform:uppercase}
.i46-fund-pill{display:inline-flex;align-items:center;gap:5px;padding:3px 8px;border-radius:4px;font:700 10px/1 var(--mono);letter-spacing:.8px;white-space:nowrap}
.i46-fund-pill.clear{color:#00ff88;background:rgba(0,255,136,0.1);border:1px solid rgba(0,255,136,0.35)}
.i46-fund-pill.macro{color:#ffb800;background:rgba(255,184,0,0.12);border:1px solid rgba(255,184,0,0.45)}
.i46-fund-pill.shock{color:#ff5aa0;background:rgba(255,42,133,0.14);border:1px solid rgba(255,42,133,0.5)}
.i46-macro-list,.i46-news-list{display:flex;flex-direction:column;gap:6px}
.i46-macro-row{display:grid;grid-template-columns:46px minmax(0,1fr) auto;align-items:center;gap:8px;padding:6px 8px;border-radius:6px;background:rgba(9,20,19,0.75);border:1px solid rgba(0,240,255,0.1);font:600 11px/1.3 var(--mono)}
.i46-macro-row.hot{border-color:rgba(255,184,0,0.45);background:rgba(255,184,0,0.08)}
.i46-mtype{text-align:center;font:800 9.5px/1 var(--mono);padding:3px 5px;border-radius:4px;letter-spacing:.6px;background:rgba(0,240,255,0.1);color:#8beeff;border:1px solid rgba(0,240,255,0.28)}
.i46-mtype.FOMC{background:rgba(200,80,255,0.14);color:#e0aaff;border-color:rgba(200,80,255,0.38)}
.i46-mtype.CPI{background:rgba(255,184,0,0.12);color:#ffd166;border-color:rgba(255,184,0,0.35)}
.i46-mtitle{color:#e6faf2;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.i46-mtitle small{display:block;font-size:10px;color:var(--mut);margin-top:2px}
.i46-mcd{color:#00f0ff;font-weight:800;white-space:nowrap}
.i46-news-row{display:flex;flex-direction:column;gap:4px;padding:7px 9px;border-radius:6px;background:rgba(9,20,19,0.72);border:1px solid rgba(0,240,255,0.09);font:500 11.5px/1.35 var(--mono)}
.i46-news-row.shock{border-color:rgba(255,42,133,0.5);background:rgba(255,42,133,0.09)}
.i46-news-row a{color:#e8fbf4;text-decoration:none}
.i46-news-row a:hover{color:#00f0ff;text-decoration:underline}
.i46-news-meta{display:flex;align-items:center;gap:6px;flex-wrap:wrap;font:600 9.5px/1 var(--mono);color:var(--mut)}
.i46-ctag{padding:2px 5px;border-radius:3px;background:rgba(0,240,255,0.08);border:1px solid rgba(0,240,255,0.22);color:#9ceeff}
.i46-ctag.macro{background:rgba(255,184,0,0.10);border-color:rgba(255,184,0,0.45);color:#ffd166}
.i46-ctag.geo{background:rgba(170,120,255,0.12);border-color:rgba(170,120,255,0.5);color:#c9b3ff}
.i46-cat{padding:2px 5px;border-radius:3px;border:1px solid rgba(255,255,255,0.18);color:var(--mut);letter-spacing:.6px}
.i46-cat.macro{color:#ffd166;border-color:rgba(255,184,0,0.35)}
.i46-cat.world{color:#c9b3ff;border-color:rgba(170,120,255,0.4)}
.i46-cat.crypto{color:#9ceeff;border-color:rgba(0,240,255,0.3)}
.i46-shock-tag{padding:2px 6px;border-radius:3px;background:rgba(255,42,133,0.22);border:1px solid rgba(255,42,133,0.65);color:#ff6ba9;font-weight:800;letter-spacing:.7px}


/* GB-83: [6] QUANT tab (lightweight 2D SVG + CSS bars only; no animation loops) */
.q-wrap{display:flex;flex-direction:column;gap:10px;min-width:0}
.q-head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.q-title{display:flex;align-items:center;gap:8px;font:800 12px/1 var(--mono);letter-spacing:1.2px;color:#eafff6}
.q-title i{width:8px;height:8px;border-radius:50%;background:linear-gradient(135deg,#00ff88,#00f0ff)}
.q-meta{font-size:10.5px;color:var(--mut)}
.q-kpis{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:8px}
.q-kpi{padding:8px 10px;border-radius:7px;background:rgba(6,14,14,0.78);border:1px solid rgba(0,240,255,0.14);min-width:0}
.q-kpi .k{font:700 9px/1.2 var(--mono);letter-spacing:.8px;color:var(--mut);text-transform:uppercase;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.q-kpi .v{font:800 15px/1.3 var(--mono);color:#eafff6;margin-top:3px;overflow-wrap:anywhere}
.q-kpi .s{font:500 9.5px/1.3 var(--mono);color:var(--mut);margin-top:2px}
.q-grid{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,1fr) minmax(0,1.05fr);gap:10px;align-items:start}
.q-col{display:flex;flex-direction:column;gap:10px;min-width:0}
.q-pos{color:#00ff9d}.q-neg{color:#ff6aa6}.q-neu{color:#cfeee4}
.q-svg{display:block;width:100%;height:auto}
.q-legend{display:flex;flex-wrap:wrap;gap:8px;font:600 9.5px/1.3 var(--mono);color:var(--mut);padding:4px 2px 0}
.q-legend span::before{content:"";display:inline-block;width:10px;height:3px;margin-right:4px;vertical-align:middle;background:var(--c,#888)}
.q-stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin-top:6px}
.q-stat{padding:5px 7px;border-radius:5px;background:rgba(0,240,255,0.04);border:1px solid rgba(0,240,255,0.1)}
.q-stat .k{font:700 8.5px/1.2 var(--mono);color:var(--mut);letter-spacing:.6px}
.q-stat .v{font:800 12px/1.3 var(--mono);color:#eafff6}
.q-tbl{width:100%;border-collapse:collapse;font:500 10.5px/1.4 var(--mono)}
.q-tbl th{text-align:right;color:var(--mut);font-weight:700;font-size:9px;letter-spacing:.6px;padding:3px 5px;border-bottom:1px solid rgba(255,255,255,0.08)}
.q-tbl td{text-align:right;padding:3px 5px;color:#cfeee4;border-bottom:1px solid rgba(255,255,255,0.04)}
.q-tbl th:first-child,.q-tbl td:first-child{text-align:left}
.q-sub{font:800 9.5px/1 var(--mono);letter-spacing:1px;color:#7ff7ff;margin:8px 0 4px}
.q-empty{font:500 11px/1.4 var(--mono);color:var(--mut);padding:10px 4px}
.q-lad{display:flex;flex-direction:column;gap:5px}
.q-lrow{display:grid;grid-template-columns:22px 46px minmax(0,1fr) 42px 70px;gap:6px;align-items:center;font:600 10.5px/1.3 var(--mono)}
.q-lrow .rk{color:var(--mut);text-align:right}
.q-lrow .cn{color:#eafff6;font-weight:800}
.q-bar{position:relative;height:12px;border-radius:3px;background:rgba(255,255,255,0.05);overflow:hidden}
.q-bar i{position:absolute;left:0;top:0;bottom:0;border-radius:3px}
.q-bar b{position:absolute;left:50%;top:0;bottom:0;width:1px;background:rgba(255,255,255,0.35)}
.q-lrow .sc{text-align:right;color:#eafff6;font-weight:800}
.q-badge{display:inline-block;padding:2px 5px;border-radius:4px;font:800 9px/1.2 var(--mono);letter-spacing:.5px;border:1px solid rgba(0,255,136,0.35);color:#00ff9d;text-align:center}
.q-badge.elev{border-color:rgba(255,184,0,0.45);color:#ffcf5a}
.q-badge.nobuy{border-color:rgba(255,59,141,0.5);color:#ff6aa6}
.q-badge.band{border-color:rgba(200,80,255,0.5);color:#d9a3ff}
.q-lsub{grid-column:3/6;font:500 9.5px/1.3 var(--mono);color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.q-depth{display:flex;flex-direction:column;gap:7px;max-height:520px;overflow:auto}
.q-mk{padding:6px 8px;border-radius:6px;background:rgba(6,14,14,0.7);border:1px solid rgba(200,80,255,0.16)}
.q-mk-h{display:flex;justify-content:space-between;gap:6px;align-items:center;font:700 10.5px/1.3 var(--mono);color:#eafff6}
.q-mk-kv{display:flex;flex-wrap:wrap;gap:4px 10px;font:500 9.5px/1.4 var(--mono);color:var(--mut);margin:3px 0}
.q-mk-kv b{color:#cfeee4;font-weight:700}
.q-dl{display:grid;grid-template-columns:64px minmax(0,1fr) 70px;gap:5px;align-items:center;font:500 9.5px/1.2 var(--mono);color:var(--mut)}
.q-dl .b{height:7px;border-radius:2px;background:rgba(255,255,255,0.05);overflow:hidden}
.q-dl .b i{display:block;height:100%}
.q-term{max-height:420px;overflow:auto;font:500 10px/1.5 var(--mono);background:rgba(0,0,0,0.35);border:1px solid rgba(0,255,136,0.12);border-radius:6px;padding:6px 8px}
.q-tl{display:grid;grid-template-columns:54px 58px 56px minmax(0,1fr);gap:6px;border-bottom:1px dotted rgba(255,255,255,0.05);padding:2px 0}
.q-tl .t{color:var(--mut)}.q-tl .a{color:#7ff7ff}.q-tl .g{color:#ffcf5a}.q-tl .m{color:#cfeee4;word-break:break-word}
@media (max-width:1200px){.q-grid{grid-template-columns:1fr 1fr}.q-kpis{grid-template-columns:repeat(4,minmax(0,1fr))}}
@media (max-width:820px){.q-grid{grid-template-columns:1fr}.q-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}

/* GB-87: Quant chart readability + click-to-expand lightbox (static 2D SVG/CSS only, no animation loops) */
#stage-quant .q-legend{font-size:11.5px;color:#cfeee4;gap:6px 8px;padding-top:6px}
#stage-quant .q-legend span{display:inline-flex;align-items:center;padding:3px 8px;border-radius:999px;border:1px solid rgba(255,255,255,0.12);background:rgba(255,255,255,0.035)}
#stage-quant .q-legend span::before{width:14px;height:4px;border-radius:2px}
#stage-quant .q-legend span.q-lg-plain::before{display:none}
#stage-quant .q-bar{height:16px;border-radius:4px}
#stage-quant .q-lad{gap:7px}
#stage-quant .q-lrow{font-size:12px;grid-template-columns:24px 50px minmax(0,1fr) 46px 74px}
#stage-quant .q-lsub{font-size:10.5px;color:#a9c9bd}
#stage-quant .q-dl{font-size:11px;color:#b7d8cc;grid-template-columns:72px minmax(0,1fr) 74px;margin:2px 0}
#stage-quant .q-dl .b{height:11px;border-radius:3px}
#stage-quant .q-mk-h{font-size:12px}
#stage-quant .q-mk-kv{font-size:11px;color:#a9c9bd}
#stage-quant .q-stat .k{font-size:9.5px}
#stage-quant .q-stat .v{font-size:13px}
#stage-quant .q-svg text{paint-order:stroke}
.q-head-act{display:flex;align-items:center;gap:8px;flex-shrink:0;min-width:0}
.q-exp-btn{cursor:zoom-in;flex-shrink:0;padding:3px 7px;border-radius:4px;border:1px solid rgba(0,240,255,0.38);background:rgba(0,240,255,0.07);color:#9ceeff;font:800 9.5px/1.2 var(--mono);letter-spacing:.7px;white-space:nowrap}
.q-exp-btn:hover,.q-exp-btn:focus-visible{border-color:#00f0ff;color:#ffffff;background:rgba(0,240,255,0.16);outline:none}
.q-exp-surface{cursor:zoom-in;border-radius:6px;border:1px solid transparent;transition:border-color .15s,box-shadow .15s}
.q-exp-surface:hover{border-color:rgba(0,240,255,0.5);box-shadow:0 0 0 1px rgba(0,240,255,0.18),0 0 16px rgba(0,240,255,0.10)}
.q-lb{position:fixed;inset:0;z-index:12000;display:flex;align-items:center;justify-content:center}
.q-lb[hidden]{display:none!important}
.q-lb-backdrop{position:absolute;inset:0;background:rgba(1,4,4,0.80)}
.q-lb-panel{position:relative;width:min(1240px,94vw);max-height:90vh;display:flex;flex-direction:column;background:#050d0b;border:1px solid rgba(0,240,255,0.5);border-radius:12px;box-shadow:0 24px 90px rgba(0,0,0,0.7),0 0 30px rgba(0,240,255,0.12);overflow:hidden}
.q-lb-head{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 18px;border-bottom:1px solid rgba(0,240,255,0.2);font:800 15px/1.25 var(--mono);letter-spacing:1.1px;color:#eafff6}
.q-lb-head small{display:block;font:600 11px/1.3 var(--mono);letter-spacing:.4px;color:#9fc4b6;margin-top:4px}
.q-lb-x{cursor:pointer;flex-shrink:0;border:1px solid rgba(255,255,255,0.3);background:rgba(255,255,255,0.04);color:#ffffff;border-radius:6px;font:800 16px/1 var(--mono);padding:7px 11px}
.q-lb-x:hover,.q-lb-x:focus-visible{border-color:#ff6aa6;color:#ff9cc4;outline:none}
.q-lb-body{overflow:auto;padding:14px 18px 18px;min-height:0}
.q-lb-body .q-svg{display:block;width:100%;height:auto}
.q-lb-body .q-legend{font-size:14px;color:#e6fff3;gap:8px 10px;padding-top:10px}
.q-lb-body .q-legend span{display:inline-flex;align-items:center;padding:4px 11px;border-radius:999px;border:1px solid rgba(255,255,255,0.16);background:rgba(255,255,255,0.04)}
.q-lb-body .q-legend span::before{width:20px;height:5px;border-radius:2px}
.q-lb-body .q-legend span.q-lg-plain::before{display:none}
.q-lb-body .q-stats{grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin:0 0 12px}
.q-lb-body .q-stat{padding:9px 12px;background:rgba(0,240,255,0.05);border-color:rgba(0,240,255,0.18)}
.q-lb-body .q-stat .k{font-size:11.5px;color:#a9c9bd}
.q-lb-body .q-stat .v{font-size:20px}
.q-lb-body .q-lad{gap:12px}
.q-lb-body .q-lrow{grid-template-columns:40px 90px minmax(0,1fr) 80px 120px;gap:12px;font-size:16px;color:#e6fff3}
.q-lb-body .q-lrow .cn{font-size:17px}
.q-lb-body .q-bar{height:24px;border-radius:5px;background:rgba(255,255,255,0.07)}
.q-lb-body .q-lsub{font-size:13.5px;color:#c3e2d6;white-space:normal}
.q-lb-body .q-badge{font-size:12.5px;padding:5px 9px}
.q-lb-body .q-depth-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(440px,1fr));gap:12px}
.q-lb-body .q-mk{padding:12px 14px;background:rgba(8,18,16,0.9)}
.q-lb-body .q-mk-h{font-size:16px}
.q-lb-body .q-mk-kv{font-size:13.5px;color:#c3e2d6;gap:6px 16px;margin:5px 0}
.q-lb-body .q-dl{grid-template-columns:120px minmax(0,1fr) 100px;gap:10px;font-size:14px;color:#d8f5ea;margin:4px 0}
.q-lb-body .q-dl .b{height:16px;border-radius:4px}
.q-lb-body .q-meta{font-size:13px;color:#b7d8cc}
.q-lb-body .q-empty{font-size:15px}
@media (max-width:820px){.q-lb-body .q-depth-grid{grid-template-columns:1fr}.q-lb-body .q-lrow{grid-template-columns:30px 64px minmax(0,1fr) 60px 90px;font-size:13px}}
/* GB-87: two-column Quant layout so each chart card is ~1.5x wider (inline text stays readable beside the sidebar) */
#stage-quant .q-grid{grid-template-columns:minmax(0,1.08fr) minmax(0,1fr);gap:12px}
#stage-quant .q-col{display:contents}
#stage-quant .hud-bay:has(> #qFan){order:1}
#stage-quant .hud-bay:has(> #qTape){order:2}
#stage-quant .hud-bay:has(> #qLadder){order:3}
#stage-quant .hud-bay:has(> #qDepth){order:4}
#stage-quant .hud-bay:has(> #qTele){order:5}
#stage-quant .hud-bay:has(> #qTerm){order:6}
#stage-quant .hud-bay-head{flex-wrap:wrap;row-gap:6px}
#stage-quant .q-depth{max-height:640px}
@media (max-width:820px){#stage-quant .q-grid{grid-template-columns:1fr}}
/* GB-73: [5] REPORTS tab */
.rp-wrap{display:flex;flex-direction:column;gap:10px;min-width:0}
.rp-head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.rp-title{display:flex;align-items:center;gap:8px;font:800 12px/1 var(--mono);letter-spacing:1.2px;color:#eafff6}
.rp-title i{width:8px;height:8px;border-radius:50%;background:linear-gradient(135deg,#00ff88,#00f0ff);box-shadow:0 0 10px #00f0ff}
.rp-meta{font-size:10.5px;color:var(--mut)}
.rp-roster{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:8px;padding:8px}
.rp-card{cursor:pointer;position:relative;padding:9px 10px 9px 12px;border-radius:7px;background:rgba(6,14,14,0.78);border:1px solid rgba(0,240,255,0.14);display:flex;flex-direction:column;gap:5px;min-width:0;transition:all .15s}
.rp-card:hover{border-color:rgba(0,240,255,0.45);transform:translateY(-1px)}
.rp-card.on{border-color:rgba(0,255,136,0.55);box-shadow:0 0 14px rgba(0,255,136,0.14),inset 0 0 12px rgba(0,255,136,0.06)}
.rp-card::before{content:"";position:absolute;left:0;top:8px;bottom:8px;width:2px;border-radius:2px;background:linear-gradient(180deg,#00ff88,#00f0ff)}
.rp-name{font:800 11.5px/1.3 var(--mono);color:#eafff6;letter-spacing:.4px}
.rp-kv{font:500 10.5px/1.45 var(--mono);color:var(--mut)}
.rp-kv b{color:#cfeee4;font-weight:600}
.rp-badge{display:inline-block;padding:2px 6px;border-radius:4px;font:800 9.5px/1.2 var(--mono);letter-spacing:.6px;border:1px solid rgba(0,255,136,0.35);color:#00ff9d;background:rgba(0,255,136,0.07)}
.rp-badge.sched{border-color:rgba(255,184,0,0.4);color:#ffcf5a;background:rgba(255,184,0,0.07)}
.rp-badge.bad{border-color:rgba(255,59,141,0.45);color:#ff6aa6;background:rgba(255,59,141,0.07)}
.rp-grid{display:grid;grid-template-columns:minmax(240px,340px) 1fr;gap:10px;min-width:0}
@media (max-width:900px){.rp-grid{grid-template-columns:1fr}}
.rp-filter{display:flex;flex-wrap:wrap;gap:5px;padding:7px 8px 0}
.rp-filter button{cursor:pointer;border:1px solid rgba(0,240,255,0.2);border-radius:4px;background:transparent;color:var(--mut);font:700 9.5px/1 var(--mono);padding:4px 7px;letter-spacing:.5px}
.rp-filter button.on{color:#040706;background:linear-gradient(90deg,#00ff88,#00f0ff);border-color:transparent}
.rp-history{display:flex;flex-direction:column;gap:4px;padding:8px;max-height:560px;overflow:auto}
.rp-run{cursor:pointer;padding:6px 8px;border-radius:5px;border:1px solid rgba(0,240,255,0.08);background:rgba(6,14,14,0.6);font:500 10.5px/1.4 var(--mono);color:#cfeee4}
.rp-run:hover{border-color:rgba(0,240,255,0.4)}
.rp-run.on{border-color:rgba(0,255,136,0.55);background:rgba(0,255,136,0.06)}
.rp-run small{display:block;color:var(--mut);font-size:9.5px}
.rp-viewer{padding:10px 12px;max-height:620px;overflow:auto}
.rp-viewer h3{margin:0 0 4px;font:800 13px/1.3 var(--mono);color:#eafff6;letter-spacing:.5px}
.rp-viewer .rp-sub{font:500 10.5px/1.5 var(--mono);color:var(--mut);margin-bottom:8px}
.rp-viewer pre{margin:0;white-space:pre-wrap;word-break:break-word;font:500 11.5px/1.55 var(--mono);color:#d8f5ea}

.modal.m-mode.g91-modal{max-width:1040px;width:100%}
.g91-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:12px}
.g91-card{border:1px solid var(--line2);border-radius:9px;padding:14px;background:#06100d;min-width:0;display:flex;flex-direction:column}
.g91-card.g91-is-live{border-color:rgba(255,42,133,.75)}
.g91-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px}
.g91-head h4{font:800 16px/1.25 var(--mono);margin:0;color:#fff}
.g91-head h3{margin:0}
.g91-sub,.g91-help{font-size:11px;color:var(--mut);margin-top:3px}
.g91-wallet{margin:11px 0 8px;padding:8px 10px;border-radius:6px;background:rgba(255,255,255,.04);font:600 12px/1.45 var(--mono);color:#fff}
.g91-card .chk-list{max-height:190px}
.g91-controls{margin-top:auto;padding-top:8px;border-top:1px solid var(--line)}
.g91-controls label{display:block;font-size:12px;margin:9px 0 4px;color:#d8f5e9}
.g91-controls .mode-input{box-sizing:border-box;width:100%}
.g91-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.g91-actions .btn{flex:1}
.g91-confirm{margin-top:12px;padding:10px;border:1px solid var(--amb);border-radius:7px;background:rgba(255,184,0,.07)}
.g91-confirm-title{font-size:12px;line-height:1.45;color:#ffe29a}
.g91-msg{font-size:12px;line-height:1.4;margin-top:8px;white-space:pre-wrap}
.g91-msg:empty{display:none}
.g91-msg.err{color:#ff7d9d}.g91-msg.ok{color:var(--grn)}
.g91-card button:disabled{opacity:.4;cursor:not-allowed}
@media(max-width:760px){.g91-grid{grid-template-columns:1fr}}
</style><style id="gb90-style">
.gb90-badge{display:inline-flex;align-items:center;justify-content:center;flex:none;padding:1px 6px;border-radius:999px;border:1px solid;font:800 9.5px/1.45 var(--mono,monospace);letter-spacing:.6px;vertical-align:middle;white-space:nowrap}
.gb90-live{color:#6ee7b7;background:rgba(16,185,129,.18);border-color:rgba(52,211,153,.75)}
.gb90-paper{color:#d6c7a1;background:rgba(148,163,184,.12);border-color:rgba(148,163,184,.45)}
.hud-card.gb90-card-live{border-color:rgba(52,211,153,.8);box-shadow:inset 0 0 0 1px rgba(52,211,153,.35)}
#gb90Bar{display:grid;grid-template-columns:minmax(0,1.65fr) minmax(0,1fr);gap:10px;margin-top:10px}
.gb90-ledger{display:flex;align-items:center;gap:12px 18px;flex-wrap:wrap;padding:10px 13px;border-radius:10px;min-width:0}
.gb90-ledger.live{background:linear-gradient(90deg,rgba(6,78,59,.38),rgba(4,20,16,.96));border:1px solid rgba(52,211,153,.5)}
.gb90-ledger.paper{background:rgba(30,41,59,.38);border:1px solid rgba(148,163,184,.35)}
.gb90-title{display:flex;flex-direction:column;gap:4px;min-width:145px}
.gb90-title b{font:800 12px/1.2 var(--mono,monospace);color:#fff;letter-spacing:.4px}
.gb90-status{font:800 10px/1.2 var(--mono,monospace);color:#d6c7a1;letter-spacing:.4px}
.gb90-status.armed{color:#6ee7b7}
.gb90-metric{display:flex;flex-direction:column;gap:3px;min-width:65px}
.gb90-metric small{font:600 9.5px/1.2 var(--mono,monospace);color:#a8b5b0;text-transform:uppercase;letter-spacing:.3px}
.gb90-metric strong{font:800 15px/1.2 var(--mono,monospace);color:#f1f5f9;white-space:nowrap}
.gb90-metric strong.up{color:#6ee7b7}.gb90-metric strong.dn{color:#fb7185}
.gb90-filterbar{grid-column:1/-1;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:0 2px}
.gb90-toggle{display:inline-flex;align-items:center;gap:3px;padding:3px;border:1px solid rgba(148,163,184,.35);border-radius:8px;background:rgba(2,8,7,.9);flex:none}
.gb90-toggle-label{font:700 10px/1 var(--mono,monospace);color:#a8b5b0;padding:0 6px;text-transform:uppercase}
.gb90-toggle button{appearance:none;cursor:pointer;border:1px solid transparent;border-radius:5px;background:transparent;color:#cbd5d1;padding:4px 12px;font:800 11px/1.2 var(--mono,monospace);letter-spacing:.5px}
.gb90-toggle button:hover{background:rgba(148,163,184,.12)}
.gb90-toggle button.on{background:#334155;border-color:#94a3b8;color:#fff}
.gb90-toggle button.on[data-gb90="LIVE"]{background:#065f46;border-color:#34d399;color:#ecfdf5}
.gb90-toggle button.on[data-gb90="PAPER"]{background:#57503d;border-color:#d6c7a1;color:#fff8e6}
.gb90-toggle button.gb90-armed:not(.on){color:#6ee7b7;border-color:rgba(52,211,153,.65)}
.gb90-toggle button:focus-visible{outline:2px solid #67e8f9;outline-offset:2px}
.gb90-note{font:11px/1.4 var(--mono,monospace);color:#a8b5b0}
.gb90-scroll{max-height:340px;overflow:auto}
.gb90-table{width:100%;border-collapse:collapse;font:11px/1.4 var(--mono,monospace);color:#e2e8f0}
.gb90-table th{position:sticky;top:0;background:#07110e;text-align:left;color:#a8b5b0;font-size:10px;font-weight:700}
.gb90-table th,.gb90-table td{padding:7px 10px;border-bottom:1px solid rgba(148,163,184,.13);white-space:nowrap}
.gb90-poly-wallet{margin:0}
#gb90Trades{margin-top:10px}
.g51-l{flex-wrap:wrap}
@media(max-width:1000px){#gb90Bar{grid-template-columns:1fr}}

.topbar>#gb90Global{grid-column:1/-1;width:100%;box-sizing:border-box;padding:6px 9px;border:1px solid rgba(148,163,184,.35);border-radius:8px;background:rgba(2,8,7,.92);justify-content:flex-start}
.gb90-active{font:900 12px/1.2 var(--mono,monospace);letter-spacing:.7px;padding:6px 10px;border-radius:6px;white-space:nowrap}
body[data-ledger="LIVE"] .gb90-active{background:#047857;color:#fff;box-shadow:0 0 0 1px #34d399}
body[data-ledger="PAPER"] .gb90-active{background:#5b4d2a;color:#fff8e6;box-shadow:0 0 0 1px #d6c7a1}
body[data-ledger="ALL"] .gb90-active{background:linear-gradient(90deg,#065f46 0 50%,#57503d 50% 100%);color:#fff}
body[data-ledger="LIVE"] .topbar{border-color:#34d399}
body[data-ledger="PAPER"] .topbar{border-color:#b8a77c}
#gb90Bar [hidden],#gb90PolyLive[hidden]{display:none!important}
#gb90Bar.gb90-single{grid-template-columns:1fr}
.gb90-system{color:#bae6fd;background:rgba(56,189,248,.12);border-color:rgba(56,189,248,.45)}
.gb90-tabpanel{margin:0 0 10px;display:flex;flex-direction:column;gap:8px}
.gb90-pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-bottom:8px}
.gb90-pair.single{grid-template-columns:minmax(0,1fr)}
.gb90-panel{min-width:0;padding:10px 12px;border-radius:9px;border:1px solid rgba(148,163,184,.35);background:rgba(15,23,42,.35)}
.gb90-panel.live{border-color:rgba(52,211,153,.6);background:rgba(6,78,59,.18)}
.gb90-panel.paper{border-color:rgba(214,199,161,.35)}
.gb90-panel-title{font:800 12px/1.5 var(--mono,monospace);color:#f1f5f9;margin-bottom:8px;display:flex;gap:7px;align-items:center;flex-wrap:wrap}
.gb90-metrics{display:flex;gap:10px 20px;flex-wrap:wrap;margin-bottom:8px}
.gb90-empty{font:12px/1.5 var(--mono,monospace);color:#a8b5b0;padding:8px 2px}
.gb90-sub{font:700 11px/1.5 var(--mono,monospace);color:#cbd5d1;margin:9px 0 4px}
.gb90-details{border:1px solid rgba(52,211,153,.35);border-radius:8px;padding:7px 10px;color:#d1fae5;font:11px/1.5 var(--mono,monospace)}
.gb90-details summary{cursor:pointer}
.gb90-detailnote{padding:2px}
.gb90-quant-section{margin:0 0 12px}
.q-tl[data-mode]{display:flex;flex-wrap:wrap;gap:2px 6px;align-items:baseline}
.q-tl[data-mode] .m{flex:1 1 160px;min-width:0;overflow-wrap:anywhere}
#gb90Floating{position:fixed;top:0;left:0;right:0;z-index:100;padding:6px 12px;background:rgba(3,10,8,.97);border-bottom:1px solid rgba(148,163,184,.4);box-shadow:0 6px 20px rgba(0,0,0,.5);justify-content:flex-start}
#gb90Floating[hidden]{display:none!important}
#gb90QuantLive .q-kpis{grid-template-columns:repeat(auto-fit,minmax(125px,1fr))}
.gb90-quant-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
@media(max-width:1000px){.gb90-pair,.gb90-quant-grid{grid-template-columns:minmax(0,1fr)}}
</style>
</head>
<body>
<canvas id="matrixRain" aria-hidden="true"></canvas>
<div class="scanlines" aria-hidden="true"></div>
<div class="app">
  <header class="topbar">
    <div class="brand-grp gb53-brand">
      <div class="gb53-row1">
      <div class="logo"><div class="logo-mark">T</div><div>TIMELESS<span class="sl">//</span>DESK</div></div>
      <span id="livedot" class="livedot" title="1s live feed"></span>
      <button id="mode" class="pill mode-btn p-paper" onclick="openModeModal()" title="Hyperliquid Perps trading mode">PERPS: PAPER ▾</button>
      <button id="polyMode" class="pill mode-btn p-paper" onclick="openModeModal()" title="Polymarket trading mode">POLY: — ▾</button>
      <span id="mmode" class="pill p-calm"><small>Regime</small> —</span>
      <span id="macroPill" class="pill p-macro-ok">MACRO —</span>
      <span id="pausePill" class="pill p-careful" style="display:none">⏸ ENTRIES PAUSED</span>
      <span id="ksPill" class="pill p-kill" style="display:none">🚨 KILL SWITCH ON</span>
      </div>
      <div class="gb53-strip" id="gb53Strip" aria-label="Market ticker and desk pulse">
        <div class="gb53-ticks" id="gb53Ticks"></div>
        <div class="gb53-soak" id="gb53Soak"></div>
        <div class="gb53-pulse" id="gb53Pulse"></div>
      </div>
    </div>
    <div class="kpi-strip">
      <div class="kpi-pill glow-eq"><span class="kl">PAPER EQ</span><span id="kEq" class="kv">$—</span><span id="kEqSub" class="ks"></span></div>
      <div class="kpi-pill"><span class="kl">PAPER P&amp;L</span><span id="kPnl" class="kv">—</span></div>
      <div class="kpi-pill"><span class="kl">SLOTS</span><span id="kSlots" class="kv cyn">Perps 0/3 · Poly 0/3</span></div>
      <div class="kpi-pill"><span class="kl">AGENTS</span><span id="kAg" class="kv up">0/10</span></div>
      <div class="kpi-pill"><span class="kl">BTC</span><span id="btc" class="kv">$—</span><span id="btc1h" class="ks"></span></div>
      <div class="kpi-pill"><span class="kl">SOL</span><span id="sol" class="kv">$—</span><span id="sol1h" class="ks"></span></div>
    </div>
    <div class="act-grp">
      <div id="faucetBox" class="faucet-grp" style="display:none">
        <span class="faucet-lbl">FAUCET</span>
        <button class="btn btn-faucet" onclick="faucetAdd(500)">+$500</button>
        <button class="btn btn-faucet" onclick="faucetAdd(1000)">+$1K</button>
        <button class="btn btn-faucet" onclick="faucetRefill()">Refill $1K</button>
      </div>
      <button id="btnFx" class="btn btn-fx" onclick="toggleMatrixFx()">MATRIX FX: ON</button>

      <button id="btnRestart" class="btn btn-restart" style="display:none" onclick="openModal('ovRestart')">↻ Restart</button>
      <button class="btn btn-kill" onclick="openModal('ovKill')">⏻ KILL</button>
    </div>
    <div class="gb90-filterbar" id="gb90Global"><strong id="gb90Active" class="gb90-active">ALL (SEPARATED)</strong><div class="gb90-toggle" id="gb90Filter" role="group" aria-label="Show LIVE or PAPER data"><span class="gb90-toggle-label">Show</span><button type="button" data-gb90="ALL" class="on" aria-pressed="true">ALL</button><button type="button" data-gb90="LIVE" aria-pressed="false">LIVE</button><button type="button" data-gb90="PAPER" aria-pressed="false">PAPER</button></div><span id="gb90Note" class="gb90-note"></span></div>
  </header>
  <section id="gb93Controls" aria-label="Separate LIVE and PAPER trading controls">
    <style>
      #gb93Controls{display:flex;flex-wrap:wrap;gap:10px;padding:8px 16px}
      #gb93Controls .gb93-group{display:flex;align-items:center;flex-wrap:wrap;gap:8px;padding:7px 10px;border-radius:8px;border:1px solid}
      #gb93Controls .gb93-live{border-color:#ef5350;background:rgba(239,83,80,.10);color:#ffb4a9}
      #gb93Controls .gb93-paper{border-color:#4c8dff;background:rgba(76,141,255,.10);color:#a9caff}
      #gb93Controls .gb93-live button{border:1px solid #ef5350;color:#fff;background:#8f2424}
      #gb93Controls .gb93-live button.gb93-pause{background:#704b0c;border-color:#f0ad32}
      #gb93Controls .gb93-paper button{border:1px solid #4c8dff;color:#dce9ff;background:#18365f}
      #gb93Controls .gb93-status{font-size:12px;font-weight:700}
    </style>
    <div class="gb93-group gb93-live" role="group" aria-label="LIVE real-money controls">
      <span class="gb93-status" id="gb93LiveStatus">LIVE · REAL MONEY</span>
      <button type="button" id="btnPauseLive" class="btn gb93-pause" onclick="gb93Pause('LIVE')">⏸ Pause LIVE</button>
      <button type="button" id="btnFlatLive" class="btn" onclick="gb93Flatten('LIVE')">Flatten LIVE</button>
    </div>
    <div class="gb93-group gb93-paper" role="group" aria-label="PAPER simulated controls">
      <span class="gb93-status" id="gb93PaperStatus">PAPER · SIMULATED</span>
      <button type="button" id="btnPausePaper" class="btn" onclick="gb93Pause('PAPER')">⏸ Pause PAPER</button>
      <button type="button" id="btnFlatPaper" class="btn" onclick="gb93Flatten('PAPER')">Flatten PAPER</button>
    </div>
  </section>
  <div id="approvalBanner"></div>
  <section id="gb90Bar" aria-label="Separate LIVE and PAPER ledgers">
    <div id="gb90Live" class="gb90-ledger live"><div class="gb90-title"><b>Polymarket LIVE Wallet</b><span class="gb90-status">Loading…</span></div></div>
    <div id="gb90Paper" class="gb90-ledger paper"><div class="gb90-title"><b>PAPER Account</b><span class="gb90-status">Simulated money</span></div></div>
  </section>
  <section class="cockpit">
    <div class="panel hero-panel">
      <div class="panel-hd">
        <div class="hud-tabs" id="heroTabs">
          <button class="htab on" data-stage="battlefield">[1] BATTLEFIELD</button>
          <button class="htab" data-stage="swarm">[2] AGENT SWARM</button>
          <button class="htab" data-stage="poly">[3] POLY ARENA</button>
          <button class="htab" data-stage="intel">[4] INTEL</button>
          <button class="htab" data-stage="reports">[5] REPORTS</button>
          <button class="htab" data-stage="quant">[6] QUANT</button>
        </div>
        <div style="display:flex;align-items:center;gap:10px">
          <span id="stageBadge" class="pill" style="font-size:10px">D2 EXITS · BE +3% · TP1 +4% · TP2 +8%</span>
          <span id="updated" class="mono dim" style="font-size:10.5px">Connecting…</span>
        </div>
      </div>
      <div class="hero-body">
        <div class="stage-pane on" id="stage-battlefield">
          <div id="bfContainer" class="bf-grid"></div>
          <div class="eq-box">
            <div class="eq-head"><span id="gb90EqTitle">PAPER EQUITY &amp; UNDERWATER DRAWDOWN WAVE</span><span id="eqMeta" class="mono" style="color:var(--cyn)">—</span></div>
            <div id="chartWrap"><svg id="chart" viewBox="0 0 820 190" preserveAspectRatio="none"></svg><div id="tip"></div></div>
          </div>
        </div>
        <div class="stage-pane" id="stage-swarm">
          <div class="swarm-wrap">
            <div class="sw-top">
              <div class="sw-top-title"><i></i><span>AGENT + INTEL NEURAL PIPELINE // SIGNAL TRACERS <span data-gb90-detail class="gb90-badge gb90-paper">PAPER (SIMULATED)</span></span></div>
              <div class="sw-top-right"><div class="sw-legend"><span><b style="background:#00ff88;box-shadow:0 0 6px #00ff88"></b>LONG / PASS</span><span><b style="background:#ff3b8d;box-shadow:0 0 6px #ff3b8d"></b>SHORT / BLOCK</span><span><b style="background:#00f0ff;box-shadow:0 0 6px #00f0ff"></b>INTEL / DATA</span><span><b style="background:#c850ff;box-shadow:0 0 6px #c850ff"></b>PREDICT</span></div><span class="mono dim" id="swarmIntelTag" style="font-size:10px">Hover to trace · click to pin</span></div>
            </div>
            <div id="gb98gDriftSwarm" style="padding:8px 12px;margin:6px 0;border:1px solid rgba(148,163,184,.3);border-radius:6px;font:12px/1.6 var(--mono,monospace)">DRIFT GUARD · loading…</div>
            <div id="swarmSvg"></div>
            <div id="swarmHud">Hover or click an agent node to inspect its live signal payload.</div>
          </div>
        </div>
        <div class="stage-pane" id="stage-poly">
          <div class="pa-wrap">
            <div class="gb90-filterbar"><div class="gb90-toggle" id="gb90PolyFilter" role="group" aria-label="Show LIVE or PAPER data"><span class="gb90-toggle-label">Show</span><button type="button" data-gb90="ALL" class="on" aria-pressed="true">ALL</button><button type="button" data-gb90="LIVE" aria-pressed="false">LIVE</button><button type="button" data-gb90="PAPER" aria-pressed="false">PAPER</button></div></div>
<div id="gb90PolyLive" class="gb90-ledger live gb90-poly-wallet"></div>
            <div id="gb98gDriftPoly" style="padding:8px 12px;margin:6px 0;border:1px solid rgba(148,163,184,.3);border-radius:6px;font:12px/1.6 var(--mono,monospace)">DRIFT GUARD · loading…</div>
            <div id="paStrip" class="pa-strip"></div>
            <div id="paBets"></div>
            <div class="hud-bay bay-poly pa-radar-bay">
              <div class="hud-bay-head"><span class="hud-bay-title"><i></i>POLYMARKET RADAR · PUBLIC MARKET DATA · 15M / 1H / 4H</span><span class="pa-bay-meta mono" id="paRadarMeta"></span></div>
              <div id="paRadar" class="pa-radar"></div>
            </div>
            <div class="hud-bay bay-poly pa-log-bay">
              <div class="hud-bay-head"><span class="hud-bay-title"><i></i>SETTLEMENT LOG · LAST 10 CLOSED POLYMARKET BETS</span><span class="pa-bay-meta mono" id="paLogMeta"></span></div>
              <div id="paLog"></div>
            </div>
            <div class="hud-bay bay-poly"><div class="hud-bay-head"><span class="hud-bay-title"><i></i>RECENT POLYMARKET TRADES</span></div><div id="gb90PolyTrades" class="gb90-scroll"></div></div>
          </div>
        </div>
        <div class="stage-pane" id="stage-intel">
          <div class="gb90-note gb90-shared">Shared public market data</div><div id="i46Strip" class="i46-strip"></div>
          <div class="hud-bay bay-perps i46-bay">
            <div class="hud-bay-head"><span class="hud-bay-title"><i style="background:linear-gradient(135deg,#00ff88,#00f0ff);box-shadow:0 0 10px #00f0ff"></i>PERPS ORDERBOOK &amp; DERIVATIVES · 9 COINS</span><span class="i46-meta" id="i46PerpsMeta">click a coin to open its deep dive below</span></div>
            <div id="i46Perps" class="i46-perps"></div>
          </div>
          <div class="hud-bay bay-poly i46-bay">
            <div class="hud-bay-head"><span class="hud-bay-title"><i style="background:linear-gradient(135deg,#c850ff,#ff2a85);box-shadow:0 0 10px #c850ff"></i>POLYMARKET CLOB PRESSURE &amp; VETO · 12 MARKETS</span><span class="i46-meta" id="i46PolyMeta"></span></div>
            <div id="i46Poly" class="i46-poly"></div>
          </div>
          <div class="hud-bay bay-fund i46-bay" id="i46FundBay">
            <div class="hud-bay-head"><span class="hud-bay-title"><i style="background:linear-gradient(135deg,#ffb800,#00f0ff);box-shadow:0 0 10px #ffb800"></i>FUNDAMENTALS · MACRO CALENDAR &amp; NEWS SHOCK</span><span class="i46-meta" id="i46FundMeta"></span></div>
            <div id="i46Fund"></div>
          </div>
          <div class="pi-switch" id="intelViewSwitch" style="align-self:flex-start">
            <button class="pi-sw on" data-iv="perps">[ PERPS (9 COINS) ]</button>
            <button class="pi-sw" data-iv="poly">[ POLYMARKET (12 MARKETS) ]</button>
          </div>
          <div id="intelPerpsView">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <div class="in-pills" id="intelPills"></div>
            <div id="intelMeta" class="mono dim" style="font-size:10.5px">Loading live Intel…</div>
          </div>
          <div class="in-grid3">
            <div class="in-card"><div class="in-h"><span>Pressure Gauge</span><span class="sub" id="inPressCoin">—</span></div><div id="inGauge"></div></div>
            <div class="in-card"><div class="in-h"><span>What's Happening &amp; What Could Happen</span><span class="sub">live read</span></div><div id="inRead" class="in-read">—</div><div id="inReadKv" style="margin-top:8px"></div></div>
            <div class="in-card"><div class="in-h"><span>Fear &amp; Greed</span><span class="sub">daily + live BTC</span></div><div id="inFng"></div></div>
          </div>
          <div class="in-grid2">
            <div class="in-card"><div class="in-h"><span>Book Depth Mirror</span><span class="sub">bids ◀ ▶ asks · Hyperliquid L2</span></div><div id="inBook"></div></div>
            <div class="in-card"><div class="in-h"><span>Order Flow &amp; Spot vs Perps</span><span class="sub">taker flow · Coinbase premium</span></div><div id="inFlow"></div></div>
          </div>
          <div class="in-grid2">
            <div class="in-card"><div class="in-h"><span>Wall Watch</span><span class="sub">large resting orders within ±2%</span></div><div id="inWalls"></div></div>
            <div class="in-card"><div class="in-h"><span>Troops &amp; Expected Move</span><span class="sub">OI · funding · SHADOW whales</span></div><div id="inTroops"></div></div>
          </div>
          </div>
          <div id="intelPolyView" hidden>
            <div class="pi-strip" id="piStrip"></div>
            <div class="in-card">
              <div class="in-h"><span>Polymarket Edge &amp; Book Matrix</span><span class="sub" id="piMeta">BTC · ETH · SOL · XRP × 15m / 1h / 4h · click a market for the UP/DOWN book breakdown</span></div>
              <div class="pi-cards" id="piBody"></div>
            </div>
            <div class="dim mono" style="font-size:9.5px" id="piFoot">Polymarket Gamma + CLOB public data only · CLOB pressure +1 = UP buy pressure, −1 = DOWN buy pressure · ORACLE vetoes a side when opposing CLOB pressure reaches ±0.45</div>
          </div>
        </div>
        <div class="stage-pane" id="stage-reports">
          <div class="rp-wrap">
            <div class="rp-head"><div class="rp-title"><i></i><span>[5] REPORTS // SCHEDULED OPERATIVE REPORTS · ALL TIMES CST</span></div><span class="rp-meta mono" id="rpMeta">Loading reports…</span></div>
            <div class="hud-bay rp-bay">
              <div class="hud-bay-head"><span class="hud-bay-title"><i></i>SCHEDULED REPORTS ROSTER</span><span class="rp-meta mono" id="rpRosterMeta"></span></div>
              <div id="rpRoster" class="rp-roster"></div>
            </div>
            <div class="rp-grid">
              <div class="hud-bay rp-bay rp-hist-bay">
                <div class="hud-bay-head"><span class="hud-bay-title"><i></i>REPORT HISTORY</span><span class="rp-meta mono" id="rpHistMeta"></span></div>
                <div class="rp-filter" id="rpFilter"></div>
                <div id="rpHistory" class="rp-history"></div>
              </div>
              <div class="hud-bay rp-bay rp-view-bay">
                <div class="hud-bay-head"><span class="hud-bay-title"><i></i>LATEST REPORT VIEWER</span><span class="rp-meta mono" id="rpViewMeta"></span></div>
                <div id="rpViewer" class="rp-viewer"><div class="dim mono" style="font-size:11px">Select a report to read it here.</div></div>
              </div>
            </div>
          </div>
        </div>
        <div class="stage-pane" id="stage-quant">
          <div class="q-wrap">
            <div class="q-head"><div class="q-title"><i></i><span>[6] QUANT // LIGHTWEIGHT QUANT COCKPIT · REAL DESK DATA ONLY · ALL TIMES CST</span></div><span class="q-meta mono" id="qMeta">Loading quant data…</span></div>
            <div id="qKpis" class="q-kpis"></div>
            <div class="q-grid">
              <div class="q-col">
                <div class="hud-bay bay-perps">
                  <div class="hud-bay-head"><span class="hud-bay-title"><i></i>EMPIRICAL MONTE CARLO · TAIL-RISK FAN</span><span class="q-head-act"><span class="q-meta mono" id="qFanMeta"></span><button type="button" class="q-exp-btn" data-qexp="fan" title="Expand into a larger view" aria-label="Expand chart">⤢ EXPAND</button></span></div>
                  <div id="qFan" class="q-exp-surface" data-qexp="fan" title="Click to expand"></div>
                </div>
                <div class="hud-bay bay-perps">
                  <div class="hud-bay-head"><span class="hud-bay-title"><i></i>QUANT TELEMETRY · MARKOUTS · IC · ALPHA/BETA</span><span class="q-meta mono" id="qTeleMeta"></span></div>
                  <div id="qTele"></div>
                </div>
              </div>
              <div class="q-col">
                <div class="hud-bay bay-perps">
                  <div class="hud-bay-head"><span class="hud-bay-title"><i></i>RANKED ASSET SCORE LADDER</span><span class="q-head-act"><span class="q-meta mono" id="qLadMeta"></span><button type="button" class="q-exp-btn" data-qexp="ladder" title="Expand into a larger view" aria-label="Expand chart">⤢ EXPAND</button></span></div>
                  <div id="qLadder" class="q-exp-surface" data-qexp="ladder" title="Click to expand"></div>
                </div>
                <div class="hud-bay bay-perps">
                  <div class="hud-bay-head"><span class="hud-bay-title"><i></i>TRADE-TAPE SCATTER</span><span class="q-head-act"><span class="q-meta mono" id="qTapeMeta"></span><button type="button" class="q-exp-btn" data-qexp="tape" title="Expand into a larger view" aria-label="Expand chart">⤢ EXPAND</button></span></div>
                  <div id="qTape" class="q-exp-surface" data-qexp="tape" title="Click to expand"></div>
                </div>
              </div>
              <div class="q-col">
                <div class="hud-bay bay-poly">
                  <div class="hud-bay-head"><span class="hud-bay-title"><i></i>POLYMARKET LIVE ORDER-BOOK DEPTH</span><span class="q-head-act"><span class="q-meta mono" id="qDepthMeta"></span><button type="button" class="q-exp-btn" data-qexp="depth" title="Expand into a larger view" aria-label="Expand chart">⤢ EXPAND</button></span></div>
                  <div id="qDepth" class="q-depth q-exp-surface" data-qexp="depth" title="Click to expand"></div>
                </div>
                <div class="hud-bay bay-perps">
                  <div class="hud-bay-head"><span class="hud-bay-title"><i></i>LIVE AGENT TERMINAL</span><span class="q-meta mono" id="qTermMeta"></span></div>
                  <div id="qTerm" class="q-term"></div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
    <aside class="sidebar">
      <div class="panel side-panel">
        <div class="panel-hd">
          <div class="panel-title">KILL &amp; TRADE FEED <span id="kfCount" class="tag">0</span></div>
          <div class="filter-row g51-seg" id="kfFilters">
            <button class="chip on" data-kf="ALL">ALL</button>
            <button class="chip" data-kf="PERPS">PERPS</button>
            <button class="chip" data-kf="POLY">POLY</button>
            <button class="chip" data-kf="WINS">WINS</button>
            <button class="chip" data-kf="LOSSES">LOSSES</button>
          </div>
        </div>
        <div id="kf51Sum" class="g51-sum"></div>
        <div id="killFeed" class="feed-scroll g51-scroll"></div>
      </div>
      <div class="panel side-panel">
        <div class="panel-hd">
          <div class="panel-title">LIVE DISPATCHES</div>
          <span id="disp51Hd" class="g49-hd"></span>
          <div class="filter-row g51-seg" id="dispTabs">
            <button class="chip on" data-dt="dec">BRAIN</button>
            <button class="chip" data-dt="evt">EVENTS</button>
            <button class="chip" data-dt="ord">ORDERS</button>
              <button class="chip" data-dt="trades">TRADES</button>
          </div>
        </div>
        <div id="dispFeed" class="feed-scroll g51-scroll"></div>
      </div>
    </aside>
  </section>
  <section class="panel" id="gb90Trades">
    <div class="panel-hd"><div class="panel-title">RECENT TRADES <span id="gb90TradeCount" class="tag">0</span></div><span id="gb90TradeMode" class="gb90-note"></span></div>
    <div id="gb90TradeList" class="gb90-scroll"></div>
  </section>
  <section class="deck-row1">
    <div class="panel">
      <div class="panel-hd"><div class="panel-title">TELEMETRY &amp; SLEEVE SLOTS</div><span id="tele49Hd" class="g49-hd"></span></div>
      <div class="deck-body" id="tele49"></div>
    </div>
    <div class="panel">
      <div class="panel-hd"><div class="panel-title">RISK GUARDRAILS</div><span id="guard49Hd" class="g49-hd"></span></div>
      <div class="deck-body" id="guard49"></div>
    </div>
    <div class="panel">
      <div class="panel-hd"><div class="panel-title">HEARTBEATS &amp; LOSS MEMORY</div><span id="hb50Hd" class="g49-hd"></span></div>
      <div class="deck-body" id="hb50"></div>
    </div>
  </section>
  <section class="deck-row2">
    <div class="panel">
      <div class="panel-hd">
        <div class="panel-title" id="gb90ScoreTitle">PAPER SCORECARD BY COIN &amp; SLEEVE</div>
        <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap">
          <span id="sc50Hd" class="g49-hd"></span>
          <div id="scViewBtns" style="display:flex;gap:4px"></div>
          <button class="btn btn-ghost" style="padding:2px 7px;font-size:10px" onclick="resetBaseline()">Reset Baseline</button>
        </div>
      </div>
      <div class="deck-body" id="sc50"></div>
    </div>
    <div class="panel">
      <div class="panel-hd"><div class="panel-title">MORNING BRIEF <span class="tag">7-GATE RESEARCH</span></div><span id="briefDate" class="mono dim" style="font-size:10px">—</span></div>
      <div class="deck-body" id="researchBrief"></div>
    </div>
  </section>
</div>
<div class="ov" id="ovKill"><div class="modal m-kill" role="dialog" aria-modal="true">
  <h3>⏻ Activate the KILL SWITCH?</h3>
  <p>This stops new trades immediately and:</p>
  <ul><li>closes every open position at market (Perps &amp; Polymarket 15m/1h/4h paper)</li><li>cancels open orders</li><li>keeps the desk stopped until you press Restart</li></ul>
  <div class="acts"><button class="btn btn-ghost" onclick="closeModal()">Cancel</button><button class="btn btn-kill" id="killGo" onclick="doKill()">Yes, KILL now</button></div>
</div></div>
<div class="ov" id="ovRestart"><div class="modal" role="dialog" aria-modal="true">
  <h3>↻ Restart the desk?</h3>
  <p>This clears the kill switch so the agents can trade again. The mode stays the same.</p>
  <div class="acts"><button class="btn btn-ghost" onclick="closeModal()">Cancel</button><button class="btn btn-restart" onclick="doRestart()">Restart desk</button></div>
</div></div>
<div class="ov" id="ovMode"><div class="modal m-mode g91-modal" role="dialog" aria-modal="true" aria-labelledby="modeModalTitle">
  <div class="g91-head"><h3 id="modeModalTitle">Trading modes</h3><button class="btn btn-ghost" onclick="closeModal()" aria-label="Close trading modes">Close</button></div>
  <p id="modeModalSub">Hyperliquid Perps and Polymarket are independent. Changing one does not change the other. LIVE uses real money; PAPER is simulated.</p>
  <div class="g91-grid">
<section class="g91-card" id="g91-perps" aria-label="Hyperliquid Perps">
      <div class="g91-head"><div><h4>Hyperliquid Perps</h4><div class="g91-sub">Perpetual futures</div></div><span class="pill p-paper" id="g91-perps-status">—</span></div>
      <div class="g91-wallet" id="g91-perps-wallet">Hyperliquid live equity: —</div>
      <div class="rd-hd"><span>Hyperliquid LIVE Readiness</span></div>
      <div class="chk-list" id="modeChecks"></div>
      <div class="g91-controls">
      <label for="liveBudgetInput">Total live cap ($ USD)</label>
      <input id="liveBudgetInput" class="mode-input" type="number" min="0.01" step="0.01" value="50" oninput="gb91Changed('perps')">
      <label for="g91-perps-bet">Per-position margin cap ($ USD, optional)</label>
      <input id="g91-perps-bet" class="mode-input" type="number" min="0.01" step="0.01" placeholder="17.5" oninput="gb91Changed('perps')">
      <label for="liveLevelSelect">Live execution stage</label>
      <select id="liveLevelSelect" class="mode-input" onchange="gb91Changed('perps')"><option value="L1" selected>L1 Semi-Auto — approve each entry</option><option value="L2">L2 Full Auto — autonomous entries within caps</option></select>
      <div class="g91-actions">
        <button class="btn btn-live" id="g91-perps-live" onclick="gb91Begin('perps','LIVE')">Switch Perps to LIVE</button>
        <button class="btn btn-paper" id="g91-perps-paper" onclick="gb91Begin('perps','PAPER')">Switch Perps to PAPER</button>
      </div>
      <div class="g91-confirm" id="g91-perps-confirm" style="display:none">
        <div class="g91-confirm-title" id="g91-perps-confirm-title"></div>
        <div id="g91-perps-typed" style="display:none">
          <label for="g91-perps-input">Type <b id="g91-perps-phrase"></b></label>
          <input id="g91-perps-input" class="mode-input" type="text" autocomplete="off" spellcheck="false" oninput="gb91Sync('perps')">
        </div>
        <div class="g91-actions">
          <button class="btn btn-ghost" onclick="gb91Cancel('perps')">Cancel</button>
          <button class="btn btn-live" id="g91-perps-final" onclick="gb91Final('perps')">Confirm</button>
        </div>
      </div>
      <div class="g91-msg" id="g91-perps-msg" role="status"></div>
      </div>
    </section>
<section class="g91-card" id="g91-poly" aria-label="Polymarket">
      <div class="g91-head"><div><h4>Polymarket</h4><div class="g91-sub">Prediction markets · 15m / 1h / 4h</div></div><span class="pill p-paper" id="g91-poly-status">—</span></div>
      <div class="g91-wallet" id="g91-poly-wallet">Real Polymarket wallet: —</div>
      <div id="polyReadySection">
      <div class="rd-hd"><span>Polymarket LIVE Readiness</span><span class="rd-pill rd-lock" id="polyReadyPill">—</span></div>
      <div class="chk-list" id="polyModeChecks"></div>
      <div class="poly-note" id="polyReadyNote"></div>
      </div>
      <div class="g91-controls">
      <label for="g91-poly-cap">Total live cap ($ USD)</label>
      <input id="g91-poly-cap" class="mode-input" type="number" min="0.01" step="0.01" value="50" oninput="gb91Changed('poly')">
      <label for="g91-poly-bet">Per-bet cap ($ USD, optional)</label>
      <input id="g91-poly-bet" class="mode-input" type="number" min="5" step="0.01" placeholder="10" oninput="gb91Changed('poly')">
      <div class="g91-help">Leave blank to use the default: the smaller of $10 and one third of the total cap.</div>
      <div class="g91-actions">
        <button class="btn btn-live" id="g91-poly-live" onclick="gb91Begin('poly','LIVE')">Switch Polymarket to LIVE</button>
        <button class="btn btn-paper" id="g91-poly-paper" onclick="gb91Begin('poly','PAPER')">Switch Polymarket to PAPER</button>
      </div>
      <div class="g91-confirm" id="g91-poly-confirm" style="display:none">
        <div class="g91-confirm-title" id="g91-poly-confirm-title"></div>
        <div id="g91-poly-typed" style="display:none">
          <label for="g91-poly-input">Type <b id="g91-poly-phrase"></b></label>
          <input id="g91-poly-input" class="mode-input" type="text" autocomplete="off" spellcheck="false" oninput="gb91Sync('poly')">
        </div>
        <div class="g91-actions">
          <button class="btn btn-ghost" onclick="gb91Cancel('poly')">Cancel</button>
          <button class="btn btn-live" id="g91-poly-final" onclick="gb91Final('poly')">Confirm</button>
        </div>
      </div>
      <div class="g91-msg" id="g91-poly-msg" role="status"></div>
      </div>
    </section>
  </div>
</div></div>
<div id="toast"></div>
<script>
const $=id=>document.getElementById(id);
const U="unknown";
const ui={stage:"battlefield",kf:"ALL",dt:"dec",sc:"active",fx:true,hover:null};
try{const s=JSON.parse(sessionStorage.getItem("td-cockpit-ui")||"{}");if(s.stage)ui.stage=s.stage;if(s.kf)ui.kf=s.kf;if(s.dt)ui.dt=s.dt;if(s.sc)ui.sc=s.sc;if(typeof s.fx==="boolean")ui.fx=s.fx;}catch(e){}
function saveUI(){try{sessionStorage.setItem("td-cockpit-ui",JSON.stringify(ui));}catch(e){}}
let LAST=null,lastOk=0,curvePts=[],SW_SEL=null,SW_DATA=null;
const PRICE_TRAILS={};
function esc(v){if(v===null||v===undefined)return "";return String(v).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));}
function n(v,d=2){if(v===null||v===undefined||isNaN(v))return "—";return Number(v).toLocaleString("en-US",{minimumFractionDigits:d,maximumFractionDigits:d});}
function usd(v){if(v===null||v===undefined||isNaN(v))return "—";return (v<0?"-$":"$")+n(Math.abs(v));}
function sgn(v){if(v===null||v===undefined||isNaN(v))return "—";return (v>=0?"+$":"-$")+n(Math.abs(v));}
function pc(v,d=2){if(v===null||v===undefined||isNaN(v))return "—";return (v>=0?"+":"")+Number(v).toFixed(d)+"%";}
function cls(v){return (v===null||v===undefined)?"":(v>=0?"up":"dn");}
function px(v){if(v===null||v===undefined||isNaN(v))return "—";const a=Math.abs(v);return Number(v).toLocaleString("en-US",{maximumFractionDigits:a>=1000?2:(a>=100?2:(a>=1?4:6))});}
function cents(v){return (v===null||v===undefined||isNaN(v))?"—":(Number(v)*100).toFixed(1)+"¢";}
function big(v){if(v===null||v===undefined||isNaN(v))return "—";const a=Math.abs(v);return a>=1e6?"$"+(v/1e6).toFixed(1)+"M":a>=1e3?"$"+(v/1e3).toFixed(1)+"k":"$"+Number(v).toFixed(0);}
function tm(s){if(!s)return "—";const m=String(s).match(/\d\d:\d\d:\d\d/);return m?m[0]:esc(s);}
function age(s){if(s===null||s===undefined)return "—";s=Math.max(0,Math.round(s));if(s<90)return s+"s";if(s<5400)return Math.round(s/60)+"m";return Math.round(s/3600)+"h";}
function sideDisplay(item){const it=(item&&typeof item==="object")?item:{},sym=String(it.symbol||"").trim(),side=it.side;if(/^poly-/i.test(sym)){if(/-up$/i.test(sym))return {label:"BUY UP",cls:"long"};if(/-down$/i.test(sym))return {label:"BUY DOWN",cls:"short"};}return {label:side,cls:side==="SHORT"?"short":(side==="LONG"?"long":side)};}
function normS(s){s=String(s||"").toUpperCase();return s==="MEME"?"MEMES":s;}
function sleeve(s){if(!s)return "";const k=normS(s);return '<span class="sp sp-'+esc(k)+'">'+esc(k==="MEMES"?"MEME":(k==="PREDICTION"?"POLY":k))+"</span>";}
/* GB-81: scroll-preserving HTML writes. Skips the DOM entirely when the HTML string is unchanged,
   and when it does change, saves/restores scrollTop/scrollLeft of the element, its scrollable descendants
   and its scrollable ancestors so live refreshes never snap a scrolled panel back to the top. */
function gb81Path(node,root){const parts=[];let n=node;while(n&&n!==root){const par=n.parentNode;if(!par||!par.children)return null;let idx=-1;const ch=par.children;for(let i=0;i<ch.length;i++){if(ch[i]===n){idx=i;break;}}if(idx<0)return null;parts.unshift(idx);n=par;}return n===root?parts:null;}
function gb81At(root,path){let n=root;for(let i=0;i<path.length;i++){if(!n||!n.children)return null;n=n.children[path[i]];}return n||null;}
function gb81SnapScroll(el){const snap={top:el.scrollTop||0,left:el.scrollLeft||0,desc:[],anc:[],ids:Object.create(null),win:null};
 try{if(el.querySelectorAll){const all=el.querySelectorAll("*");for(let i=0;i<all.length;i++){const d=all[i];const t=d.scrollTop||0,l=d.scrollLeft||0;if(!t&&!l)continue;const pth=gb81Path(d,el);if(pth)snap.desc.push({path:pth,id:d.id||"",top:t,left:l});}}}
 catch(e){}
 try{let a=el.parentNode;while(a&&a.nodeType===1){const t=a.scrollTop||0,l=a.scrollLeft||0;if(t||l)snap.anc.push({node:a,top:t,left:l});a=a.parentNode;}}catch(e){}
 try{if(typeof window!=="undefined"&&window&&(window.scrollY||window.scrollX))snap.win={x:window.scrollX||0,y:window.scrollY||0};}catch(e){}
 return snap;}
function gb81Put(n,t,l){if(!n)return;try{if(t&&n.scrollTop!==t)n.scrollTop=t;if(l&&n.scrollLeft!==l)n.scrollLeft=l;}catch(e){}}
function gb81RestoreScroll(el,snap){if(!snap)return;
 gb81Put(el,snap.top,snap.left);
 if(snap.desc.length){let byId=null;try{if(el.querySelectorAll){byId=Object.create(null);const all=el.querySelectorAll("[id]");for(let i=0;i<all.length;i++){if(all[i].id&&!byId[all[i].id])byId[all[i].id]=all[i];}}}catch(e){byId=null;}
  snap.desc.forEach(d=>{let n=null;if(d.id&&byId&&byId[d.id])n=byId[d.id];if(!n)n=gb81At(el,d.path);gb81Put(n,d.top,d.left);});}
 snap.anc.forEach(a=>gb81Put(a.node,a.top,a.left));
 try{if(snap.win&&typeof window!=="undefined"&&window&&typeof window.scrollTo==="function"&&((window.scrollY||0)!==snap.win.y||(window.scrollX||0)!==snap.win.x))window.scrollTo(snap.win.x,snap.win.y);}catch(e){}
}
function setElHTML(el,h){if(typeof el==="string")el=$(el);if(!el)return false;h=(h===null||h===undefined)?"":String(h);if(el.__h===h)return false;const snap=gb81SnapScroll(el);
 const isQuant=!!((el.closest&&el.closest("#stage-quant,#qLightbox"))||/^(qTape|gb90L-qTape|qLbBody|qFan|qTele|qLadder|qDepth|qTerm)$/.test(el.id||""));
 const key=d=>d.getAttribute("data-qmode-details")||"";
 const open={};if(isQuant)el.querySelectorAll("details[data-qmode-details]").forEach(d=>{const sc=d.querySelector(".gb90-scroll");open[key(d)]={open:!!d.open,top:sc?sc.scrollTop:0,left:sc?sc.scrollLeft:0};});
 el.innerHTML=h;el.__h=h;
 if(isQuant)el.querySelectorAll("details[data-qmode-details]").forEach(d=>{const saved=open[key(d)];if(saved){d.open=saved.open;const sc=d.querySelector(".gb90-scroll");if(sc){sc.scrollTop=saved.top;sc.scrollLeft=saved.left;}}});
 gb81RestoreScroll(el,snap);return true;}
function setHTML(el,h){setElHTML(el,h);}
const PANEL_SIG=Object.create(null);
function panelSigEqual(name,data){let sig;try{sig=JSON.stringify(data);}catch(e){return false;}return PANEL_SIG[name]===sig;}
function panelSigStore(name,data){try{PANEL_SIG[name]=JSON.stringify(data);}catch(e){}}
function panelDataUnchanged(name,data){let sig;try{sig=JSON.stringify(data);}catch(e){return false;}if(PANEL_SIG[name]===sig)return true;PANEL_SIG[name]=sig;return false;}
function setText(el,t){if(typeof el==="string")el=$(el);if(el&&el.textContent!==t)el.textContent=t;}
function setCls(el,c){if(typeof el==="string")el=$(el);if(el&&el.className!==c)el.className=c;}
function toast(m){const t=$("toast");t.textContent=m;t.style.display="block";clearTimeout(toast._t);toast._t=setTimeout(()=>t.style.display="none",5500);}
function slotInfo(j){const pos=(j&&j.positions)||[],rk=(j&&j.risk)||{},sv=(j&&j.slots)||{};const maxN=Number(rk.MAX_OPEN_POSITIONS)||Number(sv.perps_max)||3;const maxY=Number(rk.MAX_OPEN_POLY)||Number(sv.poly_max)||3;const perpsOpen=pos.filter(p=>normS(p.sleeve)!=="PREDICTION").length;const polyOpen=pos.filter(p=>normS(p.sleeve)==="PREDICTION").length;return {perpsOpen,polyOpen,maxN,maxY,label:"Perps "+perpsOpen+"/"+maxN+" · Poly "+polyOpen+"/"+maxY};}
let mxRaf=null,mxCols=[],mxFont=13;
const MX_CHARS="01アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヲン$BTCETHSOX<>//=+*";
function initMatrix(){const cv=$("matrixRain");if(!cv)return;const dpr=Math.min(window.devicePixelRatio||1,1.5);cv.width=Math.floor(window.innerWidth*dpr);cv.height=Math.floor(window.innerHeight*dpr);const ctx=cv.getContext("2d");ctx.setTransform(dpr,0,0,dpr,0,0);const cols=Math.ceil(window.innerWidth/18);mxCols=Array.from({length:cols},()=>Math.random()*-30);let last=0;function step(ts){if(!ui.fx){mxRaf=null;return;}mxRaf=requestAnimationFrame(step);if(ts-last<65)return;last=ts;ctx.fillStyle="rgba(4,7,6,0.16)";ctx.fillRect(0,0,window.innerWidth,window.innerHeight);ctx.font=mxFont+"px monospace";for(let i=0;i<mxCols.length;i++){const ch=MX_CHARS[Math.floor(Math.random()*MX_CHARS.length)];const x=i*18,y=mxCols[i]*18,r=Math.random();ctx.fillStyle=r>0.92?"#c850ff":(r>0.80?"#00f0ff":"#00ff88");ctx.fillText(ch,x,y);if(y>window.innerHeight&&Math.random()>0.975)mxCols[i]=0;else mxCols[i]+=0.85;}}if(mxRaf)cancelAnimationFrame(mxRaf);if(ui.fx)mxRaf=requestAnimationFrame(step);}
function applyFxUI(){document.body.classList.toggle("fx-off",!ui.fx);const b=$("btnFx");if(b){b.textContent="MATRIX FX: "+(ui.fx?"ON":"OFF");b.classList.toggle("off",!ui.fx);}if(ui.fx&&!mxRaf)initMatrix();}
function toggleMatrixFx(){ui.fx=!ui.fx;saveUI();applyFxUI();}
window.addEventListener("resize",()=>{if(ui.fx)initMatrix();});
applyFxUI();

/* ---------------- GB-27 INTEL tab ---------------- */
const INTEL_COINS=["BTC","ETH","SOL","HYPE","DOGE","SUI","WIF","TAO","XRP"];
let INTEL=null,intelCoin="BTC",intelBusy=false,intelTimer=null;
function inEsc(x){return String(x==null?"":x).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));}
function inNA(v,f){if(v==null||v===""||!isFinite(Number(v)))return "n/a";return f?f(Number(v)):String(v);}
function inUsd(v){if(v==null||!isFinite(Number(v)))return "n/a";const n=Number(v),a=Math.abs(n),sg=n<0?"-":"";if(a>=1e9)return sg+"$"+(a/1e9).toFixed(2)+"B";if(a>=1e6)return sg+"$"+(a/1e6).toFixed(2)+"M";if(a>=1e3)return sg+"$"+(a/1e3).toFixed(1)+"K";if(a>=10)return sg+"$"+a.toFixed(0);return sg+"$"+a.toFixed(a>=0.01||a===0?2:4);}
function inPx(v){if(v==null||!isFinite(Number(v)))return "n/a";const n=Number(v);return n>=1000?n.toLocaleString("en-US",{maximumFractionDigits:1}):n>=1?n.toFixed(3):n.toPrecision(4);}
function inSgn(v,d,suf){if(v==null||!isFinite(Number(v)))return "n/a";const n=Number(v);return (n>0?"+":"")+n.toFixed(d==null?2:d)+(suf||"");}
function inCol(p){if(p==null||!isFinite(Number(p)))return "#5d7268";p=Number(p);if(p>=0.25)return "#00ff88";if(p<=-0.25)return "#ff2a85";return "#00f0ff";}
function inDur(s){if(s==null)return "n/a";s=Number(s);if(s<60)return s+"s";if(s<3600)return Math.floor(s/60)+"m "+(s%60)+"s";return Math.floor(s/3600)+"h "+Math.floor((s%3600)/60)+"m";}
function inPolar(cx,cy,r,deg){const a=deg*Math.PI/180;return [cx+r*Math.cos(a),cy-r*Math.sin(a)];}
function inArc(cx,cy,r,d1,d2){const [x1,y1]=inPolar(cx,cy,r,d1),[x2,y2]=inPolar(cx,cy,r,d2);return "M "+x1.toFixed(2)+" "+y1.toFixed(2)+" A "+r+" "+r+" 0 0 1 "+x2.toFixed(2)+" "+y2.toFixed(2);}
function inGaugeSvg(p,lean){const cx=130,cy=118,r=92;let g='<svg viewBox="0 0 260 150" style="width:100%;max-width:300px;display:block;margin:0 auto">';
 g+='<defs><linearGradient id="inGG" x1="0" x2="1"><stop offset="0" stop-color="#ff2a85"/><stop offset="0.5" stop-color="#00f0ff"/><stop offset="1" stop-color="#00ff88"/></linearGradient><filter id="inGlow"><feGaussianBlur stdDeviation="2.2" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>';
 g+='<path d="'+inArc(cx,cy,r,180,0)+'" fill="none" stroke="rgba(255,255,255,0.06)" stroke-width="16"/>';
 g+='<path d="'+inArc(cx,cy,r,180,0)+'" fill="none" stroke="url(#inGG)" stroke-width="12" opacity="0.85" filter="url(#inGlow)"/>';
 [-1,-0.45,-0.25,0,0.25,0.45,1].forEach(t=>{const d=180-(t+1)/2*180;const [x1,y1]=inPolar(cx,cy,r-12,d),[x2,y2]=inPolar(cx,cy,r+12,d);g+='<line x1="'+x1+'" y1="'+y1+'" x2="'+x2+'" y2="'+y2+'" stroke="rgba(255,255,255,0.45)" stroke-width="'+(t===0?2:1)+'"/>';});
 [["-1",-1],["0",0],["+1",1]].forEach(([t,v])=>{const d=180-(v+1)/2*180;const [x,y]=inPolar(cx,cy,r+22,d);g+='<text x="'+x+'" y="'+(y+4)+'" fill="#7f9a8d" font-size="10" font-family="monospace" text-anchor="middle">'+t+'</text>';});
 if(p!=null&&isFinite(Number(p))){const v=Math.max(-1,Math.min(1,Number(p)));const d=180-(v+1)/2*180;const [x,y]=inPolar(cx,cy,r-6,d);g+='<line x1="'+cx+'" y1="'+cy+'" x2="'+x.toFixed(2)+'" y2="'+y.toFixed(2)+'" stroke="#fff" stroke-width="3" stroke-linecap="round" filter="url(#inGlow)"/>';}
 g+='<circle cx="'+cx+'" cy="'+cy+'" r="6" fill="#07110e" stroke="#fff" stroke-width="2"/>';
 g+='<text x="'+cx+'" y="'+(cy+26)+'" fill="'+inCol(p)+'" font-size="22" font-weight="800" font-family="monospace" text-anchor="middle">'+(p==null?"n/a":inSgn(p,2))+'</text></svg>';
 return g;}
function inCompBar(label,v,w){let bar="";if(v!=null&&isFinite(Number(v))){const x=Math.max(-1,Math.min(1,Number(v)));const pct=Math.abs(x)*50;bar='<i style="'+(x>=0?'left:50%;':'right:50%;')+'width:'+pct.toFixed(1)+'%;background:'+(x>=0?'#00ff88':'#ff2a85')+';box-shadow:0 0 8px '+(x>=0?'#00ff88':'#ff2a85')+'"></i>';}
 return '<div class="in-comp"><span>'+label+' <span style="opacity:.6">'+w+'</span></span><div class="in-track">'+bar+'<b></b></div><span style="text-align:right;color:'+inCol(v)+'">'+(v==null?"n/a":inSgn(v,2))+'</span></div>';}
function inFngSvg(fg){if(!fg||fg.value==null)return '<div class="dim mono" style="font-size:11px">n/a (Fear &amp; Greed feed unavailable)</div>';
 const cx=110,cy=100,r=74;const val=Number(fg.value),live=fg.live_value==null?null:Number(fg.live_value);
 const col=v=>v<25?"#ff2a85":v<45?"#ffb800":v<55?"#00f0ff":"#00ff88";
 let g='<svg viewBox="0 0 220 128" style="width:100%;max-width:240px;display:block;margin:0 auto"><defs><linearGradient id="fgG" x1="0" x2="1"><stop offset="0" stop-color="#ff2a85"/><stop offset="0.5" stop-color="#ffb800"/><stop offset="1" stop-color="#00ff88"/></linearGradient></defs>';
 g+='<path d="'+inArc(cx,cy,r,180,0)+'" fill="none" stroke="url(#fgG)" stroke-width="12" opacity="0.85"/>';
 const needle=(v,c,w)=>{const d=180-Math.max(0,Math.min(100,v))/100*180;const [x,y]=inPolar(cx,cy,r-8,d);return '<line x1="'+cx+'" y1="'+cy+'" x2="'+x.toFixed(2)+'" y2="'+y.toFixed(2)+'" stroke="'+c+'" stroke-width="'+w+'" stroke-linecap="round"/>';};
 if(live!=null)g+=needle(live,"#00f0ff",2);
 g+=needle(val,"#fff",3.5)+'<circle cx="'+cx+'" cy="'+cy+'" r="5" fill="#07110e" stroke="#fff" stroke-width="2"/>';
 g+='<text x="'+cx+'" y="'+(cy+24)+'" fill="'+col(val)+'" font-size="20" font-weight="800" font-family="monospace" text-anchor="middle">'+val+'</text></svg>';
 const it=fg.intraday||{};
 g+='<div style="text-align:center;font:800 11px/1.3 var(--mono);color:'+col(val)+'">'+inEsc(fg.classification||"")+'</div>';
 g+='<div class="in-kv" style="margin-top:6px"><span>Daily index (white)</span><span>'+val+'</span></div>';
 g+='<div class="in-kv"><span>Live blend (cyan)</span><span style="color:var(--cyn)">'+(live==null?"n/a":live)+'</span></div>';
 g+='<div class="in-kv"><span>BTC 15m / 1h / 4h</span><span>'+inSgn(it["15m"],2,"%")+' / '+inSgn(it["1h"],2,"%")+' / '+inSgn(it["4h"],2,"%")+'</span></div>';
 g+='<div class="in-kv" style="border:0"><span>Intraday shift</span><span>'+(it.shift_pts==null?"n/a":inSgn(it.shift_pts,1," pts"))+'</span></div>';
 return g;}
function renderIntelPills(){const cs=(INTEL&&INTEL.coins)||{};let h="";INTEL_COINS.forEach(k=>{const c=cs[k]||{};const p=c.pressure;h+='<button class="in-pill'+(k===intelCoin?" on":"")+'" data-coin="'+k+'"><span class="in-dot" style="background:'+inCol(p)+';box-shadow:0 0 7px '+inCol(p)+'"></span>'+k+'<span class="pv" style="color:'+inCol(p)+'">'+(p==null?"n/a":inSgn(p,2))+'</span></button>';});
 setHTML("intelPills",h);}
function renderIntel(){
 const deepSig=intelDataSig();
 if(INTEL_DEEP_SIG!==null&&panelSigEqual("intelDeep",deepSig)&&intelHostsFilled(["intelPills","inGauge"]))return;
 INTEL_DEEP_SIG=null;
 renderIntelPills();const meta=$("intelMeta");if(!INTEL||!INTEL.ok){if(meta)meta.textContent=(INTEL&&INTEL.error)||"Intel snapshot not available yet";return;}
 const c=(INTEL.coins||{})[intelCoin];const age=INTEL.age_sec;
 if(meta)setElHTML(meta,'snapshot '+(age==null?"n/a":Math.round(age)+"s old")+' · refresh '+(INTEL.refresh_sec==null?"n/a":INTEL.refresh_sec+"s")+' · '+(INTEL.stale?'<span class="dn">STALE</span>':'<span class="up">LIVE</span>')+' · public Hyperliquid / Coinbase / alternative.me feeds');
 if(!c){setHTML("inRead","No Intel for "+intelCoin+" yet.");return;}
 $("inPressCoin").textContent=intelCoin+" · mark "+inPx(c.mark);
 const comps=c.pressure_components||{};const w=(INTEL.weights)||{book:.45,flow:.30,premium:.15,funding:.10};
 let gh=inGaugeSvg(c.pressure,c.lean);
 gh+='<div style="text-align:center;margin:2px 0 8px"><span class="in-lean" style="color:'+inCol(c.pressure)+'">'+inEsc(c.lean||"n/a")+'</span></div>';
 gh+=inCompBar("Book depth",comps.book,"×"+w.book)+inCompBar("Taker flow",comps.flow,"×"+w.flow)+inCompBar("Spot premium",comps.premium,c.coinbase_listed===false?"n/list":"×"+w.premium)+inCompBar("Funding",comps.funding,"×"+w.funding);
 gh+='<div class="dim mono" style="font-size:9.5px;margin-top:6px">Votes in BRAIN: ≥ +0.25 LONG · ≤ -0.25 SHORT · flat abstains'+(c.fresh===false?' · <span class="dn">stale, abstains</span>':'')+'</div>';
 setHTML("inGauge",gh);
 setHTML("inRead",inEsc(c.narrative||"n/a").replace(/^([A-Z]+:)/,"<b>$1</b>"));
 const b=c.book||{},fl=c.flow||{},pr=c.premium;
 let rk='<div class="in-kv"><span>Mark / Oracle</span><span>'+inPx(c.mark)+' / '+inPx(c.oracle)+'</span></div>';
 rk+='<div class="in-kv"><span>Book imbalance (weighted)</span><span style="color:'+inCol(b.imbalance)+'">'+inSgn(b.imbalance,2)+'</span></div>';
 rk+='<div class="in-kv"><span>Flow imbalance</span><span style="color:'+inCol(fl.imbalance)+'">'+inSgn(fl.imbalance,2)+'</span></div>';
 rk+='<div class="in-kv" style="border:0"><span>Coinbase premium</span><span>'+(c.coinbase_listed===false?"n/a (not listed on Coinbase)":(pr?inSgn(pr.bps,2," bps"):"n/a"))+'</span></div>';
 if(c.errors&&c.errors.length)rk+='<div class="dn mono" style="font-size:10px;margin-top:4px">feeds unavailable: '+inEsc(c.errors.join(", "))+'</div>';
 setHTML("inReadKv",rk);
 setHTML("inFng",inFngSvg(INTEL.fear_greed));
 // book mirror
 let bh="";const bands=b.bands||{};
 if(!b.bands){bh='<div class="dim mono" style="font-size:11px">n/a (L2 book unavailable)</div>';}else{
  let mx=0;["0.25","0.50","1.00","2.00"].forEach(k=>{const x=bands[k]||{};mx=Math.max(mx,x.bid_usd||0,x.ask_usd||0);});
  bh+='<div class="in-band" style="color:var(--mut);font-size:9.5px"><span></span><span style="text-align:right;color:var(--grn)">BIDS</span><span style="text-align:center">BAND</span><span style="color:var(--mag)">ASKS</span><span></span></div>';
  [["0.25","±0.25%"],["0.50","±0.5%"],["1.00","±1.0%"],["2.00","±2.0%"]].forEach(([k,l])=>{const x=bands[k]||{};const bw=mx?(x.bid_usd||0)/mx*100:0,aw=mx?(x.ask_usd||0)/mx*100:0;
   bh+='<div class="in-band"><span style="text-align:right;color:var(--grn)">'+inUsd(x.bid_usd)+'</span><div class="in-bar l"><i style="width:'+bw.toFixed(1)+'%"></i></div><span style="text-align:center">'+l+'</span><div class="in-bar r"><i style="width:'+aw.toFixed(1)+'%"></i></div><span style="color:var(--mag)">'+inUsd(x.ask_usd)+'</span></div>';});
  bh+='<div class="in-kv" style="margin-top:6px"><span>Bid/Ask ratio within ±1%</span><span>'+(b.ratio_1pct==null?"n/a":Number(b.ratio_1pct).toFixed(2)+"x")+'</span></div>';
  bh+='<div class="in-kv" style="border:0"><span>Best bid / mid / best ask</span><span>'+inPx(b.best_bid)+' / '+inPx(b.mid)+' / '+inPx(b.best_ask)+'</span></div>';}
 setHTML("inBook",bh);
 // flow
 let fh="";if(!fl||fl.buy_ratio==null){fh='<div class="dim mono" style="font-size:11px">Taker flow: n/a</div>';}else{const bp=fl.buy_ratio*100;
  fh+='<div class="in-flow"><div style="width:'+bp.toFixed(1)+'%;background:linear-gradient(90deg,#00ff88,#00f0ff)">BUY '+bp.toFixed(0)+'%</div><div style="flex:1;justify-content:flex-end;text-align:right;background:linear-gradient(90deg,#c850ff,#ff2a85)">SELL '+(100-bp).toFixed(0)+'%</div></div>';
  fh+='<div class="in-kv" style="margin-top:6px"><span>Taker buy / sell</span><span><span class="up">'+inUsd(fl.buy_usd)+'</span> / <span class="dn">'+inUsd(fl.sell_usd)+'</span></span></div>';
  fh+='<div class="in-kv"><span>Net delta</span><span style="color:'+(fl.delta_usd>=0?'var(--grn)':'var(--mag)')+'">'+inUsd(fl.delta_usd)+'</span></div>';
  fh+='<div class="in-kv"><span>Sample</span><span>'+fl.trades+' live trades over '+inDur(fl.window_sec)+' (rolling 15m)</span></div>';}
 if(c.coinbase_listed===false){fh+='<div class="in-kv" style="border:0"><span>Coinbase spot vs HL perp</span><span>n/a ('+intelCoin+' not listed on Coinbase)</span></div>';}
 else if(!pr){fh+='<div class="in-kv" style="border:0"><span>Coinbase spot vs HL perp</span><span>n/a</span></div>';}
 else{const pc=pr.bps>=0?'var(--grn)':'var(--mag)';
  fh+='<div class="in-kv"><span>Coinbase spot</span><span>'+inPx(pr.spot)+'</span></div><div class="in-kv"><span>Hyperliquid perp mark</span><span>'+inPx(pr.hl_mark)+'</span></div>';
  fh+='<div class="in-kv" style="border:0"><span>Coinbase premium</span><span style="color:'+pc+'">'+inSgn(pr.bps,2," bps")+' ('+inSgn(pr.pct,3,"%)")+'</span></div>';
  fh+='<div class="dim mono" style="font-size:9.5px;margin-top:4px">'+(pr.bps>=0?"Positive premium: US spot buyers paying up vs the perp.":"Negative premium: spot trading below the perp (softer US spot demand).")+'</div>';}
 setHTML("inFlow",fh);
 // walls
 const ws=c.walls||[];let wh="";
 if(!ws.length){wh='<div class="dim mono" style="font-size:11px">'+(b.bands?"No resting level ≥3× the median size within ±2% right now.":"n/a")+'</div>';}
 else{wh='<table class="in-walls"><tr><th>SIDE</th><th>PRICE</th><th>DISTANCE</th><th>SIZE</th><th>× MEDIAN</th><th>STANDING</th></tr>';
  ws.slice().sort((a,z)=>a.dist_pct-z.dist_pct).forEach(x=>{const col=x.side==="bid"?"var(--grn)":"var(--mag)";wh+='<tr><td style="color:'+col+';font-weight:800">'+x.side.toUpperCase()+' WALL</td><td>'+inPx(x.px)+'</td><td>'+Number(x.dist_pct).toFixed(3)+'%</td><td>'+inUsd(x.usd)+'</td><td>'+Number(x.x_median).toFixed(1)+'×</td><td>'+inDur(x.standing_sec)+'</td></tr>';});wh+='</table>';}
 setHTML("inWalls",wh);
 // troops
 const sh=((INTEL.shadow||{})[intelCoin])||null;let th="";
 th+='<div class="in-kv"><span>Open interest</span><span>'+inUsd(c.open_interest_usd)+'</span></div>';
 th+='<div class="in-kv"><span>OI change'+(c.oi_change_window_sec?' ('+inDur(c.oi_change_window_sec)+')':'')+'</span><span>'+(c.oi_change_pct==null?"n/a (building history)":inSgn(c.oi_change_pct,2,"%"))+'</span></div>';
 th+='<div class="in-kv"><span>Funding (annualized)</span><span>'+(c.funding_annual_pct==null?"n/a":inSgn(c.funding_annual_pct,2,"% APR"))+'</span></div>';
 th+='<div class="in-kv"><span>24h volume</span><span>'+inUsd(c.volume_24h_usd)+'</span></div>';
 th+='<div class="in-kv"><span>SHADOW whale lean '+gb90Badge({mode:(INTEL&&INTEL.shadow_mode)||"PAPER"})+'</span><span>'+(sh?inEsc(sh.vote)+' <span class="dim">('+inEsc(sh.long_whales==null?"?":sh.long_whales)+' long / '+inEsc(sh.short_whales==null?"?":sh.short_whales)+' short)</span>':"n/a")+'</span></div>';
 const em=c.expected_move||{};th+='<div class="in-em">';[["15m","15m"],["1h","1h"],["4h","4h"]].forEach(([k,l])=>{const e=em[k];th+='<div>'+l+' EXPECTED MOVE<b>'+(e&&e.pct!=null?"±"+Number(e.pct).toFixed(2)+"%":"n/a")+'</b>'+(e&&e.usd!=null?"±"+inUsd(e.usd):"")+'</div>';});th+='</div>';
 th+='<div class="dim mono" style="font-size:9.5px;margin-top:5px">Median candle high-low range, scaled by funding/OI fuel '+(c.fuel==null?"n/a":Number(c.fuel).toFixed(2))+'.</div>';
 setHTML("inTroops",th);
 if(intelHostsFilled(["intelPills","inGauge"])){INTEL_DEEP_SIG=deepSig;panelSigStore("intelDeep",deepSig);}
}
/* ---------------- GB-32 Polymarket Intel view ---------------- */
let intelView="perps",piSel=null,piTick=null;
function piNum(v){return v!=null&&v!==""&&isFinite(Number(v));}
function piC(v){return piNum(v)?Math.round(Number(v)*100)+"¢":"n/a";}
function piPct(v){return piNum(v)?Math.round(Number(v)*100)+"%":"n/a";}
function piE(v){return piNum(v)?((Number(v)>0?"+":"")+Number(v).toFixed(1)+"%"):"n/a";}
function piP(v){return piNum(v)?((Number(v)>0?"+":"")+Number(v).toFixed(2)):"n/a";}
function piMMSS(sec){if(!piNum(sec))return "--:--";sec=Math.max(0,Math.floor(Number(sec)));const m=Math.floor(sec/60),s=sec%60;return (m<10?"0":"")+m+":"+(s<10?"0":"")+s;}
function piLeft(m,age){if(piNum(m.window_end_ts))return Number(m.window_end_ts)-Date.now()/1000;if(piNum(m.t_left_sec))return Number(m.t_left_sec)-(piNum(age)?Number(age):0);return null;}
const PI_GATE={READY:"#00ff9d",WAITING:"#00e5ff",OFF_BAND:"#8aa0b8",WINDOW_GUARD:"#a855f7",COOLDOWN:"#ffb800",VETOED:"#ff2d78"};
const PI_AL={ALIGNED:"#00ff9d",DIVERGENT:"#ffb800",VETOED:"#ff2d78",NEUTRAL:"#8aa0b8"};
function piBadge(t,col){t=t||"n/a";return '<span class="pi-badge" style="color:'+(col||"#8aa0b8")+'">'+inEsc(t)+'</span>';}
function piPressBar(p){if(!piNum(p))return '<span class="pi-mu">n/a</span>';p=Math.max(-1,Math.min(1,Number(p)));const w=Math.abs(p)*50;const st=p>=0?('left:50%;width:'+w.toFixed(1)+'%;background:linear-gradient(90deg,#00e5ff,#00ff9d);box-shadow:0 0 8px rgba(0,255,157,.6)'):('right:50%;width:'+w.toFixed(1)+'%;background:linear-gradient(270deg,#a855f7,#ff2d78);box-shadow:0 0 8px rgba(255,45,120,.6)');return '<span class="pi-press"><i style="'+st+'"></i><b></b></span>';}
function piPressCol(p){if(!piNum(p))return "#8aa0b8";p=Number(p);return p>=0.15?"#00ff9d":(p<=-0.15?"#ff2d78":"#00e5ff");}
function piDetail(m){const S=m.sides||{},U=S.UP||{},D=S.DOWN||{};let h='<div class="pi-dgrid"><div><h4>'+inEsc(m.coin)+' '+inEsc(m.tf)+' · UP / DOWN sides</h4>';
 [["UP",U,"pi-up"],["DOWN",D,"pi-dn"]].forEach(([k,s,c])=>{h+='<div class="pi-dk"><span class="'+c+'">'+k+' bid / ask</span><span>'+piC(s.bid)+' / '+piC(s.ask)+'</span></div><div class="pi-dk"><span class="'+c+'">'+k+' maker entry · fair</span><span>'+piC(s.entry)+' · '+piPct(s.fair)+'</span></div><div class="pi-dk"><span class="'+c+'">'+k+' edge · stressed</span><span>'+piE(s.edge_pct)+' · '+piE(s.stressed_edge_pct)+(s.in_band?' · <span class="pi-up">in band</span>':' · <span class="pi-mu">off band</span>')+'</span></div>';if(s.gate&&s.gate!=="ok")h+='<div class="pi-dk"><span>'+k+' book note</span><span>'+inEsc(s.gate)+'</span></div>';});
 h+='</div><div><h4>CLOB depth within ±10¢</h4>';
 const vals=[["UP bids (buy UP)",m.up_bid_usd,"#00ff9d"],["DOWN asks (sell DOWN)",m.down_ask_usd,"#00ff9d"],["DOWN bids (buy DOWN)",m.down_bid_usd,"#ff2d78"],["UP asks (sell UP)",m.up_ask_usd,"#ff2d78"]];
 const mx=Math.max(1,...vals.map(v=>piNum(v[1])?Number(v[1]):0));
 vals.forEach(v=>{const w=piNum(v[1])?Math.max(1,Number(v[1])/mx*100):0;h+='<div class="pi-dbar"><span class="pi-mu">'+v[0]+'</span><div class="t"><i style="width:'+w.toFixed(1)+'%;background:'+v[2]+';opacity:.85"></i></div><span style="text-align:right">'+inUsd(v[1])+'</span></div>';});
 h+='<div class="pi-dk" style="margin-top:4px"><span>CLOB pressure · lean</span><span style="color:'+piPressCol(m.clob_pressure)+'">'+piP(m.clob_pressure)+' · '+inEsc(m.clob_lean||"FLAT")+'</span></div><div class="pi-dk"><span>CLOB veto side</span><span>'+(m.clob_veto_side?'<span class="pi-dn">'+inEsc(m.clob_veto_side)+'</span>':'none')+'</span></div>';
 h+='</div><div><h4>Market &amp; ORACLE</h4><div class="pi-dk"><span>Question</span><span style="text-align:right">'+inEsc(m.question||"n/a")+'</span></div><div class="pi-dk"><span>Spot vs window open</span><span>'+(piNum(m.delta_pct)?inSgn(m.delta_pct,3,"%"):"n/a")+'</span></div><div class="pi-dk"><span>Perps Intel pressure</span><span>'+piP(m.perps_pressure)+(m.perps_lean?' · '+inEsc(m.perps_lean):'')+'</span></div><div class="pi-dk"><span>Alignment</span><span>'+piBadge(m.alignment,PI_AL[m.alignment])+'</span></div><div class="pi-dk"><span>Volume · liquidity</span><span>'+inUsd(m.volume_usd)+' · '+inUsd(m.liquidity_usd)+'</span></div><div class="pi-dk"><span>ORACLE gate</span><span>'+piBadge(m.oracle_status,PI_GATE[m.oracle_status])+'</span></div><div style="font-size:10.5px;color:#d8ffe9;margin-top:5px;line-height:1.45">'+inEsc(m.oracle_reason||"")+'</div></div></div>';
 return h;}
function renderPolyIntel(){const P=(INTEL&&INTEL.polymarket)||null;const strip=$("piStrip"),body=$("piBody");if(!strip||!body)return;
 if(!P||!P.ok){setElHTML(strip,'<div class="pi-stat" style="grid-column:1/-1"><span>Polymarket Intel</span><b style="font-size:13px">'+inEsc((P&&P.error)||"Polymarket Intel not written yet")+'</b></div>');setElHTML(body,'');return;}
 const ms=Array.isArray(P.markets)?P.markets:[],age=P.age_sec;
 const stat=(l,v,c)=>'<div class="pi-stat"><span>'+l+'</span><b style="color:'+(c||"#fff")+'">'+v+'</b></div>';
 setElHTML(strip,stat("Active Markets",(P.live_count!=null?P.live_count:ms.length),"#00e5ff")+stat("Ready to Enter",(P.ready_count||0),(P.ready_count?"#00ff9d":"#fff"))+stat("Perps-Aligned",(P.aligned_count||0),"#00ff9d")+stat("Intel / CLOB Vetoed",(P.vetoed_count||0),(P.vetoed_count?"#ff2d78":"#fff"))+stat("Avg Spread",(piNum(P.avg_spread_cents)?Number(P.avg_spread_cents).toFixed(1)+"¢":"n/a"),"#c084fc")+stat("Total CLOB Depth",inUsd(P.total_clob_depth_usd),"#00e5ff")+stat("Snapshot Age",(piNum(age)?Math.round(age)+"s":"n/a")+(P.stale?' <span style="font-size:10px;color:#ff2d78">STALE</span>':' <span style="font-size:10px;color:#00ff9d">LIVE</span>')));
 let h="";
 ms.forEach(m=>{const key=m.coin+"-"+m.tf,side=m.best_side||"",sc=side==="UP"?"pi-up":(side==="DOWN"?"pi-dn":"pi-mu");
  const edCol=piNum(m.edge_pct)?(Number(m.edge_pct)>=5?"#00ff9d":(Number(m.edge_pct)>0?"#00e5ff":"#ff2d78")):"#8aa0b8";
  const depth=(piNum(m.up_bid_usd)?Number(m.up_bid_usd):0)+(piNum(m.up_ask_usd)?Number(m.up_ask_usd):0)+(piNum(m.down_bid_usd)?Number(m.down_bid_usd):0)+(piNum(m.down_ask_usd)?Number(m.down_ask_usd):0);
  const cell=(lab,val)=>'<div><span class="pi-lab">'+lab+'</span><span class="pi-val">'+val+'</span></div>';
  h+='<div class="pi-card'+(piSel===key?" sel":"")+'" data-pi="'+inEsc(key)+'">';
  h+='<div class="pi-top"><div class="l"><span class="pi-coin">'+inEsc(m.coin||"?")+'</span><span class="pi-tf'+(m.tf==="1h"?" h1":(String(m.tf).toLowerCase()==="4h"?" h4":""))+'">'+inEsc(m.tf||"")+'</span><span class="pi-cd">'+piMMSS(piLeft(m,age))+'</span><span class="pi-lab" style="display:inline;margin-left:3px">left</span></div><div>'+piBadge(m.oracle_status,PI_GATE[m.oracle_status])+'</div></div>';
  h+='<div class="pi-line">'+cell('UP bid / ask','<span class="pi-up">'+piC(m.up_bid)+' / '+piC(m.up_ask)+'</span>')+cell('DOWN bid / ask','<span class="pi-dn">'+piC(m.down_bid)+' / '+piC(m.down_ask)+'</span>')+cell('Fair UP · DOWN',piPct(m.fair_p_up)+' · '+piPct(m.fair_p_down))+cell('Best side · Edge','<span class="'+sc+'" style="font-weight:800">'+(side||"n/a")+'</span> <span style="color:'+edCol+';font-weight:800">'+piE(m.edge_pct)+'</span>')+'</div>';
  h+='<div class="pi-line2"><div><span class="pi-lab">CLOB pressure · depth · spread</span><span class="pi-val">'+piPressBar(m.clob_pressure)+' <span style="color:'+piPressCol(m.clob_pressure)+';font-weight:800">'+piP(m.clob_pressure)+'</span> <span class="pi-mu">'+inEsc(m.clob_lean||"FLAT")+'</span></span><span class="pi-sub">depth '+inUsd(depth)+' · spread '+(piNum(m.spread_cents)?Number(m.spread_cents).toFixed(1)+"¢":"n/a")+' · entry '+piC(m.best_entry)+'</span></div>';
  h+='<div><span class="pi-lab">Band '+((Array.isArray(P.band)&&piNum(P.band[0])&&piNum(P.band[1]))?(Math.round(Number(P.band[0])*100)+"–"+Math.round(Number(P.band[1])*100)+"¢"):"—")+'</span><span class="pi-val" style="margin-top:3px">'+(m.in_band?piBadge("IN BAND","#00ff9d"):piBadge("OFF BAND","#8aa0b8"))+'</span></div>';
  h+='<div><span class="pi-lab">Perps vs Poly</span><span class="pi-val" style="margin-top:3px">'+piBadge(m.alignment,PI_AL[m.alignment])+'</span><span class="pi-sub">perps '+piP(m.perps_pressure)+' · poly '+piP(m.clob_pressure)+'</span></div></div>';
  h+='<div class="pi-reason" title="'+inEsc(m.oracle_reason||"")+'">ORACLE: '+inEsc(m.oracle_reason||"n/a")+'</div>';
  h+='</div>';
  if(piSel===key)h+='<div class="pi-detail-card">'+piDetail(m)+'</div>';});
 if(!ms.length)h='<div class="pi-mu">No Polymarket markets in the latest scan.</div>';
 setElHTML(body,h);}
function piApplyView(){const pv=$("intelPerpsView"),qv=$("intelPolyView");if(pv)pv.hidden=intelView!=="perps";if(qv)qv.hidden=intelView!=="poly";document.querySelectorAll("#intelViewSwitch .pi-sw").forEach(b=>b.classList.toggle("on",b.dataset.iv===intelView));if(intelView==="poly")renderPolyIntel();}
document.addEventListener("click",ev=>{const t=ev.target;if(!t||!t.closest)return;const sw=t.closest("#intelViewSwitch .pi-sw");if(sw){intelView=sw.dataset.iv==="poly"?"poly":"perps";piApplyView();return;}const r=t.closest("#piBody .pi-card");if(r){piSel=(piSel===r.dataset.pi)?null:r.dataset.pi;renderPolyIntel();}});

/* ---------------- GB-46 INTEL overview HUD ---------------- */
function i46Num(v){return v!=null&&v!==""&&isFinite(Number(v));}
function i46Vote(p,fresh){if(fresh===false||!i46Num(p))return "neutral";p=Number(p);return p>=0.25?"long":(p<=-0.25?"short":"neutral");}
function i46Meter(p,thr){const ok=i46Num(p),v=ok?Math.max(-1,Math.min(1,Number(p))):0,w=Math.abs(v)*50;
 let h='<div class="i46-meter">';
 if(ok)h+='<div class="fill '+(v>=0?"pos":"neg")+'" style="'+(v>=0?"left:50%;":"right:50%;")+'width:'+w.toFixed(1)+'%"></div>';
 (thr||[]).forEach(t=>{h+='<i class="tk" style="left:'+(((t+1)/2)*100).toFixed(2)+'%"></i>';});
 h+='<i class="zero"></i>';
 if(ok)h+='<i class="dot" style="left:'+(((v+1)/2)*100).toFixed(1)+'%"></i>';
 return h+'</div>';}
function i46Strip(){const host=$("i46Strip");if(!host)return;
 const I=INTEL||{},cs=I.coins||{},order=(Array.isArray(I.coins_order)&&I.coins_order.length)?I.coins_order:INTEL_COINS;
 let L=0,S=0,N=0;order.forEach(k=>{const c=cs[k];if(!c)return;const v=i46Vote(c.pressure,c.fresh);if(v==="long")L++;else if(v==="short")S++;else N++;});
 const P=I.polymarket||null;
 const thr=(P&&i46Num(P.clob_veto_threshold))?Number(P.clob_veto_threshold):0.45;
 let band=(P&&Array.isArray(P.band)&&i46Num(P.band[0])&&i46Num(P.band[1]))?(Math.round(Number(P.band[0])*100)+"¢–"+Math.round(Number(P.band[1])*100)+"¢"):"73¢–78¢";if(P&&Array.isArray(P.band_15m)&&i46Num(P.band_15m[1]))band="15M "+Math.round(Number(P.band_15m[0])*100)+"¢–"+Math.round(Number(P.band_15m[1])*100)+"¢ · 1H/4H "+band;
 const pAge=P&&i46Num(P.age_sec)?Math.round(P.age_sec)+"s":"n/a",iAge=i46Num(I.age_sec)?Math.round(I.age_sec)+"s":"n/a";
 const live=(stale,ok)=>!ok?'<span class="i46-tag a">NO DATA</span>':(stale?'<span class="i46-tag m">STALE</span>':'<span class="i46-tag g">LIVE</span>');
 const ms=(P&&Array.isArray(P.markets))?P.markets:[];
 const vetoN=ms.filter(m=>m.clob_veto_side||m.oracle_status==="VETOED"||m.alignment==="VETOED").length;
 const bandN=ms.filter(m=>m.in_band).length;
 let h='<div class="i46-blk" style="--ac:#00ff88"><div class="t"><i></i>Perps Intel · Hyperliquid orderbook</div><div class="v">'+iAge+' <small style="font-size:10px;color:#6f9a8a">old</small> '+live(I.stale,I.ok)+'</div><div class="s"><span class="i46-tag g">▲ LONG '+L+'</span><span class="i46-tag m">▼ SHORT '+S+'</span><span class="i46-tag">● NEUTRAL '+N+'</span><span class="i46-tag c">VOTE AT |PRESSURE| ≥ 0.25</span>'+(I.refresh_sec!=null?'<span class="i46-tag">REFRESH '+inEsc(I.refresh_sec)+'s</span>':'')+'</div></div>';
 h+='<div class="i46-blk" style="--ac:#c850ff"><div class="t"><i></i>Polymarket CLOB Intel</div><div class="v">'+pAge+' <small style="font-size:10px;color:#6f9a8a">old</small> '+live(P&&P.stale,P&&P.ok)+'</div><div class="s"><span class="i46-tag p">CLOB VETO ±'+thr.toFixed(2)+'</span><span class="i46-tag c">'+ms.length+' MARKETS</span><span class="i46-tag '+(vetoN?"m":"")+'">'+vetoN+' VETOED</span>'+(P&&P.ready_count!=null?'<span class="i46-tag '+(P.ready_count?"g":"")+'">'+P.ready_count+' READY</span>':'')+'</div></div>';
 h+='<div class="i46-blk" style="--ac:#00f0ff"><div class="t"><i></i>Polymarket Entry Rule</div><div class="v" style="color:#7fffe0">'+band+'</div><div class="s"><span class="i46-tag c">◆ HOLD TO EXPIRY</span><span class="i46-tag">$0 MAKER FEE</span><span class="i46-tag '+(bandN?"g":"")+'">'+bandN+' IN BAND NOW</span></div></div>';
 setHTML(host,h);}
function i46Perps(){const host=$("i46Perps");if(!host)return;const I=INTEL||{},cs=I.coins||{};
 const order=(Array.isArray(I.coins_order)&&I.coins_order.length)?I.coins_order:INTEL_COINS;
 if(!I.ok){setHTML(host,'<div class="dim mono" style="font-size:11px">'+inEsc(I.error||"Intel snapshot not available yet")+'</div>');return;}
 let h="";order.forEach(k=>{const c=cs[k]||{},vote=i46Vote(c.pressure,c.fresh),b=c.book||{},pr=c.premium;
  const vc=vote==="long"?"#00ff88":(vote==="short"?"#ff2a85":"#8fc6d8");
  h+='<div class="i46-card v-'+vote+(k===intelCoin?" sel":"")+'" data-coin="'+inEsc(k)+'" title="Open '+inEsc(k)+' deep dive">';
  h+='<div class="i46-hd"><span class="i46-sym">'+inEsc(k)+'<small>mark '+inPx(c.mark)+'</small></span><span class="i46-vote '+vote+'">'+(c.fresh===false?"STALE":vote.toUpperCase())+'</span></div>';
  h+='<div class="i46-mrow"><span>−1.0 SHORT</span><b style="color:'+inCol(c.pressure)+'">'+(i46Num(c.pressure)?inSgn(c.pressure,2):"n/a")+' <span class="i46-lean" style="color:'+vc+'">'+inEsc(c.lean||"")+'</span></b><span>LONG +1.0</span></div>';
  h+=i46Meter(c.pressure,[-0.25,0.25]);
  h+='<div class="i46-scale"><span>−1.0</span><span>−0.25</span><span>0</span><span>+0.25</span><span>+1.0</span></div>';
  const premTxt=c.coinbase_listed===false?"n/list":(pr&&i46Num(pr.bps)?inSgn(pr.bps,1," bps"):"n/a");
  h+='<div class="i46-tele"><div><span>BOOK IMB</span><b style="color:'+inCol(b.imbalance)+'">'+inSgn(b.imbalance,2)+'</b></div><div><span>FUNDING APR</span><b>'+(i46Num(c.funding_annual_pct)?inSgn(c.funding_annual_pct,1,"%"):"n/a")+'</b></div><div><span>OI · PREM</span><b>'+inUsd(c.open_interest_usd)+'<small style="display:block;font:600 9px/1.2 var(--mono);color:#8fb5a8;margin-top:1px">prem '+premTxt+'</small></b></div></div>';
  h+='</div>';});
 setHTML(host,h);
 const mt=$("i46PerpsMeta");if(mt)mt.textContent=order.length+" coins · deep dive: "+intelCoin+" · click a coin to switch it";}
function i46Poly(){const host=$("i46Poly");if(!host)return;const P=(INTEL&&INTEL.polymarket)||null;
 if(!P||!P.ok){setHTML(host,'<div class="dim mono" style="font-size:11px">'+inEsc((P&&P.error)||"Polymarket Intel not written yet")+'</div>');return;}
 const ms=Array.isArray(P.markets)?P.markets:[],thr=i46Num(P.clob_veto_threshold)?Number(P.clob_veto_threshold):0.45;
 let h="";ms.forEach(m=>{
  const veto=!!(m.clob_veto_side||m.oracle_status==="VETOED"||m.alignment==="VETOED");
  const st=veto?"veto":(m.in_band?"band":"clear"),lab=veto?"VETOED":(m.in_band?"IN BAND":"CLEAR");
  const up=i46Num(m.up_mid)?m.up_mid:(i46Num(m.up_ask)?m.up_ask:m.up_bid),dn=i46Num(m.down_mid)?m.down_mid:(i46Num(m.down_ask)?m.down_ask:m.down_bid);
  h+='<div class="i46-card s-'+st+'">';
  h+='<div class="i46-hd"><span class="i46-sym">'+inEsc(m.coin||"?")+'<span class="i46-tf">'+inEsc(m.tf||"")+'</span><small>⏱ '+piMMSS(piLeft(m,P.age_sec))+'</small></span><span class="i46-vote '+st+'">'+lab+'</span></div>';
  h+='<div class="i46-ud"><div class="u"><span>UP</span>'+piC(up)+'</div><div class="d"><span>DOWN</span>'+piC(dn)+'</div></div>';
  h+='<div class="i46-mrow"><span>−1 DOWN</span><b style="color:'+piPressCol(m.clob_pressure)+'">'+piP(m.clob_pressure)+' <span class="i46-lean">'+inEsc(m.clob_lean||"FLAT")+'</span></b><span>UP +1</span></div>';
  h+=i46Meter(m.clob_pressure,[-thr,thr]);
  h+='<div class="i46-scale"><span>−1.0</span><span>−'+thr.toFixed(2)+'</span><span>0</span><span>+'+thr.toFixed(2)+'</span><span>+1.0</span></div>';
  h+='<div class="i46-foot"><span>ORACLE <b style="color:'+(PI_GATE[m.oracle_status]||"#8aa0b8")+'">'+inEsc(m.oracle_status||"n/a")+'</b></span><span>'+(m.clob_veto_side?'veto side <b style="color:#ff5aa0">'+inEsc(m.clob_veto_side)+'</b>':'no veto')+'</span><span>'+inEsc(m.alignment||"")+'</span></div>';
  h+='</div>';});
 if(!ms.length)h='<div class="dim mono" style="font-size:11px">No Polymarket markets in the latest scan.</div>';
 setHTML(host,h);
 const mt=$("i46PolyMeta");if(mt)mt.textContent="UP/DOWN mid prices · ticks mark the ±"+thr.toFixed(2)+" CLOB veto threshold";}
function i46Fund(){
  const host=$("i46Fund"),mt=$("i46FundMeta");if(!host)return;
  const F=(INTEL&&INTEL.fundamentals)||null;
  if(panelDataUnchanged("fundamentals",F)&&host.innerHTML)return;
  if(!F){setHTML(host,'<div class="dim mono" style="font-size:11px">Fundamentals snapshot not loaded yet.</div>');return;}
  const gs=String(F.guard_status||"CLEAR").toUpperCase();
  const pillCls=gs==="MACRO_BLACKOUT"?"macro":(gs==="NEWS_SHOCK"?"shock":"clear");
  const pillLbl=gs==="MACRO_BLACKOUT"?"MACRO BLACKOUT":(gs==="NEWS_SHOCK"?"NEWS SHOCK":"GUARD CLEAR");
  const okN=(F.feeds_ok||[]).length,totN=F.feeds_total||4;
  if(mt)setHTML(mt,'<span class="i46-fund-pill '+pillCls+'">'+inEsc(pillLbl)+'</span> <span style="margin-left:6px">'+okN+'/'+totN+' RSS feeds OK'+(F.updated_at_cst?(' · '+inEsc(F.updated_at_cst)):'')+'</span>');
  let h='';
  if(F.active_guard&&F.active_guard.reason){
    h+='<div style="margin-bottom:8px;padding:7px 10px;border-radius:6px;border:1px solid rgba(255,184,0,0.45);background:rgba(255,184,0,0.1);font:700 11px/1.3 var(--mono);color:#ffd166">▲ ENTRY PAUSE ACTIVE: '+inEsc(F.active_guard.reason)+'</div>';
  }
  const evs=Array.isArray(F.next_macro_events)?F.next_macro_events:[];
  const news=Array.isArray(F.headlines)?F.headlines:[];
  h+='<div class="i46-fund-grid">';
  h+='<div class="i46-fund-col"><div class="i46-fund-hd"><span>NEXT US MACRO EVENTS (FOMC · CPI · NFP)</span><span>±15m GUARD</span></div><div class="i46-macro-list">';
  if(evs.length){
    evs.forEach((ev,idx)=>{
      const hot=idx===0&&ev.minutes_until!=null&&Number(ev.minutes_until)<=60;
      const tp=String(ev.event_type||"MACRO").toUpperCase();
      h+='<div class="i46-macro-row'+(hot?" hot":"")+'"><span class="i46-mtype '+inEsc(tp)+'">'+inEsc(tp)+'</span><div class="i46-mtitle">'+inEsc(ev.title||"Macro Event")+'<small>'+inEsc(ev.cst||ev.utc||"")+'</small></div><span class="i46-mcd">'+inEsc(ev.countdown||"—")+'</span></div>';
    });
  }else{
    h+='<div class="dim mono" style="font-size:11px">No upcoming macro events loaded.</div>';
  }
  h+='</div></div>';
  h+='<div class="i46-fund-col"><div class="i46-fund-hd"><span>LIVE NEWS &amp; SHOCK FEED · CRYPTO · MACRO · WORLD</span><span>'+news.length+' HEADLINES'+(F.shock_count?(' · <b style="color:#ff5aa0">'+F.shock_count+' SHOCK</b>'):'')+'</span></div><div class="i46-news-list">';
  if(news.length){
    news.forEach(n=>{
      const age=n.age_min==null?"":(Number(n.age_min)<60?(Math.round(Number(n.age_min))+"m ago"):(Math.round(Number(n.age_min)/60)+"h ago"));
      const tagList=Array.isArray(n.tags)&&n.tags.length?n.tags:(Array.isArray(n.coins)?n.coins:[]);
      const tags=tagList.map(c=>'<span class="i46-ctag'+(c==="MACRO"?' macro':(c==="GEO"?' geo':''))+'">'+inEsc(c)+'</span>').join("");
      const cat=n.category?'<span class="i46-cat '+inEsc(String(n.category).toLowerCase())+'">'+inEsc(n.category)+'</span>':'';
      const shk=n.is_shock?'<span class="i46-shock-tag">SHOCK'+(n.shock_term?(' · '+inEsc(n.shock_term)):'')+'</span>':'';
      const titleHtml=n.link?('<a href="'+inEsc(n.link)+'" target="_blank" rel="noopener noreferrer">'+inEsc(n.title)+'</a>'):inEsc(n.title);
      h+='<div class="i46-news-row'+(n.is_shock?" shock":"")+'"><div>'+titleHtml+'</div><div class="i46-news-meta">'+shk+cat+tags+'<span>'+inEsc(n.source||"RSS")+'</span>'+(age?('<span>· '+inEsc(age)+'</span>'):'')+'</div></div>';
    });
  }else{
    h+='<div class="dim mono" style="font-size:11px">No headlines cached yet (fail-open).</div>';
  }
  h+='</div></div></div>';
  setHTML(host,h);
}
let INTEL46_SIG=null,INTEL_DEEP_SIG=null;
function intelDataSig(){const I=INTEL||{},P=I.polymarket||{},F=I.fundamentals||{};
 return [I.generated_at??I.generated_iso??null,P.ts??P.written_at??P.iso??null,F.updated_at??null,intelCoin,intelView,piSel,I.ok??null,P.ok??null,I.error??null];}
function intelHostsFilled(ids){return ids.every(id=>{const el=$(id);return !!(el&&el.innerHTML&&el.innerHTML.length);});}
function renderIntel46(){
 const sig=intelDataSig();
 if(INTEL46_SIG!==null&&panelSigEqual("i46",sig)&&intelHostsFilled(["i46Strip","i46Perps","i46Poly","i46Fund"]))return;
 let ok=true;
 const run=(n,fn)=>{try{fn();}catch(e){ok=false;if(window.console&&console.error)console.error("[dashboard] "+n+" error:",e);}};
 run("i46Strip",i46Strip);run("i46Perps",i46Perps);run("i46Poly",i46Poly);run("i46Fund",i46Fund);
 if(ok&&intelHostsFilled(["i46Strip","i46Perps","i46Poly","i46Fund"])){INTEL46_SIG=sig;panelSigStore("i46",sig);}
 else INTEL46_SIG=null;
}
document.addEventListener("click",ev=>{const t=ev.target;if(!t||!t.closest)return;const c=t.closest("#i46Perps .i46-card");if(!c)return;intelCoin=c.dataset.coin;renderIntel();renderIntel46();});
async function refreshIntel(){if(intelBusy)return;intelBusy=true;try{const r=await fetch("/api/intel",{cache:"no-store"});INTEL=await r.json();gb90IntelSync();renderIntel();renderIntel46();if(intelView==="poly")renderPolyIntel();if(LAST)gb90RenderTabs(LAST);}catch(e){if(window.console&&console.error)console.error("[dashboard] refreshIntel error:",e);}intelBusy=false;}
function intelLoop(){if(intelTimer){clearInterval(intelTimer);intelTimer=null;}if(ui.stage==="intel"){refreshIntel();intelTimer=setInterval(()=>{if(ui.stage==="intel"&&!document.hidden)refreshIntel();},4000);}}
document.addEventListener("click",ev=>{const b=ev.target.closest&&ev.target.closest("#intelPills .in-pill");if(!b)return;intelCoin=b.dataset.coin;renderIntel();renderIntel46();});

// GB-73: [5] REPORTS tab (loads /api/reports only while the tab is open)
let REPORTS=null,reportsBusy=false,reportsTimer=null,rpSelKey=null,rpSelId=null,rpFilterKey="ALL",rpSig="";
function rpPlain(t){return String(t||"").replace(/<br\s*\/?>/gi,"\n").replace(/<\/(p|div|li)>/gi,"\n").replace(/<[^>]+>/g,"").replace(/&lt;/g,"<").replace(/&gt;/g,">").replace(/&quot;/g,'"').replace(/&#39;/g,"'").replace(/&amp;/g,"&");}
function rpBadge(st){const s=String(st||"");const cls=/SCHED/i.test(s)?"sched":(/FAIL|ERR/i.test(s)?"bad":"");return '<span class="rp-badge '+cls+'">'+esc(s||"—")+'</span>';}
function gb90Current(){try{return gb90Filter;}catch(e){try{const v=localStorage.getItem("td-ledger-mode-filter");return ["ALL","LIVE","PAPER"].includes(v)?v:"ALL";}catch(_){return "ALL";}}}
function renderReports(){const base=REPORTS;if(!base)return;const mode=gb90Current();
 const R=(base.by_mode&&mode!=="ALL"&&base.by_mode[mode])?base.by_mode[mode]:base;
 const ros=R.roster||[],hist=(R.history||[]).filter(x=>mode==="ALL"||gb90Mode(x)===mode);
 const sig=JSON.stringify([mode,ros.map(r=>[r.key,r.last_run_at,r.last_status,r.runs]),hist.map(h=>[h.id,h.status,h.mode]),
   base.by_mode?Object.keys(base.by_mode).map(m=>(base.by_mode[m].roster||[]).map(r=>[r.runs,r.last_run_at,r.last_status])):null,rpSelKey,rpSelId,rpFilterKey]);if(sig===rpSig)return;rpSig=sig;
 const meta=$("rpMeta");if(meta)meta.textContent=(R.ok?"UPDATED":"OFFLINE")+" · "+gb90Label(mode)+" · "+ros.length+" scheduled · "+(R.total_runs!=null?R.total_runs:hist.length)+" logged runs · updated "+new Date().toLocaleTimeString("en-US",{hour12:false,timeZone:"America/Mexico_City"})+" CST";
 const rm=$("rpRosterMeta");if(rm)rm.textContent="click a report to open its latest run";
 let h="";ros.forEach(r=>{h+='<div class="rp-card'+(rpSelKey===r.key&&rpSelId==null?" on":"")+'" data-rk="'+esc(r.key)+'"><div style="display:flex;justify-content:space-between;gap:6px;align-items:flex-start"><span class="rp-name">'+esc(r.name)+'</span>'+rpBadge(r.status)+'</div><div class="rp-kv">Schedule: <b>'+esc(r.schedule)+'</b></div><div class="rp-kv">Destination: <b>'+esc(r.destination)+'</b></div>'+(mode==="ALL"&&base.by_mode?["LIVE","PAPER"]: [mode==="ALL"?"PAPER":mode]).map(m=>{const src=base.by_mode&&base.by_mode[m]?((base.by_mode[m].roster||[]).find(z=>z.key===r.key)||{}):r;return '<div class="rp-kv" data-mode="'+m+'">'+gb90Badge({mode:m})+' Last run: <b>'+esc(src.last_run_at||"no run logged yet")+'</b>'+(src.last_status?' · '+esc(src.last_status):'')+' · Logged runs: <b>'+(src.runs||0)+'</b></div>';}).join("")+'<div class="rp-kv"><span style="opacity:.7">'+esc(r.key)+'</span></div></div>';});
 const rh=$("rpRoster");if(rh)setElHTML(rh,h||'<div class="dim mono" style="font-size:11px;padding:8px">No scheduled reports.</div>');
 let f='<button data-rf="ALL" class="'+(rpFilterKey==="ALL"?"on":"")+'">ALL</button>';ros.forEach(r=>{f+='<button data-rf="'+esc(r.key)+'" class="'+(rpFilterKey===r.key?"on":"")+'">'+esc(r.short||r.name)+'</button>';});
 const fh=$("rpFilter");if(fh)setElHTML(fh,f);
 const list=hist.filter(x=>rpFilterKey==="ALL"||x.report_key===rpFilterKey);
 const hm=$("rpHistMeta");if(hm)hm.textContent=list.length+" shown · newest first";
 let hh="";const ordered=mode==="ALL"?list.filter(x=>gb90Mode(x)==="LIVE").concat(list.filter(x=>gb90Mode(x)==="PAPER")):list;
 let lastGroup=null;
 ordered.forEach(x=>{const xm=gb90Mode(x);if(mode==="ALL"&&xm!==lastGroup){hh+='<div class="gb90-sub">'+esc(gb90Label(xm))+'</div>';lastGroup=xm;}
 hh+='<div class="rp-run'+(rpSelId===x.id?" on":"")+'" data-mode="'+xm+'" data-rid="'+x.id+'"><b>'+(x.shared_ledgers?'<span class="gb90-badge">LIVE + PAPER</span>':gb90Badge(x))+' '+esc(x.report_name)+'</b><small>'+esc(x.generated_at)+' · '+esc(x.status||"OK")+(x.window_label?' · '+esc(x.window_label):'')+'</small></div>';});
 const hx=$("rpHistory");if(hx)setElHTML(hx,hh||'<div class="dim mono" style="font-size:11px">No '+(mode==="ALL"?"":mode+" ")+'logged runs yet for this report.</div>');
 let sel=null;if(rpSelId!=null)sel=hist.find(x=>x.id===rpSelId)||null;
 if(!sel&&rpSelKey){sel=hist.find(x=>x.report_key===rpSelKey)||null;}
 if(!sel)sel=list[0]||hist[0]||null;
 const vw=$("rpViewer");if(vw){if(!sel){let msg='<div class="dim mono" style="font-size:11px">No report runs logged yet.</div>';if(rpSelKey){const rr=ros.find(r=>r.key===rpSelKey);if(rr)msg='<h3>'+esc(rr.name)+'</h3><div class="rp-sub">'+esc(rr.schedule)+' · '+esc(rr.destination)+'</div><div class="dim mono" style="font-size:11px">No run logged yet. It will appear here after its next scheduled run.</div>';}setElHTML(vw,msg);}
 else{setElHTML(vw,'<h3>'+(sel.shared_ledgers?'<span class="gb90-badge">LIVE + PAPER</span>':gb90Badge(sel))+' '+esc(sel.report_name)+'</h3><div class="gb90-sub">'+(sel.shared_ledgers?'LIVE and PAPER shown separately':esc(gb90Label(gb90Mode(sel))))+'</div><div class="rp-sub">'+esc(sel.generated_at)+' · '+rpBadge(sel.status)+(sel.window_label?' · window: '+esc(sel.window_label):'')+(sel.delivery_channels?' · delivered to: '+esc(sel.delivery_channels):'')+'</div><pre>'+esc(rpPlain(sel.summary_text))+'</pre>');}}
 const vm=$("rpViewMeta");if(vm)vm.textContent=sel?(gb90Mode(sel)+" · #"+sel.id+" · "+sel.report_key):"";}
let reportsAgain=false;
async function refreshReports(){if(reportsBusy){reportsAgain=true;return;}reportsBusy=true;const mode=gb90Current();try{
 const r=await fetch("/api/reports?mode="+encodeURIComponent(mode),{cache:"no-store"});if(!r.ok)throw 0;const data=await r.json();
 if(mode===gb90Current()){REPORTS=data;renderReports();}else reportsAgain=true;
}catch(e){const m=$("rpMeta");if(m)m.textContent="Reports unavailable — retrying…";}
reportsBusy=false;if(reportsAgain){reportsAgain=false;if(ui.stage==="reports")refreshReports();}}
function reportsLoop(){if(reportsTimer){clearInterval(reportsTimer);reportsTimer=null;}if(ui.stage==="reports"){refreshReports();reportsTimer=setInterval(()=>{if(ui.stage==="reports"&&!document.hidden)refreshReports();},10000);}}
document.addEventListener("click",ev=>{const c=ev.target.closest&&ev.target.closest("#rpRoster .rp-card");if(c){rpSelKey=c.dataset.rk;rpSelId=null;rpFilterKey=c.dataset.rk;renderReports();return;}const f=ev.target.closest&&ev.target.closest("#rpFilter button");if(f){rpFilterKey=f.dataset.rf;rpSelKey=(rpFilterKey==="ALL"?null:rpFilterKey);rpSelId=null;renderReports();return;}const x=ev.target.closest&&ev.target.closest("#rpHistory .rp-run");if(x){rpSelId=Number(x.dataset.rid);renderReports();}});

// GB-83: [6] QUANT tab (loads /api/quant only while the tab is open; static 2D SVG, no animation loops)
let QUANT=null,quantBusy=false,quantTimer=null;
function qNum(v,d,suf){if(v===null||v===undefined||v===""||isNaN(Number(v)))return "—";return Number(v).toFixed(d===undefined?2:d)+(suf||"");}
function qUsd(v,d){if(v===null||v===undefined||isNaN(Number(v)))return "—";const x=Number(v);return (x<0?"-$":"$")+Math.abs(x).toFixed(d===undefined?2:d);}
function qSigned(v,d,suf){if(v===null||v===undefined||isNaN(Number(v)))return "—";const x=Number(v);return (x>0?"+":"")+x.toFixed(d===undefined?2:d)+(suf||"");}
function qCls(v){if(v===null||v===undefined||isNaN(Number(v)))return "q-neu";return Number(v)>0?"q-pos":(Number(v)<0?"q-neg":"q-neu");}
function qCents(v){return (v===null||v===undefined||isNaN(Number(v)))?"—":Math.round(Number(v)*100)+"¢";}
function qBand(b){return (Array.isArray(b)&&b.length===2)?(Math.round(b[0]*100)+"¢–"+Math.round(b[1]*100)+"¢"):"—";}
function qRiskBadge(r){const s=String(r||"UNKNOWN").toUpperCase();const c=s==="NO_BUYS"?" nobuy":((s==="ELEVATED")?" elev":"");return '<span class="q-badge'+c+'">'+esc(s)+"</span>";}
function qSafe(name,fn){try{fn();}catch(e){if(window.console&&console.error)console.error("[dashboard] quant "+name+" error:",e);}}
function renderQKpis(q){const k=q.kpis||{};const ab=(k.alpha_pnl_usd===null||k.alpha_pnl_usd===undefined)?"—":(Number(k.alpha_pnl_usd)>=Number(k.beta_pnl_usd||0)?"ALPHA ≥ BETA":"BETA-LED");
 const qm=q.mode==="LIVE"?"LIVE":"PAPER";
 const cells=[[qm==="LIVE"?"LIVE pUSD Wallet":"Clean PAPER Equity",qUsd(k.equity_usd),gb90Label(qm)],
  [qm==="LIVE"?"LIVE Realized PnL":"Clean PAPER PnL",'<span class="'+qCls(qm==="LIVE"?k.live_pnl_usd:k.paper_pnl_usd)+'">'+qUsd(qm==="LIVE"?k.live_pnl_usd:k.paper_pnl_usd)+"</span>",qm==="LIVE"?"real money · closed LIVE trades":"vs $1,000 start, faucet excluded"],
  ["Sharpe / Win Rate",qNum(k.sharpe_per_trade,3)+" / "+(k.win_rate===null||k.win_rate===undefined?"—":(Number(k.win_rate)*100).toFixed(1)+"%"),(k.closed_n||0)+" clean closed trades"],
  ["Active Regime",esc(k.regime||"—")+" "+qRiskBadge(k.risk),"market mode"],
  ["Open Exposure",qUsd(k.open_exposure_usd),"Perps "+qUsd(k.perps_exposure_usd)+" · Poly "+qUsd(k.poly_exposure_usd)],
  ["Fill Markouts",(k.fill_markouts_rows?String(k.fill_markouts_rows)+" rows":"0 rows yet"),"maker fills tracked"],
  ["Alpha vs Beta",'<span class="'+qCls(k.alpha_pnl_usd)+'">'+qUsd(k.alpha_pnl_usd)+'</span>','beta '+qUsd(k.beta_pnl_usd)+" · "+ab]];
 setElHTML("qKpis",cells.map(c=>'<div class="q-kpi"><div class="k">'+c[0]+'</div><div class="v">'+c[1]+'</div><div class="s">'+c[2]+"</div></div>").join(""));}
function qLine(vals,X,Y,color,w,dash){if(!vals||!vals.length)return "";let d="";for(let i=0;i<vals.length;i++){d+=(i?"L":"M")+X(i).toFixed(1)+" "+Y(vals[i]).toFixed(1);}return '<path d="'+d+'" fill="none" stroke="'+color+'" stroke-width="'+w+'"'+(dash?' stroke-dasharray="'+dash+'"':"")+' vector-effect="non-scaling-stroke"/>';}
function qBandPath(a,b,X,off,color,op){if(!a||!b||!a.length)return "";let d="";for(let i=0;i<a.length;i++){d+=(i?"L":"M")+X(i+off).toFixed(1)+" "+Y_(a[i]).toFixed(1);}for(let i=b.length-1;i>=0;i--){d+="L"+X(i+off).toFixed(1)+" "+Y_(b[i]).toFixed(1);}return '<path d="'+d+'Z" fill="'+color+'" fill-opacity="'+op+'" stroke="none"/>';}
let Y_=null;
function qTickUsd(v){const x=Number(v)||0,a=Math.abs(x);const d=a>=100?0:(a>=10?1:2);let t=a.toFixed(d);if(Number(t)===0)return "$0";return (x<0?"-$":"$")+t;}
function qNiceTicks(lo,hi,n){const span=hi-lo;if(!(span>0))return [lo];const raw=span/Math.max(1,n);const mag=Math.pow(10,Math.floor(Math.log10(raw)));const nm=raw/mag;const step=(nm<=1?1:(nm<=2?2:(nm<=2.5?2.5:(nm<=5?5:10))))*mag;const out=[];for(let v=Math.ceil(lo/step-1e-9)*step;v<=hi+step*1e-9;v+=step){out.push(Math.abs(v)<step*1e-6?0:v);}return out;}
function qSpreadLabels(items,gap,top,bot){items.sort((a,b)=>a.y-b.y);items.forEach(o=>{o.ly=o.y;});for(let i=1;i<items.length;i++){if(items[i].y<items[i-1].ly+gap)items[i].ly=items[i-1].ly+gap;else items[i].ly=items[i].y;}
 if(items.length){items[0].ly=Math.max(items[0].ly!==undefined?items[0].ly:items[0].y,top);for(let i=1;i<items.length;i++){if(items[i].ly<items[i-1].ly+gap)items[i].ly=items[i-1].ly+gap;}
  const over=items[items.length-1].ly-bot;if(over>0){for(let i=0;i<items.length;i++)items[i].ly-=over;}for(let i=items.length-2;i>=0;i--){if(items[i].ly>items[i+1].ly-gap)items[i].ly=items[i+1].ly-gap;}}
 return items;}
function qFanHTML(q,big){const mc=q.monte_carlo||{};
 const cum=Array.isArray(mc.cum_pnl)?mc.cum_pnl:[];let fan=(mc.fan&&Array.isArray(mc.fan.p05)&&Array.isArray(mc.fan.p25)&&Array.isArray(mc.fan.p50)&&Array.isArray(mc.fan.p75)&&Array.isArray(mc.fan.p95))?mc.fan:null;const H=fan?fan.p50.length-1:0,nH=cum.length,total=nH+H;
 if(!mc.sample_n||!cum.length){return '<div class="q-empty">0 rows yet — no clean closed trades to bootstrap.</div>';}
 let lo=Infinity,hi=-Infinity;const see=v=>{if(v<lo)lo=v;if(v>hi)hi=v;};cum.forEach(see);if(fan){fan.p05.forEach(see);fan.p95.forEach(see);}see(0);
 if(!isFinite(lo)){lo=-1;hi=1;}if(hi-lo<1e-9){hi=lo+1;}const pad=(hi-lo)*(big?0.10:0.08);lo-=pad;hi+=pad;
 const FS=big?16:13.5,W=big?1180:560,Hh=big?640:372,L=big?96:66,R=(fan?(big?128:92):(big?30:16)),T=big?34:26,B=big?58:44;
 const FW=(fan&&nH>1)?(W-L-R)*(big?0.34:0.32):0;const off=Math.max(0,nH-1);
 const X=i=>{if(total<=1)return L;if(!FW)return L+(W-L-R)*i/(total-1);const hw=W-L-R-FW;return i<=off?L+hw*i/Math.max(1,off):L+hw+FW*(i-off)/Math.max(1,H);};
 const Y=v=>T+(Hh-T-B)*(1-(v-lo)/(hi-lo));Y_=Y;
 const FF=' font-family="ui-monospace,Consolas,monospace"';
 let s='<svg class="q-svg'+(big?' q-svg-big':'')+'" viewBox="0 0 '+W+" "+Hh+'" role="img" aria-label="Monte Carlo fan">';
 s+='<text x="'+L+'" y="'+(big?20:16)+'" fill="#9fc4b6" font-size="'+(FS-1)+'"'+FF+' font-weight="700">$ cumulative PnL</text>';
 s+='<text x="'+((L+W-R)/2).toFixed(1)+'" y="'+(Hh-(big?10:7))+'" text-anchor="middle" fill="#9fc4b6" font-size="'+(FS-1)+'"'+FF+' font-weight="700">closed-trade sequence →</text>';
 const vg=[];vg.push(0);if(nH>2)vg.push(Math.round(off/2));vg.push(off);if(fan&&H>0){if(big&&H>2)vg.push(off+Math.round(H/2));vg.push(off+H);}
 vg.forEach(i=>{const x=X(i).toFixed(1);s+='<line x1="'+x+'" x2="'+x+'" y1="'+T+'" y2="'+(Hh-B)+'" stroke="rgba(255,255,255,0.06)"/>';});
 qNiceTicks(lo,hi,big?9:6).forEach(v=>{const y=Y(v);s+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y.toFixed(1)+'" y2="'+y.toFixed(1)+'" stroke="rgba(255,255,255,0.09)"/><text x="'+(L-8)+'" y="'+(y+FS*0.35).toFixed(1)+'" text-anchor="end" fill="#d8f5ea" font-size="'+FS+'"'+FF+' font-weight="600">'+qTickUsd(v)+"</text>";});
 if(fan){s+=qBandPath(fan.p95,fan.p05,X,off,"#00f0ff",0.13);s+=qBandPath(fan.p75,fan.p25,X,off,"#00ff88",0.20);
  s+=qLine(fan.p50,i=>X(i+off),Y,"#00ff88",big?2.6:2,"6 4");s+=qLine(fan.p05,i=>X(i+off),Y,"#ff3b8d",big?2:1.5,"3 3");s+=qLine(fan.p95,i=>X(i+off),Y,"#00f0ff",big?2:1.5,"3 3");
  s+='<line x1="'+X(off).toFixed(1)+'" x2="'+X(off).toFixed(1)+'" y1="'+T+'" y2="'+(Hh-B)+'" stroke="rgba(255,255,255,0.45)" stroke-dasharray="4 4"/>';
  s+='<text x="'+(X(off)+6).toFixed(1)+'" y="'+(T+FS)+'" fill="#cfeee4" font-size="'+(FS-1)+'"'+FF+' font-weight="700">forecast →</text>';
  s+='<text x="'+X(off).toFixed(1)+'" y="'+(T-(big?8:6))+'" text-anchor="middle" fill="#ffffff" font-size="'+FS+'"'+FF+' font-weight="800">now (#'+esc(mc.last_closed_id)+')</text>';}
 s+=qLine(cum,X,Y,"#ffffff",big?3:2.2);
 if(nH){const lx=X(nH-1).toFixed(1),ly=Y(cum[nH-1]).toFixed(1);s+='<circle cx="'+lx+'" cy="'+ly+'" r="'+(big?5:3.5)+'" fill="#ffffff" stroke="#050d0b" stroke-width="1.5"/>';}
 if(fan){const e=fan.p50.length-1,xe=X(off+e);
  const labs=qSpreadLabels([{k:"P95",v:fan.p95[e],c:"#5fe3ff",y:Y(fan.p95[e])},{k:"P50",v:fan.p50[e],c:"#3dff9f",y:Y(fan.p50[e])},{k:"P05",v:fan.p05[e],c:"#ff7ab5",y:Y(fan.p05[e])}],FS+5,T+FS*0.5,Hh-B-2);
  labs.forEach(o=>{const tx=xe+10;s+='<circle cx="'+xe.toFixed(1)+'" cy="'+o.y.toFixed(1)+'" r="'+(big?4.5:3.5)+'" fill="'+o.c+'"/>';
   if(Math.abs(o.ly-o.y)>1.5)s+='<line x1="'+(xe+4).toFixed(1)+'" y1="'+o.y.toFixed(1)+'" x2="'+(tx-3).toFixed(1)+'" y2="'+o.ly.toFixed(1)+'" stroke="'+o.c+'" stroke-opacity="0.6"/>';
   s+='<text x="'+tx.toFixed(1)+'" y="'+(o.ly+FS*0.35).toFixed(1)+'" fill="'+o.c+'" font-size="'+FS+'"'+FF+' font-weight="800">'+o.k+" "+qTickUsd(o.v)+"</text>";});}
 if(lo<0&&hi>0){const y0=Y(0);s+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y0.toFixed(1)+'" y2="'+y0.toFixed(1)+'" stroke="#ffe08a" stroke-opacity="0.85" stroke-width="'+(big?2:1.5)+'" stroke-dasharray="6 4"/>';}
 const yb=Hh-B+(big?24:18);
 s+='<text x="'+L+'" y="'+yb+'" fill="#d8f5ea" font-size="'+FS+'"'+FF+' font-weight="600">trade #1</text><text x="'+(W-R)+'" y="'+yb+'" text-anchor="end" fill="#d8f5ea" font-size="'+FS+'"'+FF+' font-weight="600">+'+(mc.horizon||0)+" trades</text>";
 if(!fan)s+='<text x="'+X(off).toFixed(1)+'" y="'+yb+'" text-anchor="middle" fill="#ffffff" font-size="'+FS+'"'+FF+' font-weight="800">now (#'+esc(mc.last_closed_id)+')</text>';
 s+="</svg>";
 const t=mc.terminal||{};
 const stats='<div class="q-stats"><div class="q-stat"><div class="k">REALIZED CUM PnL</div><div class="v '+qCls(mc.total_pnl_usd)+'">'+qUsd(mc.total_pnl_usd)+'</div></div>'+
  '<div class="q-stat"><div class="k">NEXT '+mc.horizon+' P05 / P50 / P95</div><div class="v">'+qSigned(t.p05,1)+" / "+qSigned(t.p50,1)+" / "+qSigned(t.p95,1)+'</div></div>'+
  '<div class="q-stat"><div class="k">PROB. LOSS NEXT '+mc.horizon+'</div><div class="v">'+(t.prob_loss===null||t.prob_loss===undefined?"—":(t.prob_loss*100).toFixed(1)+"%")+'</div></div>'+
  '<div class="q-stat"><div class="k">VAR 95% (1 TRADE)</div><div class="v">'+qUsd(mc.var95_trade_usd)+'</div></div>'+
  '<div class="q-stat"><div class="k">VAR 95% ('+mc.horizon+' TRADES)</div><div class="v">'+qUsd(t.var95_horizon_usd)+'</div></div>'+
  '<div class="q-stat"><div class="k">MAX HIST DD · P95 PATH DD</div><div class="v">'+qUsd(mc.max_hist_dd_usd)+" · "+qUsd(t.dd95_usd)+"</div></div></div>";
 const legend='<div class="q-legend"><span style="--c:#ffffff">real cumulative PnL</span><span style="--c:#00ff88">median P50 · 25–75% band</span><span style="--c:#00f0ff">5–95% fan</span><span style="--c:#ff3b8d">5th pct (P05)</span><span style="--c:#ffe08a">$0 break-even</span></div>';
 s=(big?stats:"")+s+legend+(big?"":stats);
 return s;}
function renderQFan(q){const mc=q.monte_carlo||{};setText("qFanMeta",mc.sample_n?("n="+mc.sample_n+" clean closed · "+mc.paths+" paths × next "+mc.horizon+" trades"):"0 rows yet");
 setElHTML("qFan",qFanHTML(q,false));}
function renderQTele(q){const qt=q.quant_telemetry||{};let s="";
 const fm=qt.fill_markouts||{};const bs=fm.by_sleeve||{};
 s+='<div class="q-sub">ADVERSE SELECTION · POST-FILL MARKOUTS</div>';
 if(!fm.total){s+='<div class="q-empty">0 rows yet — markouts are recorded after the next maker fill.</div>';}
 else{s+='<table class="q-tbl"><tr><th>SLEEVE</th><th>ROWS</th><th>+10s</th><th>+60s</th><th>+5m</th></tr>';
  [["PERPS","bps"],["PREDICTION","cents"]].forEach(p=>{const d=bs[p[0]]||{};const unit=p[0]==="PREDICTION"?"¢":" bps";
   const cell=k=>{const v=(p[0]==="PREDICTION"&&d["avg_"+k+"_cents"]!==undefined)?d["avg_"+k+"_cents"]:d["avg_"+k+"_bps"];const u=(p[0]==="PREDICTION"&&d["avg_"+k+"_cents"]!==undefined)?"¢":" bps";return '<td class="'+qCls(v)+'">'+(v===null||v===undefined?"—":qSigned(v,2,u))+' <span class="q-meta">n='+(d["n_"+k]||0)+"</span></td>";};
   s+="<tr><td>"+(p[0]==="PERPS"?"PERPS":"POLY")+"</td><td>"+(d.rows||0)+"</td>"+cell("10s")+cell("60s")+cell("5m")+"</tr>";});
  s+="</table><div class=\"q-meta\" style=\"margin-top:3px\">"+esc(fm.total)+" rows · "+esc(fm.pending||0)+" pending · negative = picked off</div>";}
 const ic=qt.information_coefficient||{};
 s+='<div class="q-sub">INFORMATION COEFFICIENT · SPEARMAN</div><table class="q-tbl"><tr><th>SIGNAL</th><th>IC</th><th>N</th></tr>';
 [["poly_edge","Poly fair-value edge"],["poly_stressed_edge","Poly stressed edge"],["poly_clob_pressure_aligned","Poly CLOB pressure (aligned)"],["perps_vote_confidence_p","Perps vote confidence p"],["perps_vote_majority_share","Perps vote majority share"]].forEach(p=>{const d=ic[p[0]]||{};const v=(d.ic!==undefined?d.ic:(d.rho!==undefined?d.rho:d.spearman));
  s+="<tr><td>"+p[1]+'</td><td class="'+qCls(v)+'">'+(v===null||v===undefined?"n/a":qSigned(v,3))+"</td><td>"+(d.n===undefined?"—":esc(d.n))+"</td></tr>";});
 s+="</table>";
 const ab=qt.perps_alpha_beta||{};
 s+='<div class="q-sub">PERPS ALPHA VS BTC BETA</div>';
 if(!ab.n){s+='<div class="q-empty">'+esc(ab.note||"0 rows yet")+"</div>";}
 else{s+='<div class="q-stats"><div class="q-stat"><div class="k">TOTAL PERPS PnL</div><div class="v '+qCls(ab.total_perps_pnl_usd)+'">'+qUsd(ab.total_perps_pnl_usd)+'</div></div><div class="q-stat"><div class="k">ALPHA PnL</div><div class="v '+qCls(ab.alpha_pnl_usd)+'">'+qUsd(ab.alpha_pnl_usd)+'</div></div><div class="q-stat"><div class="k">BTC BETA PnL</div><div class="v '+qCls(ab.btc_beta_pnl_usd)+'">'+qUsd(ab.btc_beta_pnl_usd)+'</div></div><div class="q-stat"><div class="k">BETA TO BTC</div><div class="v">'+qNum(ab.beta_to_btc,3)+'</div></div><div class="q-stat"><div class="k">ALPHA / TRADE</div><div class="v">'+qSigned(ab.alpha_per_trade_pct,3,"%")+'</div></div><div class="q-stat"><div class="k">R² · N</div><div class="v">'+qNum(ab.r_squared,3)+" · "+esc(ab.n)+"</div></div></div>";}
 const pf=qt.poly_clob_fill_telemetry||{},af=qt.alo_fill_telemetry||{},tmq=q.mode==="LIVE"?"LIVE":"PAPER";
 s+='<div class="q-sub">FILL SUMMARY · '+esc(gb90Label(tmq))+'</div><table class="q-tbl"><tr><th>MODE</th><th>SLEEVE</th><th>ORDERS</th><th>FILLED</th><th>FILL RATE</th></tr>'
 +'<tr data-mode="'+tmq+'"><td>'+gb90Badge({mode:tmq})+'</td><td>POLY</td><td>'+esc(pf.total_orders||0)+'</td><td>'+esc(pf.filled||0)+'</td><td>'+gb90Rate(pf.fill_rate_pct)+'</td></tr>'
 +'<tr data-mode="'+tmq+'"><td>'+gb90Badge({mode:tmq})+'</td><td>PERPS</td><td>'+esc(af.attempts||0)+'</td><td>'+esc(af.filled||0)+'</td><td>'+gb90Rate(af.fill_rate_pct)+'</td></tr></table>';
 setElHTML("qTele",s);}
function qLadderHTML(q,big){const L=q.score_ladder||{},cs=L.coins||[];
 if(!cs.length){return '<div class="q-empty">0 rows yet — Intel snapshot has no coins.</div>';}
 let s=big?'<div class="q-stats"><div class="q-stat"><div class="k">COINS RANKED</div><div class="v">'+cs.length+'</div></div><div class="q-stat"><div class="k">TOP COIN</div><div class="v">'+esc(cs[0].coin)+" · "+qNum(cs[0].score,1)+'</div></div><div class="q-stat"><div class="k">INTEL SNAPSHOT AGE</div><div class="v">'+(L.snapshot_age_s===null||L.snapshot_age_s===undefined?"—":Math.round(L.snapshot_age_s)+"s")+"</div></div></div>":"";
 s+='<div class="q-lad">';cs.forEach(c=>{const sc=c.score;const col=c.direction==="LONG"?"#00ff88":(c.direction==="SHORT"?"#ff3b8d":"#00f0ff");
  const v=c.votes?("votes L"+c.votes.long+"/S"+c.votes.short+"/A"+c.votes.abstain):"votes —";const h=c.hound?("HOUND "+esc(c.hound.direction||"—")):"HOUND —";
  s+='<div class="q-lrow" title="'+esc(L.score_formula||"")+'"><span class="rk">'+c.rank+'</span><span class="cn">'+esc(c.coin)+'</span><span class="q-bar"><i style="width:'+(sc===null||sc===undefined?0:Math.max(0,Math.min(100,sc)))+'%;background:'+col+'"></i><b></b></span><span class="sc">'+qNum(sc,1)+'</span>'+qRiskBadge(c.risk)+
   '<span class="q-lsub">'+esc(c.direction)+' · pressure '+qSigned(c.pressure,2)+' · '+v+' · '+h+' · funding '+qSigned(c.funding_annual_pct,1,"%")+' · OI Δ '+qSigned(c.oi_change_pct,2,"%")+"</span></div>";});
 s+='</div><div class="q-meta" style="margin-top:'+(big?10:5)+'px">'+esc(L.score_formula||"")+"</div>";
 s+='<div class="q-legend"><span style="--c:#00ff88">LONG lean</span><span style="--c:#ff3b8d">SHORT lean</span><span style="--c:#00f0ff">neutral</span><span class="q-lg-plain">│ bar midline = 50</span></div>';
 return s;}
function renderQLadder(q){const L=q.score_ladder||{},cs=L.coins||[];setText("qLadMeta",cs.length?(cs.length+" coins · Intel "+(L.snapshot_age_s===null||L.snapshot_age_s===undefined?"—":Math.round(L.snapshot_age_s)+"s old")):"0 rows yet");
 setElHTML("qLadder",qLadderHTML(q,false));}
function qTapeHTML(q,big){const T=q.trade_tape||{},fs=(T.fills||[]).filter(f=>f.t_epoch&&f.pnl_usd!==null&&f.pnl_usd!==undefined);
 if(!fs.length){return '<div class="q-empty">0 rows yet — no positions recorded.</div>';}
 const FS=big?16:13.5,W=big?1180:560,Hh=big?620:360,L=big?96:68,R=big?30:16,Tp=big?36:28,B=big?62:46;let t0=Infinity,t1=-Infinity,lo=Infinity,hi=-Infinity;fs.forEach(f=>{t0=Math.min(t0,f.t_epoch);t1=Math.max(t1,f.t_epoch);lo=Math.min(lo,f.pnl_usd);hi=Math.max(hi,f.pnl_usd);});lo=Math.min(lo,0);hi=Math.max(hi,0);
 if(t1-t0<1)t1=t0+1;if(hi-lo<1e-9)hi=lo+1;const pad=(hi-lo)*0.1;lo-=pad;hi+=pad;
 const X=t=>L+(W-L-R)*(t-t0)/(t1-t0),Y=v=>Tp+(Hh-Tp-B)*(1-(v-lo)/(hi-lo));
 const FF=' font-family="ui-monospace,Consolas,monospace"';
 let s='<svg class="q-svg'+(big?' q-svg-big':'')+'" viewBox="0 0 '+W+" "+Hh+'" role="img" aria-label="Trade tape scatter">';
 s+='<text x="'+L+'" y="'+(big?22:17)+'" fill="#9fc4b6" font-size="'+(FS-1)+'"'+FF+' font-weight="700">$ trade PnL</text>';
 s+='<text x="'+((L+W-R)/2).toFixed(1)+'" y="'+(Hh-(big?10:7))+'" text-anchor="middle" fill="#9fc4b6" font-size="'+(FS-1)+'"'+FF+' font-weight="700">time (CST) →</text>';
 const fmt=e=>{try{return new Date(e*1000).toLocaleTimeString("en-GB",{timeZone:"America/Mexico_City",hour:"2-digit",minute:"2-digit"});}catch(x){return "";}};
 const fmtD=e=>{try{return new Date(e*1000).toLocaleString("en-GB",{timeZone:"America/Mexico_City",day:"2-digit",month:"short"});}catch(x){return "";}};
 const nx=big?7:4;
 for(let k=0;k<=nx;k++){const tt=t0+(t1-t0)*k/nx,x=X(tt);s+='<line x1="'+x.toFixed(1)+'" x2="'+x.toFixed(1)+'" y1="'+Tp+'" y2="'+(Hh-B)+'" stroke="rgba(255,255,255,0.06)"/>';
  if(k===0||k===nx||big||k===Math.round(nx/2)){const anc=k===0?"start":(k===nx?"end":"middle");const yb=Hh-B+(big?24:18);
   s+='<text x="'+x.toFixed(1)+'" y="'+yb+'" text-anchor="'+anc+'" fill="#d8f5ea" font-size="'+FS+'"'+FF+' font-weight="600">'+fmt(tt)+"</text>";
   if(big)s+='<text x="'+x.toFixed(1)+'" y="'+(yb+18)+'" text-anchor="'+anc+'" fill="#9fc4b6" font-size="'+(FS-3)+'"'+FF+'>'+fmtD(tt)+"</text>";}}
 qNiceTicks(lo,hi,big?9:6).forEach(v=>{const y=Y(v);s+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y.toFixed(1)+'" y2="'+y.toFixed(1)+'" stroke="rgba(255,255,255,0.09)"/><text x="'+(L-8)+'" y="'+(y+FS*0.35).toFixed(1)+'" text-anchor="end" fill="#d8f5ea" font-size="'+FS+'"'+FF+' font-weight="600">'+qTickUsd(v)+"</text>";});
 {const y0=Y(0);s+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y0.toFixed(1)+'" y2="'+y0.toFixed(1)+'" stroke="#ffe08a" stroke-opacity="0.85" stroke-width="'+(big?2:1.5)+'" stroke-dasharray="6 4"/>';}
 const rr=big?7:5.5;
 fs.forEach(f=>{const win=f.pnl_usd>0;const col=win?"#00ff88":"#ff3b8d";const poly=String(f.sleeve||"").indexOf("POLY")===0;const x=X(f.t_epoch).toFixed(1),y=Y(f.pnl_usd).toFixed(1);
  const tip=gb90Mode(f)+" · #"+f.id+" "+esc(f.symbol)+" "+esc(f.sleeve)+" "+esc(f.side)+" · "+qUsd(f.pnl_usd)+" ("+f.pnl_kind+") · hold "+qNum(f.hold_min,1)+"m · "+esc(f.t_cst||"")+" CST";
  if(poly)s+='<rect x="'+(x-rr)+'" y="'+(y-rr)+'" width="'+(2*rr)+'" height="'+(2*rr)+'" fill="'+(f.status==="OPEN"?"none":col)+'" fill-opacity="0.85" stroke="'+col+'" stroke-width="2" transform="rotate(45 '+x+" "+y+')"><title>'+tip+"</title></rect>";
  else s+='<circle cx="'+x+'" cy="'+y+'" r="'+rr+'" fill="'+(f.status==="OPEN"?"none":col)+'" fill-opacity="0.85" stroke="'+col+'" stroke-width="2"><title>'+tip+"</title></circle>";});
 s+="</svg>";
 const cl=fs.filter(f=>f.status==="CLOSED");const net=cl.reduce((a,f)=>a+Number(f.pnl_usd),0);
 const wins=cl.filter(f=>f.pnl_usd>0),losses=cl.filter(f=>f.pnl_usd<=0);
 let stats='<div class="q-stats"><div class="q-stat"><div class="k">CLOSED IN TAPE</div><div class="v">'+cl.length+'</div></div><div class="q-stat"><div class="k">NET REALIZED</div><div class="v '+qCls(net)+'">'+qUsd(net)+'</div></div><div class="q-stat"><div class="k">WINS / LOSSES</div><div class="v">'+wins.length+" / "+losses.length+"</div></div>";
 if(big){const best=fs.reduce((a,f)=>Number(f.pnl_usd)>Number(a.pnl_usd)?f:a,fs[0]),worst=fs.reduce((a,f)=>Number(f.pnl_usd)<Number(a.pnl_usd)?f:a,fs[0]);
  stats+='<div class="q-stat"><div class="k">OPEN (UNREALIZED)</div><div class="v">'+fs.filter(f=>f.status==="OPEN").length+'</div></div><div class="q-stat"><div class="k">BEST TRADE</div><div class="v q-pos">#'+esc(best.id)+" "+esc(best.symbol)+" "+qUsd(best.pnl_usd)+'</div></div><div class="q-stat"><div class="k">WORST TRADE</div><div class="v q-neg">#'+esc(worst.id)+" "+esc(worst.symbol)+" "+qUsd(worst.pnl_usd)+"</div></div>";}
 stats+="</div>";
 const legend='<div class="q-legend"><span style="--c:#00ff88">win</span><span style="--c:#ff3b8d">loss</span><span class="q-lg-plain">● Perps</span><span class="q-lg-plain">◆ Polymarket</span><span class="q-lg-plain">hollow = open (unrealized)</span><span style="--c:#ffe08a">$0 break-even</span></div>';
 const modeRows='<details class="gb90-details" data-qmode-details="'+esc(q.mode||"PAPER")+'"'+((typeof Q_TAPE_OPEN!=="undefined"&&Q_TAPE_OPEN[(big?"big:":"small:")+String(q.mode||"PAPER")])?" open":"")+' style="margin-top:6px"><summary>'+gb90Badge({mode:q.mode||"PAPER"})+' '+esc(q.mode||"PAPER")+' trade rows ('+fs.length+')</summary><div class="gb90-scroll"><table class="q-tbl"><tr><th>MODE</th><th>MARKET</th><th>STATUS</th><th>P&amp;L</th></tr>'
 +fs.map(f=>'<tr data-mode="'+gb90Mode(f)+'"><td>'+gb90Badge(f)+'</td><td>'+esc(f.symbol||"")+'</td><td>'+esc(f.status||"")+'</td><td>'+qUsd(f.pnl_usd)+'</td></tr>').join("")+'</table></div></details>';
 return (big?stats:"")+s+legend+(big?"":stats)+modeRows;}
const Q_TAPE_OPEN={};
document.addEventListener("toggle",ev=>{const d=ev.target;if(!d||!d.hasAttribute||!d.hasAttribute("data-qmode-details")||!d.isConnected)return;
 const big=!!(d.closest&&d.closest("#qLightbox"));Q_TAPE_OPEN[(big?"big:":"small:")+d.getAttribute("data-qmode-details")]=!!d.open;},true);
function renderQTape(q){const T=q.trade_tape||{};
 setText("qTapeMeta",(T.count||0)+" fills · "+(T.open_count||0)+" open · "+(T.closed_count||0)+" closed");
 setElHTML("qTape",qTapeHTML(q,false));}
function qDepthHTML(q,big){const D=q.poly_depth||{},ms=D.markets||[];
 if(!ms.length){return '<div class="q-empty">0 rows yet — no tracked Polymarket markets.</div>';}
 let s="";if(big){s+='<div class="q-stats"><div class="q-stat"><div class="k">TRACKED MARKETS</div><div class="v">'+ms.length+'</div></div><div class="q-stat"><div class="k">LIVE CLOB BOOKS</div><div class="v">'+(D.clob_live_count||0)+'</div></div><div class="q-stat"><div class="k">IN BAND</div><div class="v">'+ms.filter(m=>m.in_band).length+'</div></div><div class="q-stat"><div class="k">BAND 15M · 1H/4H</div><div class="v">'+qBand(D.band_15m)+" · "+qBand(D.band)+'</div></div></div><div class="q-depth-grid">';}
 ms.forEach(m=>{let side=String(m.best_side||"").toLowerCase();let book=m.clob&&side?m.clob[side]:null;let bookSide=side;if(!book&&m.clob){for(const s2 of ["up","down"]){if(m.clob[s2]){book=m.clob[s2];bookSide=s2;break;}}}const sd=m[side]||{};
  const band=String(m.tf)==="15m"?D.band_15m:D.band;
  s+='<div class="q-mk"><div class="q-mk-h"><span>'+esc(m.coin)+" "+esc(String(m.tf||"").toUpperCase())+' · best '+esc(m.best_side||"—")+'</span><span>'+(m.in_band?'<span class="q-badge band">IN BAND '+qBand(band)+"</span>":'<span class="q-badge elev">'+esc(m.oracle_status||"OFF BAND")+"</span>")+"</span></div>";
  s+='<div class="q-mk-kv"><span>bid <b>'+qCents(m.bid)+'</b></span><span>ask <b>'+qCents(m.ask)+'</b></span><span>mid <b>'+(m.mid===null||m.mid===undefined?"—":(m.mid*100).toFixed(1)+"¢")+'</b></span><span>spread <b>'+qNum(m.spread_cents,1,"¢")+" / "+qNum(m.spread_pct,2,"%")+'</b></span><span>fair <b>'+qCents(m.p_est)+'</b></span><span>edge <b class="'+qCls(m.edge_pct)+'">'+qSigned(m.edge_pct,2,"%")+'</b></span><span>liq <b>'+qUsd(m.liquidity_usd,0)+'</b></span><span>left <b>'+(m.t_left_sec===null||m.t_left_sec===undefined?"—":Math.round(m.t_left_sec/60)+"m")+"</b></span></div>";
  let lv=[];
  if(book){(book.bids||[]).forEach(x=>lv.push(["BID "+Math.round(x[0]*1000)/10+"¢",x[0]*x[1],"#00ff88"]));(book.asks||[]).forEach(x=>lv.push(["ASK "+Math.round(x[0]*1000)/10+"¢",x[0]*x[1],"#ff3b8d"]));}
  else{lv.push(["BID depth",Number(sd.bid_usd||0),"#00ff88"]);lv.push(["ASK depth",Number(sd.ask_usd||0),"#ff3b8d"]);}
  const mx=Math.max.apply(null,lv.map(x=>x[1]).concat([1]));
  lv.forEach(x=>{s+='<div class="q-dl"><span>'+x[0]+'</span><span class="b"><i style="width:'+(100*x[1]/mx).toFixed(1)+'%;background:'+x[2]+'"></i></span><span>'+qUsd(x[1],0)+"</span></div>";});
  s+='<div class="q-meta" style="margin-top:2px">'+(book?("live CLOB top levels ("+bookSide.toUpperCase()+" book) · "+Math.round(book.age_s||0)+"s old"):"desk scan depth (CLOB book not cached for this market)")+(m.gate?(" · gate: "+esc(m.gate)):"")+"</div></div>";});
 if(big)s+="</div>";
 s+='<div class="q-legend"><span style="--c:#00ff88">bid depth ($)</span><span style="--c:#ff3b8d">ask depth ($)</span></div>';
 return s;}
function renderQDepth(q){const D=q.poly_depth||{},ms=D.markets||[];setText("qDepthMeta",ms.length?(ms.length+" markets · CLOB live "+(D.clob_live_count||0)+" · band 15M "+qBand(D.band_15m)+" · 1H/4H "+qBand(D.band)):"0 rows yet");
 setElHTML("qDepth",qDepthHTML(q,false));}
function renderQTerm(q){const T=q.terminal||{},ls=T.lines||[];setText("qTermMeta",ls.length?(ls.length+" latest events"):"0 rows yet");
 if(!ls.length){setElHTML("qTerm",'<div class="q-empty">0 rows yet</div>');return;}
 setElHTML("qTerm",ls.map(e=>'<div class="q-tl" data-mode="'+esc(e.mode||"PAPER")+'">'+gb90RowBadge(e)+'<span class="t">'+esc(e.t_cst||"")+'</span><span class="a">'+esc(e.src||"")+'</span><span class="g">'+esc(e.tag||"")+'</span><span class="m">'+(e.symbol&&e.symbol!=="SCAN"?("<b>"+esc(e.symbol)+"</b> "):"")+esc(e.msg||"")+"</span></div>").join(""));}
// GB-87: Quant click-to-expand lightbox (read-only; dedicated larger render of the same chart; poll-safe via setElHTML)
let QLB_KEY=null,QLB_LASTFOCUS=null;
const QLB_TITLES={fan:"EMPIRICAL MONTE CARLO · TAIL-RISK FAN",ladder:"RANKED ASSET SCORE LADDER",tape:"LIVE TRADE-TAPE SCATTER",depth:"POLYMARKET LIVE ORDER-BOOK DEPTH"};
const QLB_META={fan:"qFanMeta",ladder:"qLadMeta",tape:"qTapeMeta",depth:"qDepthMeta"};
function qLbHTML(key){let q=QUANT;if(!q)return '<div class="q-empty">Loading quant data…</div>';
 if(q.mode==="ALL"){const m=QLB_MODE||"PAPER";q=(q.by_mode||{})[m]||{};}
 if(q.mode==="LIVE"&&q.empty)return '<div class="q-empty">No LIVE trades yet</div>';
 try{if(key==="fan")return qFanHTML(q,true);if(key==="ladder")return qLadderHTML(q,true);if(key==="tape")return qTapeHTML(q,true);if(key==="depth")return qDepthHTML(q,true);}catch(e){if(window.console&&console.error)console.error("[dashboard] quant lightbox "+key+" error:",e);return '<div class="q-empty">Chart unavailable.</div>';}
 return "";}
function gb87SyncLightbox(){if(!QLB_KEY)return;const body=$("qLbBody");if(!body)return;setElHTML(body,qLbHTML(QLB_KEY));
 const current=gb90Current(),mode=current==="ALL"?(QLB_MODE||"PAPER"):current;
 setText("qLbTitle",QLB_TITLES[QLB_KEY]+" · "+gb90Label(mode));
 const m=$(QLB_META[QLB_KEY]);setText("qLbSub",gb90Label(mode)+" · "+(mode===(current==="ALL"?"PAPER":current)&&m&&m.textContent?m.textContent+" · ":"")+"expanded view · Esc or ✕ to close");}
function gb87OpenLightbox(key,mode){if(!QLB_TITLES[key])return;QLB_MODE=mode||null;const lb=$("qLightbox");if(!lb)return;const fresh=QLB_KEY!==key;QLB_KEY=key;
 try{QLB_LASTFOCUS=document.activeElement;}catch(e){}
 setText("qLbTitle",QLB_TITLES[key]);lb.hidden=false;lb.setAttribute("aria-hidden","false");
 const body=$("qLbBody");if(body&&fresh){body.__h=undefined;}
 gb87SyncLightbox();if(body&&fresh)body.scrollTop=0;
 try{const x=$("qLbClose");if(x&&x.focus)x.focus({preventScroll:true});}catch(e){}}
function gb87CloseLightbox(){const lb=$("qLightbox");if(!lb||!QLB_KEY)return;QLB_KEY=null;lb.hidden=true;lb.setAttribute("aria-hidden","true");
 try{if(QLB_LASTFOCUS&&QLB_LASTFOCUS.focus)QLB_LASTFOCUS.focus({preventScroll:true});}catch(e){}QLB_LASTFOCUS=null;}
document.addEventListener("click",ev=>{const t=ev.target;if(!t||!t.closest)return;
 if(QLB_KEY&&t.closest("#qLightbox")){if(t.closest("[data-qlb-close]"))gb87CloseLightbox();return;}
 const trg=t.closest("#stage-quant [data-qexp]");if(!trg)return;
 if(t.closest("a,input,select,textarea,details"))return;
 ev.preventDefault();gb87OpenLightbox(trg.getAttribute("data-qexp"),trg.getAttribute("data-qmode"));});
document.addEventListener("keydown",ev=>{if(ev.key==="Escape"&&QLB_KEY){ev.preventDefault();gb87CloseLightbox();return;}
 if((ev.key==="Enter"||ev.key===" ")&&ev.target&&ev.target.classList&&ev.target.classList.contains("q-exp-surface")){ev.preventDefault();gb87OpenLightbox(ev.target.getAttribute("data-qexp"),ev.target.getAttribute("data-qmode"));}});

let QLB_MODE=null,quantAgain=false;
function gb90QuantParts(){
 const wrap=document.querySelector("#stage-quant .q-wrap");if(!wrap)return null;
 let top=$("gb90QuantTop");
 if(!top){
   top=document.createElement("div");top.id="gb90QuantTop";
   const k=$("qKpis");wrap.insertBefore(top,k||wrap.firstChild);
   const live=document.createElement("div");live.id="gb90QuantLive";live.className="gb90-panel live gb90-quant-section";live.hidden=true;
   setElHTML(live,'<div class="gb90-panel-title">'+gb90Badge({mode:"LIVE"})+' LIVE (REAL MONEY) · QUANT</div>'
    +'<div id="gb90LiveQuantEmpty"></div><div id="gb90LiveQuantBody">'
    +'<div id="gb90L-qKpis" class="q-kpis"></div><div class="gb90-quant-grid" style="margin-top:10px">'
    +'<div><div class="gb90-sub">LIVE · MONTE CARLO</div><div id="gb90L-qFanMeta" class="q-meta"></div><div id="gb90L-qFan" class="q-exp-surface" data-qexp="fan" data-qmode="LIVE" tabindex="0"></div></div>'
    +'<div><div class="gb90-sub">LIVE · TRADE TAPE</div><div id="gb90L-qTapeMeta" class="q-meta"></div><div id="gb90L-qTape" class="q-exp-surface" data-qexp="tape" data-qmode="LIVE" tabindex="0"></div></div>'
    +'<div><div class="gb90-sub">LIVE · MARKOUTS · IC · ALPHA/BETA · FILLS</div><div id="gb90L-qTele"></div></div>'
    +'<div><div class="gb90-sub">LIVE · AGENT TERMINAL</div><div id="gb90L-qTermMeta" class="q-meta"></div><div id="gb90L-qTerm" class="q-term"></div></div>'
    +'</div></div>');
   wrap.insertBefore(live,top);
   const label=document.createElement("div");label.id="gb90QuantMainLabel";label.className="gb90-panel-title";
   wrap.insertBefore(label,k||null);
 }
 return top;
}
function gb90QuantLoading(){
 gb90QuantParts();
 const m=gb90Current();
 ["qKpis","qFan","qTele","qLadder","qTape","qDepth","qTerm"].forEach(id=>setElHTML(id,'<div class="q-empty">Loading '+esc(gb90Label(m))+' quant data…</div>'));
 ["qFanMeta","qLadMeta","qTapeMeta","qDepthMeta","qTermMeta"].forEach(id=>setText(id,""));
 const live=$("gb90QuantLive");if(live)live.hidden=true;
 setText("gb90QuantMainLabel",gb90Label(m==="ALL"?"PAPER":m));
 setText("qMeta","Loading "+gb90Label(m)+"…");
 gb87SyncLightbox();
}
function gb90SwapLiveQuant(fn){
 const ids=["qKpis","qFan","qFanMeta","qTele","qTape","qTapeMeta","qTerm","qTermMeta"];
 const pairs=ids.map(id=>[$(id),$("gb90L-"+id),id]).filter(x=>x[0]&&x[1]);
 pairs.forEach(x=>{x[0].id="gb90T-"+x[2];x[1].id=x[2];});
 try{fn();}finally{pairs.forEach(x=>{x[1].id="gb90L-"+x[2];x[0].id=x[2];});}
}
function renderQuant(){const raw=QUANT;if(!raw)return;
 const selected=gb90Current();
 if(raw.mode&&raw.mode!==selected)return;
 gb90QuantParts();
 const all=raw.mode==="ALL";
 const q=all?((raw.by_mode||{}).PAPER||{}):raw;
 if(!raw.ok){setText("qMeta","Quant data unavailable — retrying…");}
 const live=$("gb90QuantLive");
 if(live){
   live.hidden=!all;
   if(all){
     const L=(raw.by_mode||{}).LIVE||{};
     const empty=!!L.empty;
     setElHTML("gb90LiveQuantEmpty",empty?'<div class="q-empty">No LIVE trades yet</div><div class="q-exp-surface" data-qexp="fan" data-qmode="LIVE" tabindex="0" style="padding:6px 0;cursor:pointer">Expand LIVE chart</div>':"");
     const body=$("gb90LiveQuantBody");if(body)body.hidden=empty;
     if(!empty)gb90SwapLiveQuant(()=>{qSafe("live kpis",()=>renderQKpis(L));qSafe("live fan",()=>renderQFan(L));qSafe("live tele",()=>renderQTele(L));qSafe("live tape",()=>renderQTape(L));qSafe("live term",()=>renderQTerm(L));});
   }
 }
 const mainMode=q.mode||"PAPER";
 setText("gb90QuantMainLabel",gb90Label(mainMode)+(all?" · separate from LIVE above":""));
 if(mainMode==="LIVE"&&q.empty){
   qSafe("kpis",()=>renderQKpis(q));
   ["qFan","qTele","qLadder","qTape","qDepth","qTerm"].forEach(id=>setElHTML(id,'<div class="q-empty">No LIVE trades yet</div>'));
   ["qFanMeta","qLadMeta","qTapeMeta","qDepthMeta","qTermMeta"].forEach(id=>setText(id,"LIVE · 0 trades"));
 }else{
   qSafe("kpis",()=>renderQKpis(q));qSafe("fan",()=>renderQFan(q));qSafe("tele",()=>renderQTele(q));qSafe("ladder",()=>renderQLadder(q));qSafe("tape",()=>renderQTape(q));qSafe("depth",()=>renderQDepth(q));qSafe("term",()=>renderQTerm(q));
 }
 qSafe("lightbox",()=>gb87SyncLightbox());
 if(raw.ok){const m=String(raw.generated_at||"").match(/\d\d:\d\d:\d\d/);setText("qMeta",gb90Label(selected)+" · updated "+(m?m[0]:"—")+" CST · read-only measurement · refreshes every 5 s while open");}
}
async function refreshQuant(){if(quantBusy){quantAgain=true;return;}quantBusy=true;const mode=gb90Current();
 try{const r=await fetch("/api/quant?mode="+encodeURIComponent(mode),{cache:"no-store"});if(!r.ok)throw 0;const data=await r.json();
   if(mode===gb90Current()){QUANT=data;renderQuant();}else{quantAgain=true;}
 }catch(e){if(mode===gb90Current())setText("qMeta","Quant data unavailable — retrying…");}
 quantBusy=false;
 if(quantAgain){quantAgain=false;if(ui.stage==="quant")refreshQuant();}
}
function quantLoop(){if(quantTimer){clearInterval(quantTimer);quantTimer=null;}if(ui.stage==="quant"){refreshQuant();quantTimer=setInterval(()=>{if(ui.stage==="quant"&&!document.hidden)refreshQuant();},5000);}}
function applyTabs(){document.querySelectorAll("#heroTabs .htab").forEach(b=>b.classList.toggle("on",b.dataset.stage===ui.stage));document.querySelectorAll(".stage-pane").forEach(p=>p.classList.toggle("on",p.id==="stage-"+ui.stage));document.querySelectorAll("#kfFilters .chip").forEach(b=>b.classList.toggle("on",b.dataset.kf===ui.kf));document.querySelectorAll("#dispTabs .chip").forEach(b=>b.classList.toggle("on",b.dataset.dt===ui.dt));}
$("heroTabs").addEventListener("click",ev=>{const b=ev.target.closest(".htab");if(!b)return;ui.stage=b.dataset.stage;saveUI();applyTabs();if(LAST){if(ui.stage==="swarm")renderSwarm(gb90View(LAST));if(ui.stage==="poly")renderPoly(gb90View(LAST));if(ui.stage==="battlefield")renderBattlefield(gb90View(LAST));}intelLoop();reportsLoop();quantLoop();});
$("kfFilters").addEventListener("click",ev=>{const b=ev.target.closest(".chip");if(!b)return;ui.kf=b.dataset.kf;saveUI();applyTabs();if(LAST)renderKillFeed(gb90View(LAST));});
$("dispTabs").addEventListener("click",ev=>{const b=ev.target.closest(".chip");if(!b)return;ui.dt=b.dataset.dt;saveUI();applyTabs();if(LAST)renderDispatches(gb90View(LAST));});
try{const hs=(location.hash||"").replace("#","");if(["battlefield","swarm","poly","intel","reports","quant"].indexOf(hs)>=0)ui.stage=hs;}catch(e){}
applyTabs();intelLoop();reportsLoop();quantLoop();
function openModal(id){$(id).classList.add("on");}
function closeModal(){document.querySelectorAll(".ov").forEach(x=>x.classList.remove("on"));}
document.querySelectorAll(".ov").forEach(o=>o.addEventListener("click",ev=>{if(ev.target===o)closeModal();}));
const gb91={perps:{pending:null,busy:false},poly:{pending:null,busy:false},pre:null,preBusy:false,preError:null};
function gb91Money(v){const x=Number(v||0);return "$"+(Number.isInteger(x)?String(x):x.toFixed(2));}
function gb91Phrase(v){const x=Number(v);return "go live, max $"+String(x);}
function gb91Poly(j){
 if(j&&j.poly_runtime_mode)return j.poly_runtime_mode;
 const l=(j&&j.poly_live_ledger)||{};
 return {poly_mode:l.armed?"LIVE":"PAPER",poly_live_max_usd:l.live_max_usd||0,poly_live_max_bet_usd:l.live_max_bet_usd||0,armed:!!l.armed,blockers:[]};
}
function gb91Label(prefix,live,cap,blocked){return prefix+(live?("LIVE "+gb91Money(cap)+(blocked?" · BLOCKED":"")):"PAPER");}
function gb91RenderTop(j){
 const st=j.desk_state||{},rm=j.runtime_mode||{},pm=gb91Poly(j);
 const pl=(rm.mode||st.mode||"PAPER").toUpperCase()==="LIVE";
 const ql=pm.poly_mode==="LIVE";
 setText("mode",gb91Label("PERPS: ",pl,rm.live_max_usd||st.live_max_usd||0,!!st.kill_switch)+" ▾");
 setCls("mode","pill mode-btn "+(pl?"p-live":"p-paper"));
 setText("polyMode",gb91Label("POLY: ",ql,pm.poly_live_max_usd,ql&&!pm.armed)+" ▾");
 setCls("polyMode","pill mode-btn "+(ql?"p-live":"p-paper"));
}
function openModeModal(){openModal("ovMode");const saved=LAST&&LAST.desk_state?Number(LAST.desk_state.live_perp_max_margin_usd||0):0;$("g91-perps-bet").value=saved>0?String(saved):"";if(LAST)renderModeModal(LAST);gb91LoadPreflight();}
async function gb91Post(path,body){
 const r=await fetch(path,{method:"POST",headers:{"X-Timeless-Desk":"1","Content-Type":"application/json"},body:JSON.stringify(body||{})});
 let j={};try{j=await r.json();}catch(e){j={ok:false,error:"Unexpected server response"};}
 return {ok:r.ok&&j.ok,j:j};
}
async function gb91LoadPreflight(){
 if(gb91.preBusy)return;
 gb91.preBusy=true;
 try{const r=await gb91Post("/api/poly_preflight",{});if(r.ok){gb91.pre=r.j;gb91.preError=null;}else{gb91.preError=r.j.error||"Readiness check failed";}}
 catch(e){gb91.preError="Readiness check failed";}
 finally{gb91.preBusy=false;if(LAST&&$("ovMode").classList.contains("on"))renderModeModal(LAST);}
}
function gb91Checks(list){
 return list.map(c=>'<div class="chk-row chk-'+(c.severity|| (c.ok?"ok":"err"))+'"><span class="chk-dot"></span><div><b>'+esc(c.label||c.id||"")+'</b><span>'+esc(c.detail||"")+'</span></div></div>').join("");
}
function renderPolyReadiness(j){try{const pr=j&&j.poly_live_readiness,box=$("polyReadySection");if(!box)return;const pc=(pr&&Array.isArray(pr.checks))?pr.checks:[];const pill=$("polyReadyPill");if(!pr||!pc.length){if(pill){pill.textContent="LOCKED IN PAPER";pill.className="rd-pill rd-lock";}setHTML("polyModeChecks",'<div class="chk-row chk-warn"><span class="chk-dot"></span><div><b>Polymarket readiness unavailable</b><span>Polymarket stays locked in PAPER.</span></div></div>');setText("polyReadyNote",(pr&&pr.note)||"The PAPER\u2192LIVE switch arms Hyperliquid Perps. Polymarket stays locked in PAPER until its own locks are explicitly unlocked.");return;}const rdy=Boolean(pr.ready);if(pill){pill.textContent=rdy?"READY":"LOCKED IN PAPER";pill.className="rd-pill "+(rdy?"rd-ready":"rd-lock");}setHTML("polyModeChecks",pc.map(c=>{const sv=(c&&c.severity)==="ok"?"ok":(c&&c.severity)==="warn"?"warn":"err";return '<div class="chk-row chk-'+sv+'"><span class="chk-dot"></span><div><b>'+esc(c.label||c.id||"")+"</b><span>"+esc(c.detail||"")+"</span></div></div>";}).join(""));setText("polyReadyNote",pr.note||"");}catch(e){}}
function renderModeModal(j){
 j=j||{};
 const st=j.desk_state||{},rd=j.live_readiness,acct=(rd&&rd.account_summary)||{};
 const perpsLive=String(st.mode||"PAPER").toUpperCase()==="LIVE";
 const pm=gb91Poly(j),polyLive=pm.poly_mode==="LIVE",killed=!!st.kill_switch;
 setText("modeModalTitle","Trading modes");
 setText("g91-perps-status",gb91Label("",perpsLive,st.live_max_usd,killed));
 setCls("g91-perps-status","pill "+(perpsLive?"p-live":"p-paper"));
 setText("g91-poly-status",gb91Label("",polyLive,pm.poly_live_max_usd,polyLive&&!pm.armed));
 setCls("g91-poly-status","pill "+(polyLive?"p-live":"p-paper"));
 $("g91-perps").classList.toggle("g91-is-live",perpsLive);
 $("g91-poly").classList.toggle("g91-is-live",polyLive);
 setText("g91-perps-wallet","Hyperliquid live equity: "+(acct.total_equity_usd==null?"—":usd(acct.total_equity_usd))+(perpsLive&&Number(st.live_perp_max_margin_usd)>0?(" · per-position margin cap "+usd(Number(st.live_perp_max_margin_usd))):""));
 const hcap=Number($("liveBudgetInput").value||0);
 $("g91-perps-bet").placeholder=hcap>0?String(Math.floor(hcap*35+1e-8)/100):"";
 let pc=(rd&&rd.checks)||[];
 if(pc.length){
   pc=pc.map(c=>c.id==="kill_switch"?Object.assign({},c,{ok:!killed,severity:killed?"err":"ok",detail:killed?"Kill switch is ACTIVE":"Kill switch clear"}):c);
   setHTML("modeChecks",gb91Checks(pc));
 }else setHTML("modeChecks",gb91Checks([{label:"Waiting for readiness scan",detail:"Monitor refreshes Hyperliquid live checks every 60 s.",severity:"warn"}]));

 const l=j.poly_live_ledger||{};
 const pre=gb91.pre;
 const bal=pre&&pre.wallet_pusd!=null?pre.wallet_pusd:l.wallet_pusd;
 setText("g91-poly-wallet","Real Polymarket wallet: "+(bal==null?"—":usd(bal))+" pUSD"+(polyLive?(" · per-bet cap "+usd(pm.poly_live_max_bet_usd)):""));
 const pr=j.poly_live_readiness;
 if(pre&&Array.isArray(pre.checks)){
   const checks=pre.checks.map(c=>{
     if(c.id==="kill_switch")return Object.assign({},c,{ok:!killed,detail:killed?"Kill switch is ACTIVE":"Clear"});
     if(c.id==="wallet"&&l.wallet_pusd!=null)return Object.assign({},c,{detail:usd(l.wallet_pusd)+" pUSD",ok:Number(l.wallet_pusd)>0&&!l.wallet_error});
     return c;
   });
   setHTML("polyModeChecks",gb91Checks(checks));
   const ready=checks.every(c=>c.ok);
   setText("polyReadyPill",polyLive?(pm.armed?"LIVE · ARMED":"LIVE · BLOCKED"):(ready?"READY TO ARM":"BLOCKED"));
   setCls("polyReadyPill","rd-pill "+(ready?"rd-ready":"rd-lock"));
   setText("polyReadyNote",polyLive&&pm.blockers&&pm.blockers.length?pm.blockers.join("; "):"Wallet, approvals, location and CLOB V2 are checked again before Polymarket goes LIVE.");
 }else{
   renderPolyReadiness(j);
 }
 const cap=Number($("g91-poly-cap").value||0);
 $("g91-poly-bet").placeholder=cap>0?String(Math.round(Math.min(10,cap/3)*100)/100):"";
 for(const k of ["perps","poly"]){
   const live=k==="perps"?perpsLive:polyLive,g=gb91[k];
   $("g91-"+k+"-live").disabled=g.busy||killed;
   $("g91-"+k+"-paper").disabled=g.busy||!live;
   const name=k==="perps"?"Perps":"Polymarket";
   setText("g91-"+k+"-live",(live?"Update "+name+" LIVE caps":"Switch "+name+" to LIVE"));
 }
}
function gb91Msg(k,text,kind){const e=$("g91-"+k+"-msg");setText(e,text||"");setCls(e,"g91-msg "+(kind||""));}
function gb91Cancel(k){
 if(gb91[k].busy)return;
 gb91[k].pending=null;
 $("g91-"+k+"-confirm").style.display="none";
 $("g91-"+k+"-input").value="";
}
function gb91Changed(k){
 if(gb91[k].pending){gb91Cancel(k);gb91Msg(k,"Settings changed. Start the switch again to confirm the new settings.","");}
 if(k==="poly"){const cap=Number($("g91-poly-cap").value||0);$("g91-poly-bet").placeholder=cap>0?String(Math.round(Math.min(10,cap/3)*100)/100):"";}
 if(k==="perps"){const cap=Number($("liveBudgetInput").value||0);$("g91-perps-bet").placeholder=cap>0?String(Math.floor(cap*35+1e-8)/100):"";}
}
function gb91Sync(k){
 const p=gb91[k].pending;if(!p)return;
 const typed=$("g91-"+k+"-input").value.trim().toLowerCase();
 $("g91-"+k+"-final").disabled=gb91[k].busy||(p.body.target_mode==="LIVE"&&typed!==p.phrase.toLowerCase());
}
async function gb91Begin(k,target){
 const g=gb91[k];if(g.busy)return;
 gb91Msg(k,"","");
 const body={sleeve:k==="perps"?"PERPS":"POLYMARKET",target_mode:target};
 if(target==="LIVE"){
   const raw=$(k==="perps"?"liveBudgetInput":"g91-poly-cap").value.trim();
   const cap=Number(raw);
   if(!raw||!Number.isFinite(cap)||cap<=0){gb91Msg(k,"Enter a total live cap greater than $0.","err");return;}
   body.live_max_usd=cap;
   if(k==="perps"){
     body.live_level=$("liveLevelSelect").value||"L1";
     const b=$("g91-perps-bet").value.trim();
     if(b!==""){
       const bet=Number(b);
       if(!Number.isFinite(bet)||bet<=0){gb91Msg(k,"Enter a valid per-position margin cap or leave it blank.","err");return;}
       if(bet>Math.min(cap,cap*0.35)+1e-9){gb91Msg(k,"Per-position margin cap cannot exceed "+usd(Math.floor(cap*35+1e-8)/100)+" (35% of the total Hyperliquid cap).","err");return;}
       body.live_perp_max_margin_usd=bet;
     }else body.live_perp_max_margin_usd="";
   }
   else{
     const b=$("g91-poly-bet").value.trim();
     if(b!==""){
       const bet=Number(b);
       if(!Number.isFinite(bet)||bet<=0){gb91Msg(k,"Enter a valid per-bet cap or leave it blank.","err");return;}
       body.poly_live_max_bet_usd=bet;
     }
   }
 }
 g.busy=true;
 try{
   const r=await gb91Post("/api/mode/prepare",body);
   if(!r.ok){gb91Msg(k,r.j.error||"Cannot change mode","err");return;}
   const name=k==="perps"?"Hyperliquid Perps":"Polymarket";
   g.pending={body:body,token:r.j.confirmation_token,phrase:r.j.required_confirmation||""};
   let title;
   if(target==="LIVE"){
     title="Step 2 of 2: "+name+" will trade REAL MONEY with a total cap of "+usd(r.j.live_max_usd)
       +(k==="poly"?(" and up to "+usd(r.j.poly_live_max_bet_usd)+" per bet"):(" ("+body.live_level+")"+(Number(r.j.live_perp_max_margin_usd)>0?(", up to "+usd(r.j.live_perp_max_margin_usd)+" margin per position"):", within existing per-position risk limits")))+".";
   }else{
     title="Step 2 of 2: switch "+name+" to PAPER?"+(k==="poly"?" Resting live Polymarket orders will be cancelled; filled positions remain until settlement.":"");
   }
   setText("g91-"+k+"-confirm-title",title);
   setText("g91-"+k+"-phrase",g.pending.phrase);
   $("g91-"+k+"-input").value="";
   $("g91-"+k+"-input").placeholder=g.pending.phrase;
   $("g91-"+k+"-typed").style.display=target==="LIVE"?"":"none";
   setText("g91-"+k+"-final",target==="LIVE"?("Confirm "+name+" LIVE"):("Confirm "+name+" PAPER"));
   setCls("g91-"+k+"-final","btn "+(target==="LIVE"?"btn-live":"btn-paper"));
   $("g91-"+k+"-confirm").style.display="";
 }catch(e){gb91Msg(k,"Request failed. No change was confirmed.","err");}
 finally{g.busy=false;gb91Sync(k);if(LAST)renderModeModal(LAST);}
 if(g.pending&&target==="LIVE")$("g91-"+k+"-input").focus();
}
async function gb91Final(k){
 const g=gb91[k],p=g.pending;if(!p||g.busy)return;
 const body=Object.assign({},p.body,{confirmation_token:p.token,second_confirmation:true});
 if(body.target_mode==="LIVE"){
   body.confirmation=$("g91-"+k+"-input").value.trim();
   if(body.confirmation.toLowerCase()!==p.phrase.toLowerCase()){gb91Msg(k,"Type exactly: "+p.phrase,"err");return;}
 }
 g.busy=true;gb91Sync(k);gb91Msg(k,body.target_mode==="LIVE"?"Checking readiness and switching…":"Switching to PAPER…","");
 try{
   const r=await gb91Post(k==="poly"?"/api/poly_mode":"/api/mode",body);
   g.pending=null;
   $("g91-"+k+"-confirm").style.display="none";
   $("g91-"+k+"-input").value="";
   if(r.ok){gb91Msg(k,r.j.message||"Mode changed","ok");toast(r.j.message||"Mode changed");}
   else gb91Msg(k,r.j.error||"Blocked by server readiness check","err");
 }catch(e){g.pending=null;$("g91-"+k+"-confirm").style.display="none";gb91Msg(k,"Request failed. Check the current status before trying again.","err");}
 finally{g.busy=false;if(LAST)renderModeModal(LAST);refresh();if(k==="poly")gb91LoadPreflight();}
}
async function doKill(){closeModal();try{const r=await fetch("/api/kill",{method:"POST",headers:{"X-Timeless-Desk":"1"}});const j=await r.json();toast(j.ok?("KILL SWITCH fired in "+Number(j.elapsed_ms).toFixed(1)+" ms · closed "+(j.closed||[]).length+" · cancelled "+j.cancelled):("Kill failed: "+(j.error||U)));}catch(e){toast("Kill request failed");}refresh();}
async function doRestart(){closeModal();try{const r=await fetch("/api/restart",{method:"POST",headers:{"X-Timeless-Desk":"1"}});const j=await r.json();toast(j.message||(j.ok?"Restarted":"Restart failed"));}catch(e){toast("Restart request failed");}refresh();}
async function togglePauseEntries(){const paused=Boolean(LAST&&LAST.entries_paused),url=paused?"/api/entries/resume":"/api/entries/pause";try{const r=await fetch(url,{method:"POST",headers:{"X-Timeless-Desk":"1"}});const j=await r.json();toast(j.message||(j.ok?"Updated":"Failed"));}catch(e){toast("Request failed");}refresh();}
async function doFlatAll(){if(!confirm("Flatten ALL open positions now?"))return;try{const r=await fetch("/api/flat",{method:"POST",headers:{"X-Timeless-Desk":"1"}});const j=await r.json();toast(j.message||(j.ok?"Flattened":"Flatten failed"));}catch(e){toast("Flatten request failed");}refresh();}
async function decideApproval(id,dec){try{const r=await fetch("/api/approvals/"+id+"/decide",{method:"POST",headers:{"X-Timeless-Desk":"1","Content-Type":"application/json"},body:JSON.stringify({decision:dec})});const j=await r.json();toast(j.message||("Approval #"+id+" "+dec));}catch(e){toast("Decision failed");}refresh();}
async function faucetPost(body,label){if(!confirm("PAPER Faucet: "+label+"?"))return;try{const r=await fetch("/api/paper/faucet",{method:"POST",headers:{"X-Timeless-Desk":"1","Content-Type":"application/json"},body:JSON.stringify(body)});const j=await r.json();toast(j.message||j.error||(j.ok?"Faucet done":"Faucet failed"));}catch(e){toast("Faucet request failed");}refresh();}
function faucetAdd(a){faucetPost({action:"add",amount:a},"add +$"+a.toLocaleString("en-US")+" simulated PAPER funds");}
function faucetRefill(){faucetPost({action:"refill_1000"},"refill PAPER equity back to $1,000");}
async function resetBaseline(){if(!confirm("Reset the PAPER scorecard baseline to now? No trade history will be deleted."))return;try{const r=await fetch("/api/scorecard/reset-baseline",{method:"POST",headers:{"X-Timeless-Desk":"1"}});const j=await r.json();toast(j.message||(j.ok?"Baseline reset":"Reset failed"));}catch(e){toast("Reset failed");}refresh();}
function gb93Flags(j){const st=(j&&j.desk_state)||{};return {LIVE:Boolean(j&&(j.live_paused!=null?j.live_paused:st.live_paused)),PAPER:Boolean(j&&(j.paper_paused!=null?j.paper_paused:st.paper_paused))};}
function gb93Render(j){const f=gb93Flags(j);for(const scope of ["LIVE","PAPER"]){const suffix=scope==="LIVE"?"Live":"Paper";setText("btnPause"+suffix,(f[scope]?"▶ Resume ":"⏸ Pause ")+scope);setText("gb93"+suffix+"Status",scope+(scope==="LIVE"?" · REAL MONEY":" · SIMULATED")+" · "+(f[scope]?"ENTRIES PAUSED":"ENTRIES ACTIVE"));}}
async function gb93Pause(scope){const paused=gb93Flags(LAST)[scope];try{const r=await fetch("/api/pause",{method:"POST",headers:{"X-Timeless-Desk":"1","Content-Type":"application/json"},body:JSON.stringify({scope:scope,paused:!paused})});const j=await r.json();toast(j.message||j.error||(j.ok?"Updated":"Failed"));}catch(e){toast("Request failed");}refresh();}
async function gb93Flatten(scope){const msg=scope==="LIVE"?"FLATTEN LIVE — REAL MONEY\n\nClose ALL real Hyperliquid positions with reduce-only orders and cancel resting LIVE orders?\nFilled LIVE Polymarket positions cannot be sold by this desk and will remain until settlement.\nPAPER positions will not be touched.":"FLATTEN PAPER — SIMULATED\n\nClose all simulated PAPER positions and cancel PAPER orders?\nLIVE positions and real money will not be touched.";if(!confirm(msg))return;try{const r=await fetch("/api/flatten",{method:"POST",headers:{"X-Timeless-Desk":"1","Content-Type":"application/json"},body:JSON.stringify({scope:scope})});const j=await r.json();toast(j.message||j.error||(j.ok?"Flattened":"Flatten failed"));}catch(e){toast("Flatten request failed");}refresh();}
function renderTop(j){gb93Render(j);const st=j.desk_state||{},rm=j.runtime_mode||{},mode=(rm.mode||st.mode||"PAPER").toUpperCase();gb91RenderTop(j);if($("ovMode").classList.contains("on"))renderModeModal(j);const mm=st.market_mode||U;setHTML("mmode","<small>Regime</small> "+esc(mm));setCls("mmode","pill "+(mm==="CALM"?"p-calm":mm==="CAREFUL"?"p-careful":mm==="NO_BUYS"?"p-nobuys":""));const kp=$("ksPill"),br=$("btnRestart");if(st.kill_switch){kp.style.display="";setText(kp,"🚨 KILL SWITCH ON"+(st.kill_reason?" · "+st.kill_reason:""));if(br)br.style.display="";}else{kp.style.display="none";if(br)br.style.display="none";}const mb=j.macro_blackout,mp=$("macroPill");if(mp){if(!mb){setText(mp,"MACRO —");setCls("macroPill","pill p-macro-ok");}else if(mb.blocked){setText(mp,"⛔ MACRO BLACKOUT"+(mb.event?(" · "+(typeof mb.event==="string"?mb.event:(mb.event.name||""))):""));setCls("macroPill","pill p-macro-blk");}else{const nx=mb.next;let t="";if(nx)t=typeof nx==="string"?nx:[nx.name||nx.event||"",nx.utc?String(nx.utc).slice(0,10):(nx.date||"")].filter(Boolean).join(" ");setText(mp,"MACRO CLEAR"+(t?(" · "+t):""));setCls("macroPill","pill p-macro-ok");}}$("pausePill").style.display=(j.live_paused||j.paper_paused||j.entries_paused)?"":"none";setText("btnPause",j.entries_paused?"▶ Resume":"⏸ Pause");$("faucetBox").style.display=(mode==="PAPER")?"inline-flex":"none";setText("kEq",usd(st.equity_usd));const fTot=Number(j.paper_faucet_total_usd||0);setText("kEqSub",fTot>0?("faucet +"+usd(fTot)):"");const tpnl=j.paper_trading_pnl_usd!=null?j.paper_trading_pnl_usd:st.daily_pnl_usd;setText("kPnl",sgn(tpnl));setCls("kPnl","kv "+cls(tpnl));const si=slotInfo(j);setText("kSlots",si.label);const hbs=j.heartbeats||[],fresh=hbs.filter(x=>x.health==="fresh").length;setText("kAg",fresh+"/"+hbs.length);setCls("kAg","kv "+(fresh===hbs.length&&hbs.length>0?"up":"amb"));setText("btc","$"+px(st.btc_px));setHTML("btc1h",'<span class="'+cls(st.btc_1h_pct)+'">'+pc(st.btc_1h_pct)+"</span>");setText("sol","$"+px(st.sol_px));setHTML("sol1h",'<span class="'+cls(st.sol_1h_pct)+'">'+pc(st.sol_1h_pct)+"</span>");const ab=$("approvalBanner"),aps=j.pending_approvals||[];if(!aps.length){ab.style.display="none";}else{ab.style.display="block";setHTML(ab,'<div style="font:700 12px var(--mono);color:var(--amb);margin-bottom:6px">⚡ PENDING L1 ENTRY APPROVALS ('+aps.length+")</div>"+aps.map(a=>'<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:6px 0;border-top:1px solid rgba(255,255,255,0.08)"><div><b>#'+a.id+"</b> "+sleeve(a.sleeve)+" <b>"+esc(a.symbol)+"</b> "+'<span class="side-chip side-'+esc(sideDisplay(a).cls)+'">'+esc(sideDisplay(a).label)+"</span>"+" "+usd(a.size_usd)+" @ "+px(a.entry_price)+" (stop "+px(a.stop_price)+') <span class="dim">expires '+esc(tm(a.expires_at))+'</span></div><div style="display:flex;gap:6px"><button class="btn btn-paper" onclick="decideApproval('+a.id+',\x27APPROVED\x27)">Approve</button><button class="btn btn-kill" onclick="decideApproval('+a.id+',\x27REJECTED\x27)">Reject</button></div></div>').join(""));}}
function updateTrail(p){const id=String(p.id),cur=Number(p.last_price!=null?p.last_price:p.entry_price),ent=Number(p.entry_price||cur),pk=Number(p.peak_price||cur);if(!PRICE_TRAILS[id]){const pts=[],steps=22;for(let i=0;i<=steps;i++){const t=i/steps;let v;if(t<0.55){const u=t/0.55;v=ent+(pk-ent)*(u*u*(3-2*u));}else{const u=(t-0.55)/0.45;v=pk+(cur-pk)*(u*u*(3-2*u));}const jitter=(Math.sin(i*1.9+p.id)*0.12+Math.cos(i*0.9)*0.08)*Math.abs(pk-ent||ent*0.002);pts.push(i===0?ent:(i===steps?cur:v+jitter*(1-Math.abs(t-0.5))));}PRICE_TRAILS[id]=pts;}else{const arr=PRICE_TRAILS[id];arr.push(cur);if(arr.length>72)arr.shift();}return PRICE_TRAILS[id];}
function hudParseTs(s){if(!s)return null;const m=String(s).match(/(\d{4})-(\d\d)-(\d\d)[ T](\d\d):(\d\d):(\d\d)(?:\.\d+)?\s*(?:UTC)?\s*([+-]\d\d?)?(?::?(\d\d))?/);if(!m)return null;const off=m[7]!=null?(Number(m[7])*60+(Number(m[7])<0?-1:1)*Number(m[8]||0)):-360;return Date.UTC(+m[1],+m[2]-1,+m[3],+m[4],+m[5],+m[6])-off*60000;}
function hudDur(ms){if(ms==null||!isFinite(ms))return "—";let s=Math.max(0,Math.round(ms/1000));const h=Math.floor(s/3600),mi=Math.floor((s%3600)/60);if(h>0)return h+"h "+String(mi).padStart(2,"0")+"m";if(mi>0)return mi+"m "+String(s%60).padStart(2,"0")+"s";return s+"s";}
function hudClock(sec){sec=Math.max(0,Math.round(sec));const h=Math.floor(sec/3600),mi=Math.floor((sec%3600)/60),ss=sec%60;return (h>0?(h+":"):"")+String(mi).padStart(2,"0")+":"+String(ss).padStart(2,"0");}
function hudSym(p,isPoly){const s=String(p.symbol||"");if(!isPoly)return s;const m=s.match(/^poly-([A-Za-z0-9]+)-(\d+[MHD])/i);return m?(m[1].toUpperCase()+" "+m[2].toUpperCase()):s;}
function hudClamp(v,a,b){return Math.max(a,Math.min(b,v));}
function hudSpark(trail,ent,col,uid,isPoly){const W=600,H=64,L=4,Rr=596,T=7,B=57;const vals=trail.concat([ent]).filter(v=>isFinite(v));let mn=Math.min.apply(null,vals),mx=Math.max.apply(null,vals);const pad=(mx-mn)*0.18||Math.abs(ent)*0.002||0.01;mn-=pad;mx+=pad;const Y=v=>B-((v-mn)/(mx-mn))*(B-T),X=i=>L+(i/Math.max(trail.length-1,1))*(Rr-L);const pts=trail.map((v,i)=>X(i).toFixed(1)+","+Y(v).toFixed(1));const last=trail.length-1,xE=X(last),yE=Y(trail[last]),yEnt=Y(ent);let s='<svg viewBox="0 0 '+W+" "+H+'" preserveAspectRatio="none"><defs><linearGradient id="hsg_'+uid+'" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="'+col+'" stop-opacity="0.38"/><stop offset="100%" stop-color="'+col+'" stop-opacity="0.0"/></linearGradient><filter id="hsf_'+uid+'" x="-5%" y="-20%" width="110%" height="140%"><feGaussianBlur stdDeviation="2.4" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>';s+='<polygon points="'+L.toFixed(1)+","+B+" "+pts.join(" ")+" "+xE.toFixed(1)+","+B+'" fill="url(#hsg_'+uid+')"/>';s+='<line x1="'+L+'" y1="'+yEnt.toFixed(1)+'" x2="'+Rr+'" y2="'+yEnt.toFixed(1)+'" stroke="#ffb800" stroke-width="1" stroke-dasharray="4 4" opacity="0.7" vector-effect="non-scaling-stroke"/>';s+='<polyline points="'+pts.join(" ")+'" fill="none" stroke="'+col+'" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" filter="url(#hsf_'+uid+')" vector-effect="non-scaling-stroke"/>';s+='<circle cx="'+xE.toFixed(1)+'" cy="'+yE.toFixed(1)+'" r="7" fill="'+col+'" opacity="0.22"/><circle cx="'+xE.toFixed(1)+'" cy="'+yE.toFixed(1)+'" r="3" fill="#fff" stroke="'+col+'" stroke-width="1.5"/></svg>';return s;}
// GB-64: compact Polymarket 1H alignment pill for open Perps cards (display only)
function pa64Badge(p){try{const sl86=normS(p.sleeve);if(sl86!=="PERPS"&&sl86!=="PREDICTION")return "";const a=p.poly_alignment;if(!a||!a.status)return "";const st=String(a.status).toUpperCase();if(st==="UNAVAILABLE")return "";const cls=st==="CONFLICT"?"pa64-conflict":(st==="ALIGNED"?"pa64-aligned":"pa64-neutral");const icon=st==="CONFLICT"?"⚠ ":(st==="ALIGNED"?"✓ ":"◆ ");if(sl86==="PREDICTION"){return '<span class="hud-pill pa64 '+cls+'" title="'+esc(a.tooltip||a.label||st)+'">'+icon+esc(a.label||st)+'</span>';}let tip="Polymarket 1H "+(a.ref_coin||"")+(a.is_proxy?" (BTC proxy for "+String(p.symbol||"")+")":"")+": UP "+(a.up_prob!=null?Math.round(a.up_prob*100)+"%":"n/a")+" · DOWN "+(a.down_prob!=null?Math.round(a.down_prob*100)+"%":"n/a");if(a.opposing_open_poly)tip+=" · open opposing Polymarket bet "+(a.opposing_open_poly_symbol||"");if(a.age_s!=null)tip+=" · scan "+Math.round(a.age_s)+"s ago";return '<span class="hud-pill pa64 '+cls+'" title="'+esc(tip)+'">'+icon+esc(a.label||("POLY 1H "+st))+'</span>';}catch(e){return "";}}
function hudCard(p,j){
const trail=updateTrail(p),isPoly=normS(p.sleeve)==="PREDICTION",holdPoly=isPoly&&!!((j.risk||{}).POLY_HOLD_TO_EXPIRY),isShort=String(p.side||"LONG").toUpperCase()==="SHORT",dir=isShort?-1:1;
const ent=Number(p.entry_price||0),stp=Number(p.stop_price||(isShort?ent*1.05:ent*0.95)),cur=Number(p.last_price!=null?p.last_price:ent);
const unrl=Number(p.unrealized_usd||0),movePct=ent?((cur-ent)/ent*dir*100):0,fav=unrl>=0,mood=fav?"pos":"neg",col=fav?"#00ff88":"#ff2a85",uid="hud"+p.id,size=Number(p.size_usd||0);
const sd=sideDisplay(p),sdLab=String(sd.label||"").toUpperCase(),upSide=(sd.cls==="long"||sd.cls==="LONG");
const opened=hudParseTs(p.opened_at),elapsed=opened!=null?hudDur(Date.now()-opened):"—";
let h='<div data-mode="'+gb90Mode(p)+'" class="hud-card mood-'+mood+(isPoly?" card-poly":" card-perps")+(gb90Mode(p)==="LIVE"?" gb90-card-live":"")+'"><i class="hud-corner tl"></i><i class="hud-corner br"></i>';
h+='<div class="hud-head"><div class="hud-idl"><div class="hud-idrow"><span class="hud-sym">'+esc(hudSym(p,isPoly))+'</span>'+gb90Badge(p)+'<span class="hud-dir '+(upSide?"d-long":"d-short")+'">'+(upSide?"▲ ":"▼ ")+esc(sdLab)+'</span></div><div class="hud-sub"><span class="hud-chip">#'+esc(p.id)+'</span><span class="hud-chip">⏱ '+esc(elapsed)+'</span>'+(isPoly&&p.question?'<span class="hud-chip q" title="'+esc(p.question)+'">'+esc(String(p.question).replace(/^.*-\s*/,""))+'</span>':(!isPoly&&normS(p.sleeve)!=="PERPS"?sleeve(p.sleeve):""))+'</div>'+settleCtl(p,j)+'</div>';
h+='<div class="hud-hero '+mood+'"><div class="lab">UNREALIZED P&amp;L</div><div class="pnl">'+sgn(unrl)+'</div><div class="pct">'+pc(movePct)+'</div></div></div>';
if(isPoly){
 const q=Number(p.qty||0)||(ent?size/ent:0),winUsd=Math.max(0,q*1-size),riskUsd=size;
 let xNow,xEnt,xStp=null,xTp=null;
 if(holdPoly){xNow=hudClamp(cur*100,2,98);xEnt=hudClamp(ent*100,0,100);}
 else{const ptp=Math.min(0.999,ent*1.25),plo=Math.min(stp,ent*0.5),pden=(ptp-plo)||1;const pp=v=>hudClamp((v-plo)/pden*100,0,100);xNow=hudClamp(pp(cur),2,98);xEnt=pp(ent);xStp=pp(stp);xTp=pp(ptp);}
 h+='<div class="hud-track">'+(holdPoly?'<span class="hud-lab l" style="color:#ff6f95">$0.00 LOSS</span><span class="hud-lab r" style="color:#00ff9d">$1.00 WIN</span>':'<span class="hud-lab l" style="color:#ff6f95">STOP '+cents(stp)+'</span><span class="hud-lab r" style="color:#00ff9d">TP +25% '+cents(ent*1.25)+'</span>');
 h+='<div class="hud-rail poly"><i class="hud-tick edge" style="left:0%"></i><i class="hud-tick edge" style="left:100%"></i>'+(holdPoly?'':'<i class="hud-tick stop" style="left:'+xStp.toFixed(1)+'%"></i><i class="hud-tick tp" style="left:'+xTp.toFixed(1)+'%"></i>')+'<i class="hud-tick entry" style="left:'+xEnt.toFixed(1)+'%"></i><span class="hud-reticle" style="left:'+xNow.toFixed(1)+'%;--rc:'+col+'"><i class="v"></i></span></div>';
 h+='<div class="hud-below"><span style="left:'+xEnt.toFixed(1)+'%;color:#ffd24a">ENTRY '+cents(ent)+'</span></div></div>';
 h+='<div class="hud-pills">';
 if(holdPoly)h+='<span class="hud-pill hold">◆ HOLD TO EXPIRY</span>';else h+='<span class="hud-pill stop">STOP '+cents(stp)+'</span><span class="hud-pill tp">TP +25% '+cents(ent*1.25)+'</span>';
 const endTs=Number(p.poly_end_ts||0);if(endTs>0){const left=endTs-Date.now()/1000;h+='<span class="hud-pill cd">'+(left>0?("⏳ "+hudClock(left)+" LEFT"):"⏳ SETTLING")+'</span>';}
 h+='<span class="hud-pill" style="color:'+col+'">NOW '+cents(cur)+'</span><span class="hud-pill win">WIN '+sgn(winUsd)+'</span><span class="hud-pill risk">RISK -'+usd(riskUsd).replace("-","")+'</span>'+pa64Badge(p)+'</div>';
}else{
 const bePx=ent*(1+dir*0.03),tp1Px=ent*(1+dir*0.04),tp2Px=ent*(1+dir*0.08);
 const prog=v=>{const den=(tp2Px-stp)*dir;return den?hudClamp(((v-stp)*dir)/den*100,0,100):50;};
 const xCur=hudClamp(prog(cur),2,98),xEnt=prog(ent),xBe=prog(bePx),xTp1=prog(tp1Px),tier=Number(p.tier_hit||0);
 const distStop=cur?Math.abs(cur-stp)/cur*100:0,nextTp=tier>=1?tp2Px:tp1Px,distTp=cur?((nextTp-cur)/cur*dir*100):0;
 h+='<div class="hud-track"><span class="hud-lab" style="left:'+xEnt.toFixed(1)+'%;color:#ffd24a">ENTRY</span><span class="hud-lab" style="left:'+xTp1.toFixed(1)+'%;color:#00ff88">TP1 +4%</span>';
 h+='<div class="hud-rail perps"><i class="hud-tick stop" style="left:0%"></i><i class="hud-tick entry" style="left:'+xEnt.toFixed(1)+'%"></i><i class="hud-tick be" style="left:'+xBe.toFixed(1)+'%"></i><i class="hud-tick tp" style="left:'+xTp1.toFixed(1)+'%"></i><i class="hud-tick tp2" style="left:100%"></i><span class="hud-reticle" style="left:'+xCur.toFixed(1)+'%;--rc:'+col+'"><i class="v"></i></span></div>';
 h+='<div class="hud-below"><span style="left:0;transform:none;color:#ff6f95">STOP</span><span style="left:'+xBe.toFixed(1)+'%;color:#00f0ff">BE +3%</span><span style="right:0;left:auto;transform:none;color:#c8ff6b">TP2 +8%</span></div></div>';
 const tierTag=tier>=1?"TP1 HIT · 50% LEFT":(movePct>=3?"BE ARMED":"D2 ARMED");
 h+='<div class="hud-pills"><span class="hud-pill stop">STOP -'+distStop.toFixed(2)+'%</span><span class="hud-pill tp">'+(tier>=1?"TO TP2 ":"TO TP1 ")+(distTp>=0?("+"+distTp.toFixed(2)+"%"):"HIT")+'</span><span class="hud-pill tier">'+tierTag+'</span>'+pa64Badge(p)+'</div>';
}
const fmt=isPoly?cents:(v=>"$"+px(v));
h+='<div class="hud-spark"><span class="cap">LIVE PRICE CURVE · ┄ ENTRY</span>'+hudSpark(trail,ent,col,uid,isPoly)+'</div>';
h+='<div class="hud-foot"><div class="hud-cell"><span>ENTRY</span><b>'+fmt(ent)+'</b></div><div class="hud-cell live" style="--lc:'+col+'"><span>LIVE</span><b>'+fmt(cur)+'</b></div><div class="hud-cell"><span>SIZE</span><b>'+usd(size)+'</b></div></div></div>';
return h;}
function hudBay(kind,title,list,maxN,j,emptyTxt){let slots="";for(let i=0;i<maxN;i++)slots+='<i class="hud-slot'+(i<list.length?" on":"")+'"></i>';let h='<div class="hud-bay bay-'+kind+'"><div class="hud-bay-head"><span class="hud-bay-title"><i></i>'+title+' BAY ('+list.length+'/'+maxN+')</span><span class="hud-bay-slots"><b>SLOTS</b>'+slots+'</span></div><div class="hud-cards">';h+=list.length?list.map(p=>hudCard(p,j)).join(""):'<div class="hud-empty"><span class="radar"></span><span>'+emptyTxt+'</span></div>';return h+'</div></div>';}
// ---- GB-52: guarded PAPER-only two-step SETTLE on open Perps cards ----
const settleState=new Map();const STL52_ARM_MS=6000;
function stl63Poly(p){return normS(p.sleeve)==="PREDICTION"&&/^poly-(BTC|ETH|SOL|XRP)-(15M|1H|4H)-(UP|DOWN)$/.test(String(p.symbol||""));}
function stl52IsLive(p){return String(p&&p.mode||"PAPER").toUpperCase()==="LIVE";}
function stl52Eligible(p,j){return (normS(p.sleeve)==="PERPS"||stl63Poly(p))&&String(p.status||"OPEN").toUpperCase()==="OPEN";}
function stl52Repaint(){const host=$("bfContainer");if(host)host.__h=null;const pb=$("paBets");if(pb)pb.__h=null;if(LAST){renderBattlefield(gb90View(LAST));if(typeof renderPoly==="function")renderPoly(gb90View(LAST));}}
function stl52Clear(pid){const s=settleState.get(pid);if(s&&s.timer)clearTimeout(s.timer);settleState.delete(pid);}
function settleCtl(p,j){if(!stl52Eligible(p,j))return "";const pid=Number(p.id),isLive=stl52IsLive(p),s=settleState.get(pid);let inner;
 if(!s)inner='<button type="button" class="stl52-go" data-stl="arm" data-pid="'+pid+'" data-live="'+(isLive?"1":"0")+'" title="'+(isLive?"REAL MONEY: Settle this LIVE position on the exchange (asks you to confirm)":"Settle this PAPER position at the live mark (asks you to confirm)")+'">SETTLE</button>';
 else if(s.st==="confirm")inner='<button type="button" class="stl52-ok" data-stl="confirm" data-pid="'+pid+'" data-live="'+(isLive?"1":"0")+'" title="Click to settle #'+pid+(isLive?" on the LIVE exchange (real money)":" at the live mark")+'">'+(isLive?"CONFIRM LIVE?":"CONFIRM?")+'</button><button type="button" class="stl52-x" data-stl="cancel" data-pid="'+pid+'" title="Cancel — keep this position open">✕</button>';
 else if(s.st==="settling")inner='<button type="button" class="stl52-busy" disabled>SETTLING…</button>';
 else inner='<button type="button" class="stl52-err" disabled title="'+esc(s.msg||"")+'">'+esc(s.msg||"REFUSED")+'</button>';
 return '<span class="stl52" data-pid="'+pid+'">'+inner+'</span>';}
async function stl52Send(pid){
 const allPos=LAST&&LAST.ledger_views?((LAST.ledger_views.LIVE&&LAST.ledger_views.LIVE.positions)||[]).concat((LAST.ledger_views.PAPER&&LAST.ledger_views.PAPER.positions)||[]):((LAST&&LAST.positions)||[]);
 const posObj=allPos.find(x=>Number(x.id)===Number(pid));
 const isLive=posObj?stl52IsLive(posObj):(gb90Filter==="LIVE");
 const ep=isLive?"/api/live_settle":"/api/paper_settle";
 try{const r=await fetch(ep,{method:"POST",headers:{"X-Timeless-Desk":"1","Content-Type":"application/json"},body:JSON.stringify({position_id:pid})});let j={};try{j=await r.json();}catch(e){}
 if(r.ok&&j.ok){const s=settleState.get(pid)||{};s.st="settling";settleState.set(pid,s);if(j.settled&&j.sleeve==="PREDICTION"){if(typeof toast==="function")toast("PAPER settled #"+pid+" "+(j.symbol||"")+" at "+(j.price_source||"best bid")+" "+Number(j.exit_price).toFixed(3)+" · P&L "+(Number(j.pnl_usd)>=0?"+":"−")+"$"+Math.abs(Number(j.pnl_usd)).toFixed(2));if(typeof refresh==="function")refresh();}
 else if(typeof toast==="function")toast("PAPER settle queued for #"+(j.symbol?pid+" "+j.symbol:pid)+(j.already_queued?" (already queued)":"")+" — FLASH closes it at the live mark.");}
 else{stl52Err(pid,(j&&j.error)?String(j.error):("HTTP "+r.status));}}
 catch(e){stl52Err(pid,"Network error");}
 stl52Repaint();}
function stl52Err(pid,msg){stl52Clear(pid);const s={st:"error",msg:"✕ "+msg.replace(/^Refused:\s*/i,"")};s.timer=setTimeout(()=>{settleState.delete(pid);stl52Repaint();},4000);settleState.set(pid,s);}
function stl52Sweep(pos){const open=new Set(pos.map(p=>Number(p.id)));for(const pid of Array.from(settleState.keys())){if(!open.has(pid))stl52Clear(pid);}}
(function(){["bfContainer","paBets"].forEach(hid=>{const host=$(hid);if(!host)return;host.addEventListener("click",ev=>{const b=ev.target.closest("button[data-stl]");if(!b||!host.contains(b))return;ev.preventDefault();ev.stopPropagation();const pid=Number(b.dataset.pid),act=b.dataset.stl;
 if(act==="arm"){stl52Clear(pid);const s={st:"confirm"};s.timer=setTimeout(()=>{const c=settleState.get(pid);if(c&&c.st==="confirm"){settleState.delete(pid);stl52Repaint();}},STL52_ARM_MS);settleState.set(pid,s);stl52Repaint();}
 else if(act==="cancel"){stl52Clear(pid);stl52Repaint();}
 else if(act==="confirm"){const c=settleState.get(pid);if(!c||c.st!=="confirm")return;if(c.timer)clearTimeout(c.timer);settleState.set(pid,{st:"settling"});stl52Repaint();stl52Send(pid);}});});})();
function renderBattlefield(j){const host=$("bfContainer");if(!host)return;const pos=j.positions||[],si=slotInfo(j);stl52Sweep(pos);const perps=pos.filter(p=>gb90Match(p)&&normS(p.sleeve)!=="PREDICTION"),polys=pos.filter(p=>gb90Match(p)&&normS(p.sleeve)==="PREDICTION");const rk=j.risk||{},_pr=((j.poly_arena||{}).rules)||{};const band=_pr.band_label||((Array.isArray(rk.POLY_BAND)&&rk.POLY_BAND.length===2)?(Math.round(rk.POLY_BAND[0]*100)+"–"+Math.round(rk.POLY_BAND[1]*100)+"¢"):"73–78¢");const html=hudBay("perps","PERPS",perps,si.maxN,j,"STANDBY · 0/"+si.maxN+" SLOTS — SCANNING HYPERLIQUID PERPS")+hudBay("poly","POLYMARKET",polys,si.maxY,j,"STANDBY · 0/"+si.maxY+" SLOTS — SCANNING "+band);setHTML(host,html);}
function renderChart(pts,startEq){const svg=$("chart");if(!svg)return;if(panelDataUnchanged("equity",[pts||[],startEq]))return;curvePts=pts||[];if(curvePts.length<2){setHTML(svg,'<text x="410" y="95" text-anchor="middle" fill="#496b5e" font-family="monospace" font-size="12">Collecting equity wave data…</text>');return;}const vals=curvePts.map(p=>Number(p.equity));let mn=Math.min.apply(null,vals.concat([startEq||Infinity])),mx=Math.max.apply(null,vals.concat([startEq||-Infinity]));if(!isFinite(mn))mn=0;if(!isFinite(mx))mx=1000;const pad=(mx-mn)*0.12||5;mn-=pad;mx+=pad;const W=820,H=190,L=56,R=806,T=14,B=166;const X=i=>L+(i/(curvePts.length-1))*(R-L),Y=v=>B-((v-mn)/(mx-mn))*(B-T);const path=curvePts.map((p,i)=>X(i).toFixed(1)+","+Y(Number(p.equity)).toFixed(1)).join(" "),area=X(0).toFixed(1)+","+B+" "+path+" "+X(curvePts.length-1).toFixed(1)+","+B;const last=vals[vals.length-1],peak=Math.max.apply(null,vals),dd=peak>0?((last-peak)/peak*100):0;if(gb90Filter==="LIVE"){let pk=vals[0],md=0;vals.forEach(v=>{pk=Math.max(pk,v);md=Math.max(md,pk-v);});setText("eqMeta","LIVE NOW "+usd(last)+" · PEAK "+usd(peak)+" · MAX DD "+usd(md));}
 else setText("eqMeta","NOW "+usd(last)+" · PEAK "+usd(peak)+" · DD "+pc(dd));let s='<defs><linearGradient id="eqLine" x1="0" y1="0" x2="1" y2="0"><stop offset="0%" stop-color="#00ff88"/><stop offset="55%" stop-color="#00f0ff"/><stop offset="100%" stop-color="#c850ff"/></linearGradient><linearGradient id="eqFill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#00ff88" stop-opacity="0.28"/><stop offset="60%" stop-color="#00f0ff" stop-opacity="0.08"/><stop offset="100%" stop-color="#c850ff" stop-opacity="0.0"/></linearGradient></defs>';for(let g=0;g<=3;g++){const v=mn+(mx-mn)*g/3,yy=Y(v);s+='<line x1="'+L+'" y1="'+yy.toFixed(1)+'" x2="'+R+'" y2="'+yy.toFixed(1)+'" stroke="rgba(0,255,136,0.09)" stroke-width="1"/><text x="'+(L-6)+'" y="'+(yy+3).toFixed(1)+'" text-anchor="end" fill="#5e8777" font-family="monospace" font-size="9.5">'+usd(v)+"</text>";}if(startEq>0){const ys=Y(startEq);s+='<line x1="'+L+'" y1="'+ys.toFixed(1)+'" x2="'+R+'" y2="'+ys.toFixed(1)+'" stroke="#ffb800" stroke-width="1" stroke-dasharray="4 4" opacity="0.6"/>';}curvePts.forEach((p,i)=>{if(p.label&&String(p.label).toLowerCase().includes("faucet")){const xf=X(i),yf=Y(Number(p.equity));s+='<line x1="'+xf.toFixed(1)+'" y1="'+T+'" x2="'+xf.toFixed(1)+'" y2="'+B+'" stroke="#00f0ff" stroke-width="1" stroke-dasharray="2 3" opacity="0.6"/><circle cx="'+xf.toFixed(1)+'" cy="'+yf.toFixed(1)+'" r="3.5" fill="#00f0ff"/>';}});s+='<polygon points="'+area+'" fill="url(#eqFill)"/><polyline points="'+path+'" fill="none" stroke="url(#eqLine)" stroke-width="2.2" stroke-linejoin="round"/>';const xl=X(curvePts.length-1),yl=Y(last);s+='<circle cx="'+xl.toFixed(1)+'" cy="'+yl.toFixed(1)+'" r="4.5" fill="#00ff88" stroke="#040706" stroke-width="1.5"/><g id="hov" style="display:none"><line id="hovL" y1="'+T+'" y2="'+B+'" stroke="#00f0ff" stroke-width="1" stroke-dasharray="3 3"/><circle id="hovC" r="4.5" fill="#00f0ff" stroke="#040706" stroke-width="1.5"/></g>';setHTML(svg,s);}
$("chart").addEventListener("mousemove",ev=>{if(curvePts.length<2)return;const r=$("chart").getBoundingClientRect(),rel=(ev.clientX-r.left)/r.width,idx=Math.max(0,Math.min(curvePts.length-1,Math.round(rel*(curvePts.length-1)))),p=curvePts[idx];if(!p)return;const vals=curvePts.map(x=>Number(x.equity)),startEq=gb90Filter==="LIVE"?0:((LAST&&LAST.risk)?LAST.risk.PAPER_STARTING_EQUITY_USD||0:0);let mn=Math.min.apply(null,vals.concat([startEq||Infinity])),mx=Math.max.apply(null,vals.concat([startEq||-Infinity]));const pad=(mx-mn)*0.12||5;mn-=pad;mx+=pad;const xx=56+(idx/(curvePts.length-1))*(806-56),yy=166-((Number(p.equity)-mn)/(mx-mn))*(166-14);const h=$("hov");if(h){h.style.display="";$("hovL").setAttribute("x1",xx);$("hovL").setAttribute("x2",xx);$("hovC").setAttribute("cx",xx);$("hovC").setAttribute("cy",yy);}const tip=$("tip");tip.style.display="block";tip.innerHTML="<b>"+usd(p.equity)+"</b> · "+esc(tm(p.at||""))+(p.label?(' · <span class="cyn">'+esc(p.label)+"</span>"):"");});
$("chart").addEventListener("mouseleave",()=>{const h=$("hov");if(h)h.style.display="none";$("tip").style.display="none";});
const SW_NODES=[{k:'HOUND',label:'HOUND',role:'Volume / Flow',x:140,y:108},{k:'SHADOW',label:'SHADOW',role:'Top-50 Whales',x:140,y:212},{k:'ECHO',label:'ECHO',role:'Sentiment',x:140,y:316},{k:'PREDICT',label:'ORACLE',role:'Poly 15m/1h/4h',x:140,y:420},{k:'INTEL',label:'INTEL',role:'Book · Flow · Premium',x:140,y:546},{k:'VAULT',label:'VAULT',role:'Liquidity / Cooldowns',x:540,y:112},{k:'FLASH',label:'FLASH',role:'Orderbook / Exec',x:540,y:512},{k:'BRAIN',label:'BRAIN',role:'Decision Core',x:540,y:312},{k:'ALARM',label:'ALARM',role:'Stops & Feed Watch',x:850,y:180},{k:'CASHOUT',label:'CASHOUT',role:'D2 TP +4% / +8%',x:850,y:444},{k:'CHIEF',label:'CHIEF',role:'Telegram & Briefs',x:1062,y:312}];
const SW_LINKS=[["HOUND","VAULT"],["SHADOW","VAULT"],["PREDICT","BRAIN"],["ECHO","VAULT"],["VAULT","FLASH"],["VAULT","BRAIN"],["FLASH","BRAIN"],["BRAIN","FLASH"],["BRAIN","ALARM"],["BRAIN","CASHOUT"],["BRAIN","CHIEF"],["ALARM","FLASH"],["CASHOUT","FLASH"],["INTEL","PREDICT"],["INTEL","BRAIN"]];
const SW_W=1180,SW_H=626,SW_NW=184,SW_NH=76,SW_IW=214,SW_BR=104;
let SW_HOV=null,SW_BUILT=false;
function swVoteColor(v){v=String(v||"").toUpperCase();if(v==="LONG"||v==="PASS"||v==="TRADE")return "#00ff88";if(v==="SHORT"||v==="REJECT"||v==="REJECTED"||v==="BLOCK")return "#ff3b8d";return "#00f0ff";}
function swHealthColor(h){return h==="fresh"?"#00ff88":(h==="aging"?"#ffb800":"#ff335c");}
function swUnesc(s){return String(s==null?"":s).replace(/&lt;/g,"<").replace(/&gt;/g,">").replace(/&quot;/g,'"').replace(/&#39;/g,"'").replace(/&amp;/g,"&");}
function swCut(s,n){s=swUnesc(s).replace(/\s+/g," ").trim();return s.length>n?s.slice(0,n-1)+"…":s;}
function swNode(k){return SW_NODES.find(x=>x.k===k);}
function swHalfW(k){return k==="BRAIN"?SW_BR:(k==="INTEL"?SW_IW/2:SW_NW/2);}
function swInfo(j){const sw=j.swarm||{},latest=sw.latest||{},br=sw.brain||null,votes=(br&&br.votes)||{},hb={};(j.heartbeats||[]).forEach(x=>hb[x.agent]=x);const opens=j.positions||[],info={};SW_NODES.forEach(n=>{const L=latest[n.k],p=(L&&L.payload)||{};let badge="IDLE",side=null,last="";if(n.k==="HOUND"){side=p.direction||null;badge=side?(side+" "+esc(p.symbol||"")):"SCANNING";}else if(n.k==="SHADOW"){side=p.vote||null;badge=side?(side+" "+esc(p.symbol||"")):"WATCHING";}else if(n.k==="ECHO"){side=(typeof p.echo==="number"&&p.echo>=0.5)?p.direction:null;badge=side?(side+" "+esc(p.symbol||"")):(L?"ABSTAIN "+esc(p.symbol||""):"IDLE");}else if(n.k==="PREDICT"){const d=hb.PREDICT;badge=d&&d.detail?"SCANNING":"IDLE";last=d?d.detail:"";}else if(n.k==="VAULT"){const v=String(p.verdict||"").toUpperCase();side=v==="PASS"?(p.direction||"PASS"):(v||null);badge=v?(v+" "+esc(p.symbol||"")):"READY";}else if(n.k==="FLASH"){side=votes.FLASH||null;badge=L?(esc(L.topic||"")+" "+esc(p.symbol||"")):"READY";}else if(n.k==="BRAIN"){side=br?br.side:null;badge=br?(esc(br.symbol||"")+" · L"+br.long+"/S"+br.short):"ONLINE";}else if(n.k==="ALARM"){side=votes.ALARM&&votes.ALARM!=="ABSTAIN"?votes.ALARM:null;badge="WATCH "+opens.length+" open";}else if(n.k==="CASHOUT"){badge="D2 +4%/+8% · "+opens.length+" open";}else if(n.k==="CHIEF"){badge="TELEGRAM LIVE";}else if(n.k==="INTEL"){const sm=j.intel_summary||{},bp=sm.btc_pressure;side=sm.fresh&&(sm.btc_vote==="LONG"||sm.btc_vote==="SHORT")?sm.btc_vote:null;badge=!sm.ok?"NO SNAPSHOT":("BTC "+(bp!=null?((bp>=0?"+":"")+Number(bp).toFixed(2)):"n/a")+" "+esc(sm.btc_lean||"")+" · "+(sm.coins_count||0)+" coins · "+(sm.age_sec!=null?age(sm.age_sec):"n/a"));}const h=hb[n.k]||{};info[n.k]={badge,side,last:last||(L?esc(L.topic||"")+" @ "+tm(L.at||L.created_at):""),age:h.age_s,health:h.health||"stale",status:h.status||"—",detail:h.detail||"",payload:p,topic:L?L.topic:null};if(n.k==="INTEL"){const sm=j.intel_summary||{};info[n.k].age=sm.age_sec;info[n.k].health=sm.health||"stale";info[n.k].status=sm.fresh?"LIVE":"STALE";info[n.k].detail="intel_snapshot.json · "+(sm.active_voters||0)+" of "+(sm.coins_count||0)+" coins voting (L"+(sm.long_voters||0)+"/S"+(sm.short_voters||0)+", |pressure| ≥ 0.25) · feeds BRAIN vote + ORACLE Polymarket veto";info[n.k].payload={btc_pressure:sm.btc_pressure,btc_lean:sm.btc_lean,btc_vote:sm.btc_vote,active_voters:sm.active_voters,coins:sm.coins_count,age_sec:sm.age_sec};}});return info;}
function swLinkPath(a,b){const P={
"HOUND>VAULT":"M232,108 C340,108 330,84 448,84",
"SHADOW>VAULT":"M232,212 C330,212 350,140 448,140",
"ECHO>VAULT":"M232,316 C320,316 360,150 448,150",
"PREDICT>BRAIN":"M232,420 C262,420 270,372 300,330 C322,298 370,312 436,312",
"VAULT>BRAIN":"M540,150 L540,208",
"VAULT>FLASH":"M470,112 C392,112 392,512 462,512",
"FLASH>BRAIN":"M504,474 L504,412",
"BRAIN>FLASH":"M576,412 L576,474",
"BRAIN>ALARM":"M636,282 C690,250 704,180 758,180",
"BRAIN>CASHOUT":"M636,342 C690,374 704,444 758,444",
"BRAIN>CHIEF":"M644,312 C760,312 850,312 970,312",
"ALARM>FLASH":"M850,218 C850,262 800,262 760,300 C720,340 780,470 720,540 C680,580 660,548 632,540",
"CASHOUT>FLASH":"M790,482 C790,540 720,590 632,540",
"INTEL>PREDICT":"M33,538 C4,538 4,428 33,428",
"INTEL>BRAIN":"M247,546 C330,546 380,470 380,420 C380,380 400,356 436,356"};
return P[a+">"+b]||("M"+swNode(a).x+","+swNode(a).y+" L"+swNode(b).x+","+swNode(b).y);}
function swBevel(x,y,w,h,c){const l=x-w/2,r=x+w/2,t=y-h/2,b=y+h/2;return l+c+","+t+" "+(r-c)+","+t+" "+r+","+(t+c)+" "+r+","+(b-c)+" "+(r-c)+","+b+" "+(l+c)+","+b+" "+l+","+(b-c)+" "+l+","+(t+c);}
function swHex(cx,cy,r){let p=[];for(let i=0;i<6;i++){const a=Math.PI/3*i;p.push((cx+r*Math.cos(a)).toFixed(1)+","+(cy+r*Math.sin(a)).toFixed(1));}return p.join(" ");}
function swBuild(){const host=$("swarmSvg");if(!host||SW_BUILT)return;let s='<svg id="swSvg2" viewBox="0 0 '+SW_W+" "+SW_H+'"><defs>';
s+='<pattern id="sw2Grid" width="28" height="28" patternUnits="userSpaceOnUse"><path d="M28 0H0V28" fill="none" stroke="rgba(0,240,255,0.055)" stroke-width="1"/></pattern>';
s+='<pattern id="sw2Dots" width="112" height="112" patternUnits="userSpaceOnUse"><circle cx="0" cy="0" r="1.3" fill="rgba(0,255,136,0.22)"/></pattern>';
s+='<radialGradient id="sw2Aura" cx="50%" cy="50%" r="50%"><stop offset="0%" stop-color="#c850ff" stop-opacity="0.20"/><stop offset="45%" stop-color="#00f0ff" stop-opacity="0.07"/><stop offset="100%" stop-color="#00f0ff" stop-opacity="0"/></radialGradient>';
s+='<radialGradient id="sw2Bg" cx="50%" cy="50%" r="75%"><stop offset="0%" stop-color="#06100f"/><stop offset="100%" stop-color="#020507"/></radialGradient>';
s+='<linearGradient id="sw2Core" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#0a1f1a"/><stop offset="55%" stop-color="#07131a"/><stop offset="100%" stop-color="#120a1e"/></linearGradient>';
s+='<linearGradient id="sw2Rim" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#00ff88"/><stop offset="50%" stop-color="#00f0ff"/><stop offset="100%" stop-color="#c850ff"/></linearGradient>';
s+='<linearGradient id="sw2Mod" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#0a1716"/><stop offset="100%" stop-color="#040a0c"/></linearGradient>';
s+='<linearGradient id="sw2Intel" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#041a1c"/><stop offset="100%" stop-color="#051014"/></linearGradient>';
s+='<filter id="sw2Glow" x="-40%" y="-40%" width="180%" height="180%"><feGaussianBlur stdDeviation="3" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>';
s+='<filter id="sw2Soft" x="-60%" y="-60%" width="220%" height="220%"><feGaussianBlur stdDeviation="2.2"/></filter>';
s+='</defs>';
s+='<rect width="'+SW_W+'" height="'+SW_H+'" fill="url(#sw2Bg)"/><rect width="'+SW_W+'" height="'+SW_H+'" fill="url(#sw2Grid)"/><rect width="'+SW_W+'" height="'+SW_H+'" fill="url(#sw2Dots)"/>';
s+='<circle cx="540" cy="312" r="250" fill="url(#sw2Aura)"/>';
const stages=[[140,"01","SCOUTS & INTEL","#00f0ff"],[540,"02","CONSENSUS CORE","#00ff88"],[850,"03","RISK & EXECUTION","#c850ff"],[1062,"04","COMMAND","#ff3b8d"]];
const bands=[[14,272],[370,712],[730,952],[962,1168]];
stages.forEach((g,ix)=>{const b=bands[ix];s+='<rect x="'+b[0]+'" y="46" width="'+(b[1]-b[0])+'" height="'+(SW_H-60)+'" rx="8" fill="'+g[3]+'" fill-opacity="0.018" stroke="'+g[3]+'" stroke-opacity="0.07"/>';s+='<text x="'+g[0]+'" y="30" text-anchor="middle" font-size="11.5" font-weight="800" letter-spacing="2.4" fill="'+g[3]+'" fill-opacity="0.92"><tspan fill-opacity="0.55">'+g[1]+' · </tspan>'+g[2]+'</text>';s+='<line x1="'+(g[0]-78)+'" y1="38" x2="'+(g[0]+78)+'" y2="38" stroke="'+g[3]+'" stroke-opacity="0.45" stroke-width="1"/>';});
s+='<g id="sw2Links">';
SW_LINKS.forEach((l,ix)=>{const d=swLinkPath(l[0],l[1]),id="sw2p"+ix;s+='<g class="sw2-lk" data-a="'+l[0]+'" data-b="'+l[1]+'"><path id="'+id+'" class="sw2-base" d="'+d+'" fill="none" stroke="#00f0ff" stroke-opacity="0.16" stroke-width="5" stroke-linecap="round"/><path class="sw2-flow" d="'+d+'" fill="none" stroke="#00f0ff" stroke-opacity="0.75" stroke-width="1.6" stroke-linecap="round"/>';[0,1].forEach(q=>{s+='<circle class="sw2-pk" r="'+(q?2.2:3.4)+'" fill="#00f0ff" filter="url(#sw2Glow)"><animateMotion dur="'+(q?"3.4s":"2.6s")+'" begin="-'+((ix*0.37)+(q?1.5:0)).toFixed(2)+'s" repeatCount="indefinite"><mpath href="#'+id+'"/></animateMotion></circle>';});s+="</g>";});
s+='</g><g id="sw2Nodes">';
SW_NODES.forEach(n=>{const x=n.x,y=n.y;s+='<g class="sw2-nd" data-k="'+n.k+'" style="cursor:pointer">';
if(n.k==="BRAIN"){
s+='<circle class="sw2-halo" cx="'+x+'" cy="'+y+'" r="100" fill="none" stroke="#c850ff" stroke-opacity="0.35" stroke-width="10" filter="url(#sw2Soft)"/>';
s+='<circle class="sw2-rot" cx="'+x+'" cy="'+y+'" r="96" fill="none" stroke="#00f0ff" stroke-opacity="0.55" stroke-width="1.2" stroke-dasharray="2 7"/>';
s+='<circle class="sw2-rot2" cx="'+x+'" cy="'+y+'" r="90" fill="none" stroke="#c850ff" stroke-opacity="0.5" stroke-width="1" stroke-dasharray="26 10 4 10"/>';
s+='<g class="sw2-sweep" opacity="0.35"><path d="M'+x+","+y+" L"+(x+86)+","+y+' A86,86 0 0,0 '+(x+86*Math.cos(-0.55)).toFixed(1)+","+(y+86*Math.sin(-0.55)).toFixed(1)+' Z" fill="#00ff88" fill-opacity="0.10"/></g>';
s+='<circle cx="'+x+'" cy="'+y+'" r="80" fill="none" stroke="rgba(255,255,255,0.06)" stroke-width="7"/>';
s+='<circle id="sw2arcL" class="sw2-arc" cx="'+x+'" cy="'+y+'" r="80" fill="none" stroke="#00ff88" stroke-width="7" transform="rotate(-90 '+x+" "+y+')" stroke-linecap="butt" filter="url(#sw2Glow)"/>';
s+='<circle id="sw2arcS" class="sw2-arc" cx="'+x+'" cy="'+y+'" r="80" fill="none" stroke="#ff3b8d" stroke-width="7" transform="rotate(-90 '+x+" "+y+')"/>';
s+='<circle id="sw2arcA" class="sw2-arc" cx="'+x+'" cy="'+y+'" r="80" fill="none" stroke="#5f8fa8" stroke-width="7" transform="rotate(-90 '+x+" "+y+')"/>';
s+='<polygon class="sw2-sel" points="'+swHex(x,y,70)+'" fill="none" stroke="#ffffff" stroke-opacity="0.85" stroke-width="1.6" stroke-dasharray="5 4"/>';
s+='<polygon class="sw2-body" points="'+swHex(x,y,64)+'" fill="url(#sw2Core)" stroke="url(#sw2Rim)" stroke-width="2.2" filter="url(#sw2Glow)"/>';
s+='<polygon points="'+swHex(x,y,56)+'" fill="none" stroke="rgba(0,240,255,0.22)" stroke-width="1"/>';
s+='<circle class="sw2-hbr" cx="'+(x+70)+'" cy="'+(y-58)+'" r="5" fill="none" stroke="#00ff88" stroke-width="1.4"/>';
s+='<circle class="sw2-hb" cx="'+(x+70)+'" cy="'+(y-58)+'" r="5" fill="none" stroke="#00ff88" stroke-width="1.2"/>';
s+='<circle class="sw2-hbd" cx="'+(x+70)+'" cy="'+(y-58)+'" r="3" fill="#00ff88"/>';
s+='<text x="'+x+'" y="'+(y-24)+'" text-anchor="middle" font-size="8.5" font-weight="800" letter-spacing="2.2" fill="#9b7fd0">DECISION CORE</text>';
s+='<text x="'+x+'" y="'+(y-2)+'" text-anchor="middle" font-size="20" font-weight="900" letter-spacing="3" fill="#ffffff" filter="url(#sw2Glow)">BRAIN</text>';
s+='<text class="sw2-badge" x="'+x+'" y="'+(y+17)+'" text-anchor="middle" font-size="10.5" font-weight="800" fill="#00f0ff"></text>';
s+='<text class="sw2-tally" x="'+x+'" y="'+(y+34)+'" text-anchor="middle" font-size="9.5" font-weight="700" fill="#9fc7b8"></text>';
s+='<text class="sw2-age" x="'+(x+70)+'" y="'+(y-69)+'" text-anchor="middle" font-size="8" font-weight="700" fill="#7aa696"></text>';
}else{const intel=n.k==="INTEL",w=intel?SW_IW:SW_NW,h=SW_NH,l=x-w/2,t=y-h/2;
s+='<polygon class="sw2-sel" points="'+swBevel(x,y,w+10,h+10,14)+'" fill="none" stroke="#ffffff" stroke-opacity="0.8" stroke-width="1.3" stroke-dasharray="5 4"/>';
s+='<polygon class="sw2-body" points="'+swBevel(x,y,w,h,11)+'" fill="'+(intel?"url(#sw2Intel)":"url(#sw2Mod)")+'" stroke="'+(intel?"#00f0ff":"rgba(0,255,136,0.32)")+'" stroke-width="'+(intel?1.8:1.2)+'"/>';
s+='<rect class="sw2-bar" x="'+(l+9)+'" y="'+(t+13)+'" width="3.5" height="'+(h-26)+'" rx="1.7" fill="#00f0ff"/>';
[[l+5,t+5,1,1],[l+w-5,t+5,-1,1],[l+5,t+h-5,1,-1],[l+w-5,t+h-5,-1,-1]].forEach(c=>{s+='<path d="M'+(c[0]+c[2]*7)+","+c[1]+" L"+c[0]+","+c[1]+" L"+c[0]+","+(c[1]+c[3]*7)+'" fill="none" stroke="'+(intel?"#5fffe0":"rgba(255,255,255,0.38)")+'" stroke-width="1.2"/>';});
s+='<text x="'+(l+20)+'" y="'+(t+25)+'" font-size="13.5" font-weight="900" letter-spacing="1.2" fill="#ffffff">'+n.label+'</text>';
s+='<text x="'+(l+20)+'" y="'+(t+39)+'" font-size="9" font-weight="600" fill="'+(intel?"#5fffe0":"#7aa696")+'">'+esc(n.role)+'</text>';
if(intel){s+='<text x="'+(l+w-40)+'" y="'+(t+17)+'" text-anchor="end" font-size="7.5" font-weight="800" letter-spacing="1.4" fill="#00f0ff" fill-opacity="0.8">TELEMETRY HUB</text>';}
const pw=w-34;s+='<rect class="sw2-pillbg" x="'+(l+20)+'" y="'+(t+48)+'" width="'+pw+'" height="19" rx="9.5" fill="rgba(0,240,255,0.07)" stroke="#00f0ff" stroke-opacity="0.5"/>';
s+='<text class="sw2-badge" x="'+(l+20+pw/2)+'" y="'+(t+61)+'" text-anchor="middle" font-size="'+(intel?9:9.5)+'" font-weight="800" fill="#00f0ff"></text>';
const hx=l+w-19,hy=t+18;s+='<circle class="sw2-hbr" cx="'+hx+'" cy="'+hy+'" r="5.5" fill="none" stroke="#00ff88" stroke-width="1.4"/>';
s+='<circle class="sw2-hb" cx="'+hx+'" cy="'+hy+'" r="5.5" fill="none" stroke="#00ff88" stroke-width="1.2"/>';
s+='<circle class="sw2-hbd" cx="'+hx+'" cy="'+hy+'" r="3" fill="#00ff88"/>';
s+='<text class="sw2-age" x="'+hx+'" y="'+(hy+19)+'" text-anchor="middle" font-size="8" font-weight="700" fill="#7aa696"></text>';
}
s+="</g>";});
s+="</g></svg>";host.innerHTML=s;host.__h=s;SW_BUILT=true;
host.addEventListener("mouseover",ev=>{const g=ev.target.closest(".sw2-nd");if(!g)return;const k=g.dataset.k;if(SW_HOV===k)return;SW_HOV=k;swShow(k,false);swFocus();});
host.addEventListener("mouseout",ev=>{const g=ev.target.closest(".sw2-nd");if(!g)return;const to=ev.relatedTarget&&ev.relatedTarget.closest?ev.relatedTarget.closest(".sw2-nd"):null;if(to===g)return;SW_HOV=null;swShow(SW_SEL||"BRAIN",false);swFocus();});
host.addEventListener("click",ev=>{const g=ev.target.closest(".sw2-nd");if(!g)return;const k=g.dataset.k;SW_SEL=(SW_SEL===k&&k!=="BRAIN")?null:k;swShow(SW_HOV||SW_SEL||"BRAIN",false);swFocus();});
}
function swSetArc(id,frac,off,total){const c=document.getElementById(id);if(!c)return;const C=2*Math.PI*80;if(total<=0){c.setAttribute("stroke-dasharray","0 "+C.toFixed(2));return;}const gap=frac>0&&frac<1?3:0,len=Math.max(0,frac*C-gap);c.setAttribute("stroke-dasharray",len.toFixed(2)+" "+(C-len).toFixed(2));c.setAttribute("stroke-dashoffset",(-(off*C+gap/2)).toFixed(2));}
function swLinkColor(l,info){const ia=info[l[0]]||{};if(l[0]==="INTEL")return ia.side?swVoteColor(ia.side):"#00f0ff";if(ia.side)return swVoteColor(ia.side);if(l[0]==="PREDICT")return "#c850ff";return "#00f0ff";}
function renderSwarm(j){const host=$("swarmSvg");if(!host)return;SW_DATA=j;swBuild();const svg=document.getElementById("swSvg2");if(!svg)return;const info=swInfo(j),sw=j.swarm||{},br=sw.brain||null;
SW_LINKS.forEach((l,ix)=>{const g=svg.querySelector('.sw2-lk[data-a="'+l[0]+'"][data-b="'+l[1]+'"]');if(!g)return;const col=swLinkColor(l,info),ia=info[l[0]]||{},active=!!ia.side||l[0]==="INTEL"||l[0]==="PREDICT";const base=g.querySelector(".sw2-base"),fl=g.querySelector(".sw2-flow");base.setAttribute("stroke",col);base.setAttribute("stroke-opacity",active?"0.22":"0.12");fl.setAttribute("stroke",col);fl.setAttribute("stroke-opacity",active?"0.9":"0.45");g.querySelectorAll(".sw2-pk").forEach((c,q)=>{c.setAttribute("fill",col);c.style.display=q&&!active?"none":"";});});
SW_NODES.forEach(n=>{const g=svg.querySelector('.sw2-nd[data-k="'+n.k+'"]'),i=info[n.k];if(!g||!i)return;const hc=swHealthColor(i.health),intel=n.k==="INTEL",vc=intel?(i.side?swVoteColor(i.side):"#5fffe0"):(i.side?swVoteColor(i.side):(n.k==="PREDICT"?"#c850ff":"#00f0ff"));
const bd=g.querySelector(".sw2-badge");if(bd){const t=swCut(i.badge,intel?32:22);if(bd.textContent!==t)bd.textContent=t;bd.setAttribute("fill",vc);}
const ag=g.querySelector(".sw2-age");if(ag){const t=i.age!=null?age(i.age):"—";if(ag.textContent!==t)ag.textContent=t;ag.setAttribute("fill",hc);}
g.querySelectorAll(".sw2-hbr,.sw2-hb").forEach(c=>c.setAttribute("stroke",hc));const hd=g.querySelector(".sw2-hbd");if(hd)hd.setAttribute("fill",hc);
const bar=g.querySelector(".sw2-bar");if(bar){bar.setAttribute("fill",vc);bar.style.filter="drop-shadow(0 0 4px "+vc+")";}
if(n.k!=="BRAIN"){const body=g.querySelector(".sw2-body");body.setAttribute("stroke",intel?"#00f0ff":(i.side?vc:"rgba(0,255,136,0.32)"));body.setAttribute("stroke-width",intel?1.8:(i.side?1.7:1.2));const pb=g.querySelector(".sw2-pillbg");if(pb){pb.setAttribute("stroke",vc);pb.setAttribute("fill",vc+"14");}}
else{const tl=g.querySelector(".sw2-tally");if(tl){const t=br?("L "+br.long+"  ·  S "+br.short+"  ·  A "+br.abstain):"NO VOTE TALLY";if(tl.textContent!==t)tl.textContent=t;}
const L=br?Number(br.long||0):0,S=br?Number(br.short||0):0,A=br?Number(br.abstain||0):0,T=L+S+A;swSetArc("sw2arcL",T?L/T:0,0,T);swSetArc("sw2arcS",T?S/T:0,T?L/T:0,T);swSetArc("sw2arcA",T?A/T:0,T?(L+S)/T:0,T);}
});
const sm=j.intel_summary||{};setHTML("swarmIntelTag",'INTEL snapshot <b class="'+(sm.fresh?"up":"dn")+'">'+(sm.age_sec!=null?age(sm.age_sec)+" old":"n/a")+'</b> · hover to trace · click to pin');
swShow(SW_HOV||SW_SEL||"BRAIN",false);swFocus();}
function swFocus(){const svg=document.getElementById("swSvg2");if(!svg)return;const f=SW_HOV||SW_SEL,nb=new Set(),lk=new Set();if(f){nb.add(f);SW_LINKS.forEach((l,ix)=>{if(l[0]===f||l[1]===f){lk.add(ix);nb.add(l[0]);nb.add(l[1]);}});}
svg.classList.toggle("focus",!!f);svg.querySelectorAll(".sw2-lk").forEach((g,ix)=>g.classList.toggle("hot",lk.has(ix)));svg.querySelectorAll(".sw2-nd").forEach(g=>{const k=g.dataset.k;g.classList.toggle("hot",k===f);g.classList.toggle("nbr",k!==f&&nb.has(k));g.classList.toggle("pin",k===SW_SEL);});}
function swChipVal(v){if(v===null||v===undefined)return "—";if(typeof v==="object")return JSON.stringify(v);if(typeof v==="number")return Math.abs(v)>=1000?v.toLocaleString("en-US",{maximumFractionDigits:2}):String(Math.round(v*1e6)/1e6);return String(v);}
function swValColor(v){const u=String(v).toUpperCase();if(u==="LONG"||u==="PASS")return "#00ff88";if(u==="SHORT"||u==="REJECT"||u==="BLOCK")return "#ff3b8d";return "#eafff6";}
function swShow(k,pin){if(pin)SW_SEL=k;const j=SW_DATA;if(!j)return;const info=swInfo(j),i=info[k],n=swNode(k);if(!i||!n)return;const sw=j.swarm||{},br=sw.brain||null,ld=sw.brain_last_decision||null;const hc=swHealthColor(i.health),vc=i.side?swVoteColor(i.side):(k==="PREDICT"?"#c850ff":"#00f0ff");const pinned=SW_SEL===k;
let h='<div class="sw-hud3">';
h+='<div class="sw-pn" style="--pc:'+vc+'"><div class="sw-pn-h"><span>◆ AGENT STATUS</span><em>'+(SW_HOV===k?"HOVER":(pinned?"PINNED":"DEFAULT"))+'</em></div>';
h+='<div class="sw-pn-id"><span class="sw-pn-name">'+n.label+'</span>'+(k==="INTEL"?'<span class="gb90-badge gb90-system">MARKET DATA</span>':gb90Badge({mode:j.ledger_mode||"PAPER"}))+'<span class="sw-pill" style="color:#9fd8ff;border-color:rgba(0,240,255,0.4);background:rgba(0,240,255,0.06)">'+esc(n.role)+'</span></div>';
h+='<div class="sw-kv"><span>'+(k==="INTEL"?"SNAPSHOT":"HEARTBEAT")+'</span><b><i class="sw-hbdot" style="background:'+hc+';color:'+hc+'"></i>'+(i.age!=null?age(i.age)+" ago":"none")+'</b></div>';
h+='<div class="sw-kv"><span>HEALTH</span><b style="color:'+hc+'">'+esc(String(i.health||"—").toUpperCase())+(i.status&&i.status!=="—"?' · <span style="color:#9fc7b8">'+esc(i.status)+"</span>":"")+'</b></div>';
h+='<div class="sw-kv"><span>STATE</span><b><span class="sw-pill" style="color:'+vc+';background:'+vc+'14">'+i.badge+'</span></b></div>';
if(i.last)h+='<div class="sw-kv"><span style="white-space:nowrap">LAST SIGNAL</span><b style="color:#9fc7b8">'+(function(t){t=swUnesc(i.last);const m=t.match(/\d\d:\d\d:\d\d/);return esc(m?m[0]:t.replace(/\s*UTC[+-]\d+\s*$/,""));})()+'</b></div>';
h+='</div>';
const p=i.payload||{},keys=Object.keys(p).slice(0,8);
h+='<div class="sw-pn" style="--pc:#00f0ff"><div class="sw-pn-h"><span>◆ LIVE PAYLOAD TELEMETRY</span><em>'+(i.topic?esc(i.topic):k)+'</em></div>';
h+=keys.length?'<div class="sw-chips">'+keys.map(x=>{const v=swChipVal(p[x]);return '<div class="sw-chip"><i>'+esc(x.replace(/_/g," "))+'</i><b style="color:'+swValColor(v)+'">'+esc(swCut(v,70))+'</b></div>';}).join("")+"</div>":'<div class="sw-detail">No payload recorded yet.</div>';
if(i.detail)h+='<div class="sw-detail"><span>detail:</span> '+esc(swCut(i.detail,220))+'</div>';
h+='</div>';
const L=br?Number(br.long||0):0,S=br?Number(br.short||0):0,A=br?Number(br.abstain||0):0,T=L+S+A;
h+='<div class="sw-pn" style="--pc:#c850ff"><div class="sw-pn-h"><span>◆ BRAIN CONSENSUS &amp; LAST DECISION</span><em>'+(br?esc(br.symbol||"")+" "+esc(br.side||""):"NO TALLY")+'</em></div>';
if(T){h+='<div class="sw-vbar"><i style="width:'+(L/T*100).toFixed(1)+'%;background:linear-gradient(90deg,#00c96c,#00ff88);box-shadow:0 0 10px #00ff88"></i><i style="width:'+(S/T*100).toFixed(1)+'%;background:linear-gradient(90deg,#ff3b8d,#c850ff);box-shadow:0 0 10px #ff3b8d"></i><i style="width:'+(A/T*100).toFixed(1)+'%;background:#3d6178"></i></div>';}
else{h+='<div class="sw-vbar"></div>';}
h+='<div class="sw-vleg"><span style="color:#00ff88">▲ LONG '+L+'</span><span style="color:#ff3b8d">▼ SHORT '+S+'</span><span style="color:#7fa6bd">● ABSTAIN '+A+'</span>'+(br&&br.votes?'<span style="color:#6fae9c;font-weight:600">'+Object.keys(br.votes).map(a=>esc(a)+'='+esc(br.votes[a])).join(" ")+"</span>":"")+"</div>";
h+='<div class="sw-last"><span style="color:#c850ff">tally:</span> '+(br?esc(swCut(br.reason,260)):'<span style="color:#6fae9c">no BRAIN vote tally in recent decisions</span>')+'</div>';
h+='<div class="sw-last"><span style="color:#00f0ff">last:</span> '+(ld?('<b style="color:#fff">'+esc(ld.symbol||"")+" "+esc(ld.action||"")+'</b> — '+esc(swCut(ld.reason,220))+' <span style="color:#5d8a7a">@ '+tm(ld.created_at)+"</span>"):"—")+'</div>';
h+='</div></div>';
setHTML("swarmHud",h);}
/* ===== GB-45 Poly Arena cyber HUD ===== */
function paC(v){return (v===null||v===undefined||!isFinite(Number(v)))?"—":Math.round(Number(v)*100)+"¢";}
function paRules(j){const A=j.poly_arena||{},R=A.rules||{},I=(A.intel&&A.intel.ok)?A.intel:{};let lo=R.band_min,hi=R.band_max;if(Array.isArray(I.band)&&I.band.length===2){lo=I.band[0];hi=I.band[1];}lo=(lo!=null&&isFinite(Number(lo)))?Number(lo):0.73;hi=(hi!=null&&isFinite(Number(hi)))?Number(hi):0.78;const hi15=(R.band_max_15m!=null&&isFinite(Number(R.band_max_15m)))?Number(R.band_max_15m):hi;return {lo,hi,hi15,hold:R.hold_to_expiry!=null?!!R.hold_to_expiry:!!((j.risk||{}).POLY_HOLD_TO_EXPIRY),cap:R.bet_cap!=null?Number(R.bet_cap):null,veto:I.clob_veto_threshold!=null?Number(I.clob_veto_threshold):(R.clob_veto_threshold!=null?Number(R.clob_veto_threshold):null)};}
function paStrip(j){const A=j.poly_arena||{},L=j.poly_live_ledger||{},S=gb90Filter==="LIVE"?{n:L.closed_count,wins:L.wins,losses:L.losses,realized:L.realized_pnl_usd}:(A.stats||{}),si=slotInfo(j),R=paRules(j),I=A.intel||{};const R15=(R.hi15!=null)?R.hi15:R.hi;const band=(R15<R.hi)?("15M "+Math.round(R.lo*100)+"¢–"+Math.round(R15*100)+"¢ · 1H/4H "+Math.round(R.lo*100)+"¢–"+Math.round(R.hi*100)+"¢ BAND"):(Math.round(R.lo*100)+"¢–"+Math.round(R.hi*100)+"¢ BAND");let slots="";for(let i=0;i<si.maxY;i++)slots+='<i class="'+(i<si.polyOpen?"on":"")+'"></i>';
 const n=Number(S.n||0),w=Number(S.wins||0),wr=n?(w/n*100):null,pnl=S.realized!=null?Number(S.realized):null;
 let h='<div class="pa-title"><i></i><span>[3] POLY ARENA // POLYMARKET 15M · 1H · 4H CRYPTO</span></div>';
 h+='<div class="pa-rules"><span class="pa-badge band">'+band+'</span>'+(R.hold?'<span class="pa-badge hold">◆ HOLD TO EXPIRY</span>':'')+'<span class="pa-badge fee">$0 MAKER FEE</span>'+(R.veto!=null?'<span class="pa-badge veto">CLOB VETO ON · ±'+R.veto.toFixed(2)+'</span>':'')+(R.cap!=null?'<span class="pa-badge cap">'+(R.cap*100).toFixed(2).replace(/0$/,"")+'% BET CAP</span>':'')+'</div>';
 h+='<div class="pa-summ"><span class="pa-badge slots">POLY SLOTS ('+si.polyOpen+'/'+si.maxY+') '+slots+'</span>'+(pnl!=null?'<span class="pa-badge pnl '+(pnl>=0?"pos":"neg")+'">'+(gb90Filter==="LIVE"?"LIVE":"PAPER")+' REALIZED '+sgn(pnl)+'</span>':'')+(wr!=null?'<span class="pa-badge wr">'+(gb90Filter==="LIVE"?"LIVE":"PAPER")+' WIN RATE '+wr.toFixed(1)+'% · '+w+'W/'+Number(S.losses||0)+'L</span>':'')+'<span class="pa-badge '+(I.ok&&!I.stale?"fee":"veto")+'">'+(I.ok?(I.stale?"INTEL STALE":"INTEL LIVE "+(I.age_sec!=null?Math.round(I.age_sec)+"s":"")):"INTEL OFFLINE")+'</span></div>';
 setHTML("paStrip",h);}
function paBets(j){const polys=(j.positions||[]).filter(p=>gb90Match(p)&&normS(p.sleeve)==="PREDICTION"),si=slotInfo(j),R=paRules(j);const band=Math.round(R.lo*100)+"–"+Math.round(R.hi*100)+"¢";
 if(polys.length){setHTML("paBets",hudBay("poly","OPEN BETS · POLYMARKET",polys,si.maxY,j,""));return;}
 let slots="";for(let i=0;i<si.maxY;i++)slots+='<i class="hud-slot"></i>';
 setHTML("paBets",'<div class="hud-bay bay-poly"><div class="hud-bay-head"><span class="hud-bay-title"><i></i>OPEN BETS · POLYMARKET BAY (0/'+si.maxY+')</span><span class="hud-bay-slots"><b>SLOTS</b>'+slots+'</span></div><div class="pa-standby"><span class="radar" style="width:26px;height:26px;border-radius:50%;border:1px solid currentColor;position:relative;display:inline-block"></span><span>STANDBY · 0/'+si.maxY+' POLY SLOTS USED — ORACLE SCANNING FOR '+band+(R.hold?" FAVORITES · ◆ HOLD TO EXPIRY":"")+'</span></div></div>');}
function paMarketCard(m,j,R,held){const lo=R.lo,hi=R.hi;const up=m.up_mid!=null?Number(m.up_mid):(m.yes_price!=null?Number(m.yes_price):0.5),dn=m.down_mid!=null?Number(m.down_mid):(1-up);
 const sides=m.sides||{};const upIn=sides.UP?!!sides.UP.in_band:(m.best_side==="UP"&&!!m.in_band),dnIn=sides.DOWN?!!sides.DOWN.in_band:(m.best_side==="DOWN"&&!!m.in_band);
 const veto=m.clob_veto_side?String(m.clob_veto_side).toUpperCase():null;const ost=String(m.oracle_status||m.status||"").toUpperCase();
 let cls="",st="",stc="scan";
 if(held){cls="held";st="◆ "+(typeof held==="string"?held+" ":"")+"BET OPEN";stc="held";}
 else if(veto){cls="veto";st="CLOB VETO · "+esc(veto);stc="veto";}
 else if(ost==="COOLDOWN"){st="COOLDOWN";stc="cool";}
 else if(upIn||dnIn||m.in_band){cls="inband";st="IN BAND · "+(upIn&&dnIn?"UP+DOWN":(dnIn?"DOWN":"UP"));stc="inband";}
 else if(ost==="READY"||ost==="EDGE"){cls="inband";st=esc(ost);stc="inband";}
 else {st="SCANNING"+(ost&&ost!=="WAITING"?" · "+esc(ost.replace("_"," ")):"");}
 const endTs=Number(m.window_end_ts||0);let left=endTs>0?(endTs-Date.now()/1000):(m.t_left_sec!=null?Number(m.t_left_sec):null);
 const cd=left==null?"—":(left>0?"⏳ "+hudClock(left):"⏳ SETTLING");
 const upP=hudClamp(up*100,0,100);
 const zL=(lo*100).toFixed(1),zW=((hi-lo)*100).toFixed(1),dL=((1-hi)*100).toFixed(1);
 const tf=String(m.tf||"").toUpperCase();
 const cp=m.clob_pressure!=null&&m.clob_valid!==false?Number(m.clob_pressure):null;
 const cpCol=cp==null?"#9fb3c8":(cp>=0.15?"#00ff9d":(cp<=-0.15?"#ff4f96":"#9fb3c8"));
 let h='<div class="pa-mk '+cls+'" title="'+esc(m.oracle_reason||m.reason||"")+'">';
 h+='<div class="pa-mk-top"><div class="pa-mk-id"><span class="pa-coin">'+esc(m.coin||String(m.market_id||"").split("-")[0])+'</span><span class="pa-tf'+(tf==="1H"?" h1":(tf==="4H"?" h4":""))+'">'+esc(tf||String(m.market_id||"").split("-")[1]||"")+'</span></div><span class="pa-cd">'+cd+'</span></div>';
 h+='<div class="pa-q" title="'+esc(m.question||"")+'">'+esc(String(m.question||m.slug||"").replace(/^.*-\s*/,""))+'</div>';
 h+='<div class="pa-split"><span class="pa-split-lab u">▲ UP '+paC(up)+'</span><span class="pa-split-lab d">DOWN '+paC(dn)+' ▼</span><div class="pa-bar"><div class="u" style="width:'+upP.toFixed(1)+'%"></div><div class="d" style="width:'+(100-upP).toFixed(1)+'%"></div>';
 h+='<i class="pa-zone'+(dnIn?" hit":"")+'" style="left:'+dL+'%;width:'+zW+'%" title="DOWN in '+Math.round(lo*100)+'–'+Math.round(hi*100)+'¢ band"></i><i class="pa-zone'+(upIn?" hit":"")+'" style="left:'+zL+'%;width:'+zW+'%" title="UP in '+Math.round(lo*100)+'–'+Math.round(hi*100)+'¢ band"></i></div>';
 h+='<div class="pa-scale"><span class="l">0¢</span><span style="left:'+(((1-hi)+(1-lo))/2*100).toFixed(1)+'%">▼BAND</span><span style="left:50%">50</span><span style="left:'+((lo+hi)/2*100).toFixed(1)+'%">▲BAND</span><span class="r">100¢</span></div></div>';
 h+='<div class="pa-mk-bot"><span class="pa-st '+stc+'">'+st+'</span><span class="pa-clob">CLOB <b style="color:'+cpCol+'">'+(cp==null?"n/a":((cp>=0?"+":"")+cp.toFixed(2))+" "+esc(m.clob_lean||""))+'</b></span></div>';
 const why=m.oracle_reason||m.reason||"";h+='<div class="pa-why" title="'+esc(why)+'">'+esc(why||"—")+'</div></div>';
 return h;}
function paRadar(j){const A=j.poly_arena||{},I=A.intel||{},R=paRules(j);let ms=Array.isArray(I.markets)?I.markets.slice():[];
 if(!ms.length){ms=((j.prediction||{}).markets||[]).map(m=>{const mm=String(m.market_id||"").split("-");return Object.assign({},m,{coin:mm[0],tf:mm[1],up_mid:m.yes_price,down_mid:m.no_price,oracle_status:m.status,oracle_reason:m.reason});});}
 const order={BTC:0,ETH:1,SOL:2,XRP:3},tfo={"15m":0,"1h":1,"4h":2};const tfr=m=>{const t=String(m.tf||"").toLowerCase();return tfo[t]??9;};ms.sort((a,b)=>(tfr(a)-tfr(b))||((order[a.coin]??9)-(order[b.coin]??9)));
 const held={};(j.positions||[]).filter(p=>gb90Match(p)&&normS(p.sleeve)==="PREDICTION").forEach(p=>{const mm=String(p.symbol||"").match(/^poly-([A-Za-z0-9]+)-(\d+[MHD])/i);if(mm){const hk=mm[1].toUpperCase()+"-"+mm[2].toLowerCase();held[hk]=held[hk]&&held[hk]!==gb90Mode(p)?"LIVE + PAPER":gb90Mode(p);}});
 const inb=ms.filter(m=>m.in_band||(m.sides&&((m.sides.UP||{}).in_band||(m.sides.DOWN||{}).in_band))).length;
 setText("paRadarMeta",ms.length+" MARKETS · "+inb+" IN "+Math.round(R.lo*100)+"–"+Math.round(R.hi*100)+"¢ BAND · "+Number(I.vetoed_count||0)+" CLOB VETO"+(I.total_clob_depth_usd!=null?" · CLOB DEPTH "+big(I.total_clob_depth_usd):""));
 if(!ms.length){setHTML("paRadar",'<div class="hud-empty" style="grid-column:1/-1"><span class="radar"></span><span>WAITING FOR NEXT ORACLE POLYMARKET SCAN…</span></div>');return;}
 setHTML("paRadar",ms.map(m=>paMarketCard(m,j,R,!!held[String(m.coin).toUpperCase()+"-"+String(m.tf).toLowerCase()])).join(""));}
function paExitKind(p){const r=String(p.exit_reason||"").toLowerCase();if(r.indexOf("settled")>=0)return "SETTLED";if(r.indexOf("take profit")>=0)return "TAKE PROFIT";if(r.indexOf("stop loss")>=0)return "STOP LOSS";return (r.split(/[:(]/)[0]||"CLOSED").toUpperCase().slice(0,18);}
function paExitTxt(p,kind){const x=p.exit_price!=null?Number(p.exit_price):(p.last_price!=null?Number(p.last_price):null);if(kind==="SETTLED"){if(x!=null&&x>=0.5)return '<span class="win-x">$1.00 WIN</span>';return '<span class="loss-x">$0.00 LOSS</span>';}return x==null?"—":cents(x)+" EARLY EXIT";}
function paLog(j){const A=j.poly_arena||{},S=A.stats||{},L=j.poly_live_ledger||{};let list=gb90List(j,"poly_closed");
 if(gb90Filter==="LIVE")setText("paLogMeta","LIVE · "+gb90Count(L.closed_count)+" CLOSED · FEES PAID "+usd(L.fees_usd));
 else setText("paLogMeta","PAPER · "+Number(S.n||0)+" CLOSED · "+Number(S.settled||0)+" HELD TO SETTLEMENT ("+Number(S.settled_wins||0)+" WON) · "+Number(S.taker_exits||0)+" OLD TAKER EXITS · FEES PAID "+usd(S.fees||0)+(Number(L.closed_count||0)>0?" | LIVE · "+L.closed_count+" CLOSED · FEES PAID "+usd(L.fees_usd):""));
 if(!list.length){setHTML("paLog",'<div class="empty">No closed '+(gb90Filter==="ALL"?"":gb90Filter+" ")+'Polymarket bets yet</div>');return;}
 let h='<table class="pa-log"><thead><tr><th>MODE</th><th>CLOSED (CST)</th><th>MARKET</th><th>SIDE</th><th>ENTRY</th><th>EXIT</th><th>EXIT TYPE</th><th>SIZE</th><th>FEE</th><th>P&amp;L</th></tr></thead><tbody>';
 h+=list.slice(0,10).map(p=>{const pnl=Number(p.pnl_usd!=null?p.pnl_usd:p.realized_usd||0),win=pnl>0,fee=Number(p.fees_usd||0),sd=sideDisplay(p),kind=paExitKind(p);const ts=String(p.closed_at||"");const dm=ts.match(/(\d\d-\d\d)[ T](\d\d:\d\d:\d\d)/);
  return '<tr data-mode="'+gb90Mode(p)+'" class="'+(win?"win":"loss")+'"><td>'+gb90Badge(p)+'</td><td>'+(dm?(dm[1]+" "+dm[2]):esc(ts))+'</td><td class="mkt" title="'+esc(p.question||"")+'">'+esc(p.symbol)+'</td><td><span class="sd '+(sd.cls==="short"?"dn":"up")+'">'+(sd.cls==="short"?"▼ ":"▲ ")+esc(sd.label)+'</span></td><td style="color:#ffd24a">'+cents(p.entry_price)+'</td><td>'+paExitTxt(p,kind)+'</td><td class="xt">'+esc(kind)+'</td><td>'+usd(p.size_usd)+'</td><td class="'+(fee>0?"feeT":"fee0")+'">'+(fee>0?("$"+fee.toFixed(2)+" TAKER"):"$0 MAKER")+'</td><td class="pnl '+(win?"up":"dn")+'">'+sgn(pnl)+'</td></tr>';}).join("");
 setHTML("paLog",h+"</tbody></table>");}
function renderPoly(j){if(!$("paStrip"))return;gb90RenderPoly(j);paStrip(j);paBets(j);paRadar(j);paLog(j);}

/* ---- GB-51 sidebar feeds: Kill & Trade Feed + Live Dispatches ---- */
function g51hm(s){const m=String(s||"").match(/(\d\d:\d\d)(:\d\d)?/);return m?m[1]+" CST":"—";}
function g51hms(s){const m=String(s||"").match(/\d\d:\d\d:\d\d/);return m?m[0]:"—";}
function g51day(s){return String(s||"").slice(0,10);}
function g51set(host,h){if(!host)return;setElHTML(host,h);}
function g51sym(p){const s=String((p&&p.symbol)||"").trim();let m=s.match(/^poly-([A-Za-z0-9]+)-(\d+[mMhH])-(UP|DOWN)$/i);if(m)return esc(m[1].toUpperCase())+' <small>'+esc(m[2].toUpperCase())+' · '+esc(m[3].toUpperCase())+'</small>';m=s.match(/^(hip4-\d+)\s*\[(\w+)\]$/i);if(m)return esc(m[1].toUpperCase())+' <small>'+esc(m[2].toUpperCase())+'</small>';return esc(s);}
function g51xr(p){const r=String(p.exit_reason||"").trim(),rl=r.toLowerCase();let m;
 if((m=r.match(/settled\s*->\s*\$?([01](?:\.\d+)?)/i)))return "SETTLED $"+Number(m[1]).toFixed(2);
 if(/manual/.test(rl))return "MANUAL";
 if(/kill switch/.test(rl))return "KILL";
 if(/flatten|\bflat\b/.test(rl))return "FLAT";
 if(/trail/.test(rl))return "TRAIL";
 if(/take profit|\btp\b|partial tp/.test(rl))return "TP";
 if(/stop/.test(rl))return "STOP";
 if(/funding/.test(rl))return "FUNDING";
 if(/blind/.test(rl))return "BLIND";
 if(/near resolution/.test(rl))return "NEAR RES";
 if(/retired/.test(rl))return "RETIRED";
 if(/settle/.test(rl))return "SETTLED";
 if(!r)return "CLOSED";
 return r.split(/[:(]/)[0].trim().toUpperCase().slice(0,14)||"CLOSED";}
function g51pnl(p){return Number(p.pnl_usd!=null?p.pnl_usd:p.realized_usd||0);}
function renderKillFeed(j){const host=$("killFeed");if(!host)return;if(panelDataUnchanged("closed",[gb90Filter,ui.kf,gb90List(j,"closed_positions"),j.poly_live_ledger?j.poly_live_ledger.realized_pnl_usd:null,j.closed_positions||[],j.closed_stats||null,j.today||null,((j.gb50||{}).scorecard)||null,j.counts||null]))return;const list=gb90List(j,"closed_positions"),filtered=list.filter(p=>{const s=normS(p.sleeve),pnl=g51pnl(p);if(ui.kf==="PERPS")return s==="PERPS";if(ui.kf==="POLY")return s==="PREDICTION";if(ui.kf==="WINS")return pnl>=0;if(ui.kf==="LOSSES")return pnl<0;return true;});setText("kfCount",filtered.length);
 const V=((((j.gb50||{}).scorecard||{}).views||{}).active)||{},cs=j.closed_stats||{},today=String(j.today||"");
 const tn=V.today_n!=null?Number(V.today_n):Number(cs.today_n||0),tw=V.today_wins!=null?Number(V.today_wins):Number(cs.today_wins||0),tl=V.today_losses!=null?Number(V.today_losses):(tn-tw);
 const tp=V.today_pnl_usd!=null?Number(V.today_pnl_usd):null;
 let fw=0,fl=0,fn=0;filtered.forEach(p=>{const v=g51pnl(p);fn+=v;if(v>=0)fw++;else fl++;});
  const sum=$("kf51Sum");
  if(sum){
   const L=j.poly_live_ledger||{};
   const groups=gb90Filter==="ALL"?["PAPER","LIVE"].filter(m=>m==="PAPER"||filtered.some(p=>gb90Mode(p)==="LIVE")||Number(j.live_positions_total||0)>0):[gb90Filter];
   let sh="";
   if(gb90Filter!=="LIVE"){
    sh+='<div class="g51-kpi '+(tp==null?"":(tp>0?"k-ok":(tp<0?"k-bad":"")))+'" title="PAPER only, all sleeves, closed today ('+esc(today)+')"><span>PAPER Today Net</span><b class="'+(tp==null?"":(tp>0?"up":(tp<0?"neg":"")))+'">'+(tp==null?"—":g50money(tp,true))+'</b></div><div class="g51-kpi" title="PAPER closed today: wins / losses"><span>PAPER Today W / L</span><b><span class="w">'+tw+'W</span> <i>/</i> <span class="l">'+tl+'L</span></b></div>';
   }else{
    sh+='<div class="g51-kpi" title="Polymarket LIVE realized P&amp;L"><span>LIVE Realized</span><b>'+sgn(L.realized_pnl_usd)+'</b></div><div class="g51-kpi"><span>LIVE W / L</span><b>'+gb90Count(L.wins)+'W / '+gb90Count(L.losses)+'L</b></div>';
   }
   groups.forEach(m=>{
    const rowsM=filtered.filter(p=>gb90Mode(p)===m);
    let v=0,w=0;rowsM.forEach(p=>{const q=g51pnl(p);v+=q;if(q>=0)w++;});
    sh+='<div class="g51-kpi '+(v>0?"k-ok":(v<0?"k-bad":""))+'" title="'+m+' net realized of the '+rowsM.length+' rows shown ('+w+'W / '+(rowsM.length-w)+'L)"><span>'+m+' Shown '+esc(ui.kf)+' · '+rowsM.length+'</span><b class="'+(v>0?"up":(v<0?"neg":""))+'">'+(rowsM.length?g50money(v,true):"—")+'</b></div>';
   });
   setHTML(sum,sh);
  }
 if(!filtered.length){g51set(host,'<div class="empty">No closed trades match filter '+esc(ui.kf)+"</div>");return;}
 g51set(host,filtered.slice(0,40).map(p=>{const pnl=g51pnl(p),win=pnl>=0,fee=Number(p.fees_usd||0),size=Number(p.size_usd||0),ret=size>0?pnl/size*100:null,sd=sideDisplay(p),xr=g51xr(p),poly=normS(p.sleeve)==="PREDICTION";
  const d=g51day(p.closed_at),tmTxt=(d&&today&&d!==today?d.slice(5)+" ":"")+g51hm(p.closed_at||p.opened_at);
  const tip="#"+p.id+" "+String(p.symbol||"")+(p.question?" · "+p.question:"")+" · "+String(p.exit_reason||"closed")+(fee>0?" · fee "+usd(fee):"");
  return '<div class="g51-card '+(win?"win":"loss")+'" data-mode="'+gb90Mode(p)+'" title="'+esc(tip)+'"><div class="g51-top"><div class="g51-l">'+gb90Badge(p)+sleeve(p.sleeve)+'<span class="side-chip side-'+esc(sd.cls)+'" style="font-size:8.5px;padding:1px 4px">'+esc(sd.label)+'</span><span class="g51-sym">'+g51sym(p)+'</span></div><div class="g51-r"><span class="g51-pnl '+(win?"up":"dn")+'">'+sgn(pnl)+'</span><span class="g51-ret '+(win?"up":"dn")+'">'+(ret==null?"":((ret>0?"+":(ret<0?"-":""))+Math.abs(ret).toFixed(poly?1:2)+"%"))+'</span></div></div>'
   +'<div class="g51-bot"><span class="g51-tele"><b>'+px(p.entry_price)+'</b> → <b>'+px(p.last_price)+'</b> · '+usd(size)+(fee>0?' · fee '+usd(fee):"")+'</span><span class="g51-meta"><span class="g51-xr '+(win?"win":"loss")+'">'+esc(xr)+'</span><span class="g51-tm">'+esc(tmTxt)+'</span></span></div></div>';}).join(""));}
function g51cls(k){k=String(k||"").toUpperCase();
 if(/^(TRADE|LONG|BUY|LIMIT_FILL|WIN|FILLED|OPEN_FILL)$/.test(k))return "c-grn";
 if(/^(SHORT|SELL|BLOCK|REJECT|KILL|KILL_MARKET_CLOSE|FLAT|FLAT_MARKET_CLOSE|PREDICT_ERROR|WEEKLY_LIMIT|ENTRIES_PAUSED|MODE_CHANGE_BLOCKED)$/.test(k))return "c-mag";
 if(/^(SCAN|STOP_TIGHTEN|EXIT|ORDER|START|ENTRIES_RESUMED|MORNING_REPORT|MARKET_MODE|DAY_ROLLOVER)$/.test(k))return "c-cyn";
 if(/^(SKIP|CANCEL|CANCELLED|CANCELED)$/.test(k))return "c-vio";
 if(/^(RESTART|RESTART_AFTER_CRASH|PAPER_WEEKLY_RESET|PAPER_FAUCET|SCORECARD_BASELINE|EQUITY_RECONCILED)$/.test(k))return "c-amb";
 return "c-dim";}
function g51msg(txt){let s=String(txt||"").replace(/\s+/g," ").trim();s=s.replace(/\b\d{18,}\b/g,"#…");
 const m=s.match(/^(Polymarket 15m\/1h(?:\/4h)? crypto: .*?)\s*\|\s*best:\s*(.*?)(?:\s*\|\s*(.*))?$/);
 if(m){let h=esc(m[1])+'<br><span class="q">best:</span> '+esc(m[2]);if(m[3]){const n=m[3].split(";").filter(x=>x.trim()).length;h+=' <span class="q">· '+n+' other markets listed</span>';}return h;}
 const m2=s.match(/^(Polymarket[^|]*?scanned[^|]*?)\s*\|\s*(.+)$/);if(m2&&/;/.test(m2[2])){const n=m2[2].split(";").filter(x=>x.trim()).length;return esc(m2[1])+' <span class="q">· '+n+' markets listed</span>';}
 return esc(s);}
function g51symTxt(sym){const s=String(sym||"").trim();if(!s||s.toUpperCase()==="SCAN")return "";return g51sym({symbol:s});}
function renderDispatches(j){const host=$("dispFeed");if(!host)return;const ds=j.decisions||[],evs=j.events||[],ords=(j.orders_recent&&j.orders_recent.length)?j.orders_recent:(j.orders||[]),openN=(j.orders||[]).length;
 const hd=$("disp51Hd");if(hd){let pill="";if(ui.dt==="dec")pill='<span class="g49-pill" title="Latest BRAIN decisions (newest first)">'+ds.length+' BRAIN</span>';else if(ui.dt==="evt")pill='<span class="g49-pill" title="Latest system events (newest first)">'+evs.length+' EVENTS</span>';else pill='<span class="g49-pill '+(openN?"warn":"")+'" title="Latest limit orders of any status · '+openN+' currently open">'+ords.length+' ORDERS · '+openN+' OPEN</span>';setHTML(hd,pill);}
 const card=(cls,left,right,body)=>'<div class="g51-card '+cls+'"><div class="g51-top"><div class="g51-l">'+left+'</div><span class="g51-tm" style="white-space:nowrap">'+right+'</span></div>'+(body?'<div class="g51-msg">'+body+"</div>":"")+"</div>";
 const tstamp=(s,today)=>{const d=g51day(s);return esc((d&&today&&d!==today?d.slice(5)+" ":"")+g51hms(s));};
 const today=String(j.today||"");
 if(ui.dt==="trades"){
  const tr=gb90List(j,"trades");
  if(hd)setHTML(hd,'<span class="g49-pill">'+tr.length+' TRADES</span>');
  if(!tr.length){g51set(host,'<div class="empty">No '+(gb90Filter==="ALL"?"":gb90Filter+" ")+'recent trades</div>');return;}
  g51set(host,tr.map(t=>card(g51cls(t.kind),gb90Badge(t)+sleeve(t.sleeve)+'<span class="g51-sym">'+g51sym(t)+'</span>',tstamp(t.created_at,today),'<b>'+esc(t.side||"")+'</b> '+usd(t.size_usd)+' @ '+px(t.price)+' · fee '+usd(t.fee_usd||0))).join(""));}
 else if(ui.dt==="dec"){if(!ds.length){g51set(host,'<div class="empty">No '+(gb90Filter==="ALL"?"":gb90Filter+" ")+'BRAIN decisions yet</div>');return;}
  g51set(host,ds.filter(gb90Match).slice(0,40).map(d=>{const act=String(d.action||"INFO").toUpperCase(),sy=g51symTxt(d.symbol);return card(g51cls(act),gb90RowBadge(d)+'<span class="g51-ab '+g51cls(act)+'">'+esc(act)+"</span>"+sleeve(d.sleeve)+(sy?'<span class="g51-sym">'+sy+"</span>":""),tstamp(d.created_at,today),g51msg(d.reason));}).join(""));}
 else if(ui.dt==="evt"){if(!evs.length){g51set(host,'<div class="empty">No '+(gb90Filter==="ALL"?"":gb90Filter+" ")+'system events</div>');return;}
  g51set(host,evs.filter(gb90Match).slice(0,40).map(e=>{const k=String(e.kind||"EVENT").toUpperCase();return card(g51cls(k),gb90RowBadge(e)+'<span class="g51-ab '+g51cls(k)+'">'+esc(k)+"</span>",tstamp(e.created_at,today),g51msg(e.detail));}).join(""));}
 else{const shownOrds=ords.filter(gb90Match);if(!shownOrds.length){g51set(host,'<div class="empty">No '+(gb90Filter==="ALL"?"":gb90Filter+" ")+'orders yet</div>');return;}
  g51set(host,shownOrds.slice(0,30).map(o=>{const st=String(o.status||"ORD").toUpperCase(),sd=sideDisplay(o),lp=o.limit_price!=null?o.limit_price:o.price,sy=g51symTxt(o.symbol);const when=o.updated_at||o.created_at;const upd=(o.updated_at&&o.created_at&&o.updated_at!==o.created_at)?' · updated '+esc(g51hms(o.updated_at)):"";
   return card(g51cls(st),gb90Badge(o)+'<span class="g51-ab '+g51cls(st)+'">'+esc(st)+"</span>"+sleeve(o.sleeve)+(sy?'<span class="g51-sym">'+sy+"</span>":"")+'<span class="side-chip side-'+esc(sd.cls)+'" style="font-size:8.5px;padding:1px 4px">'+esc(sd.label)+"</span>",tstamp(o.created_at,today),'<b>'+usd(o.size_usd)+"</b> @ <b>"+px(lp)+"</b>"+upd+(o.note?" "+esc(o.note):""));}).join(""));}}
function arcSvg(pct,valTxt,col){const p=Math.max(0,Math.min(100,Number(pct)||0)),r=34,c=2*Math.PI*r,off=c*(1-p/100);return '<svg width="86" height="86" viewBox="0 0 86 86"><circle cx="43" cy="43" r="'+r+'" fill="none" stroke="rgba(255,255,255,0.08)" stroke-width="7"/><circle cx="43" cy="43" r="'+r+'" fill="none" stroke="'+col+'" stroke-width="7" stroke-linecap="round" stroke-dasharray="'+c.toFixed(1)+'" stroke-dashoffset="'+off.toFixed(1)+'" transform="rotate(-90 43 43)" style="filter:drop-shadow(0 0 6px '+col+')"/><text x="43" y="47" text-anchor="middle" fill="#fff" font-family="monospace" font-size="14" font-weight="800">'+esc(valTxt)+"</text></svg>";}
function scPick(j){if(ui.sc==="all")return j.scorecard_all||j.scorecard||{};if(ui.sc==="reset")return j.scorecard_since_reset||j.scorecard||{};return j.scorecard||{};}
function setScView(v){ui.sc=v;saveUI();if(LAST)renderDeck(gb90View(LAST));}
function g50money(v,sign){if(v==null||isNaN(Number(v)))return "—";const n=Number(v);const s=sign?(n>0?"+$":(n<0?"-$":"$")):(n<0?"-$":"$");return s+Math.abs(n).toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:2});}
function g50pf(v){return v==null?"—":(v==="inf"?"∞":Number(v).toFixed(2));}
function g50pct(v){return v==null||isNaN(Number(v))?"—":Number(v).toFixed(1)+"%";}
function g50tm(s){s=String(s||"");return s.length>=16?(s.slice(5,10)+" "+s.slice(11,16)):s;}
function g50dur(sec){sec=Math.max(0,Math.round(Number(sec)||0));const h=Math.floor(sec/3600),m=Math.floor((sec%3600)/60);if(h>0)return h+"h "+String(m).padStart(2,"0")+"m";if(m>0)return m+"m";return sec+"s";}
function g50cls(p){p=Number(p||0);return p>0?"g50-pos":(p<0?"g50-neg":"");}
function renderScorecard(j){if(panelDataUnchanged("scorecard",[ui.sc,(j.gb50||{}).scorecard||null,(j.gb50||{}).error||null]))return;const btn=(v,l)=>'<button class="chip '+(ui.sc===v?"on":"")+'" onclick="setScView(\''+v+'\')">'+l+"</button>";setHTML("scViewBtns",btn("active","Active")+btn("reset","Since Reset")+btn("all","All"));
 const G=(j.gb50||{}).scorecard;const vk=ui.sc==="all"?"all":(ui.sc==="reset"?"since_reset":"active");
 const V=G&&G.views?G.views[vk]:null;
 if(!V){setHTML("sc50Hd","");setHTML("sc50",'<div class="muted mono" style="font-size:11px">Scorecard unavailable'+(j.gb50&&j.gb50.error?(" ("+esc(j.gb50.error)+")"):"")+"</div>");return;}
 const vlab={active:"ACTIVE STRATEGY",since_reset:"SINCE RESET",all:"ALL HISTORY"}[vk];
 const tp=Number(V.today_pnl_usd||0);
 setHTML("sc50Hd",'<span class="g49-pill '+(Number(V.win_rate_pct||0)>=50?"ok":"warn")+'" title="'+esc(vlab)+' · wins / closed">WIN '+g50pct(V.win_rate_pct)+'</span><span class="g49-pill '+(tp>0?"ok":(tp<0?"bad":""))+'" title="Closed today ('+esc(G.today||"")+') in this view: '+(V.today_wins||0)+'W / '+(V.today_losses||0)+'L">TODAY '+g50money(tp,true)+"</span>");
 const pnl=Number(V.realized_pnl_usd||0),pf=V.profit_factor,pfNum=(pf==null||pf==="inf")?null:Number(pf);
 let h='<div class="g50"><div class="g49-kpis">';
 h+='<div class="g49-kpi '+(Number(V.win_rate_pct||0)>=50?"k-ok":"k-amb")+'"><span>Win Rate</span><b class="'+(Number(V.win_rate_pct||0)>=50?"up":"amb")+'">'+g50pct(V.win_rate_pct)+'</b></div>';
 h+='<div class="g49-kpi '+(pnl>=0?"k-ok":"k-bad")+'"><span>Realized P&amp;L</span><b class="small '+(pnl>=0?"up":"neg")+'">'+g50money(pnl,true)+"</b></div>";
 h+='<div class="g49-kpi '+(pf==="inf"||(pfNum!=null&&pfNum>=1)?"k-ok":"k-bad")+'"><span>Profit Factor</span><b class="'+(pf==="inf"||(pfNum!=null&&pfNum>=1)?"up":"neg")+'">'+g50pf(pf)+"</b></div>";
 h+='<div class="g49-kpi '+(tp>=0?"k-ok":"k-bad")+'"><span>Today W/L</span><b>'+(V.today_wins||0)+'<i style="font-style:normal;color:var(--mut);font-size:12px"> / '+(V.today_losses||0)+'</i> <i class="'+g50cls(tp)+'" style="font-style:normal;font-size:10px">'+g50money(tp,true)+"</i></b></div></div>";
 h+='<div class="g49-sec"><span class="t">Sleeve Performance</span><span class="s">'+esc(vlab)+(vk==="since_reset"&&V.baseline_at?(" · from "+esc(g50tm(V.baseline_at))):"")+' · bar = win rate</span></div><div class="g50-sl">';
 const rows=(V.sleeves||[]).concat([{sleeve:"TOTAL",label:"TOTAL",closed:V.total,wins:V.wins,losses:V.losses,win_rate_pct:V.win_rate_pct,realized_pnl_usd:V.realized_pnl_usd,profit_factor:V.profit_factor}]);
 rows.forEach(s=>{const k=s.sleeve==="TOTAL"?"tot":(s.sleeve==="PREDICTION"?"poly":(s.sleeve==="MEMES"?"memes":"perps"));const wr=s.win_rate_pct==null?0:Math.max(0,Math.min(100,Number(s.win_rate_pct)));const sp=Number(s.realized_pnl_usd||0);
  h+='<div class="g50-srow"><div class="g50-stop"><span class="l"><span class="g49-nm '+(k==="poly"?"poly":"perps")+'"'+(k==="tot"?' style="color:#e3c2ff"':"")+'>'+esc(s.label)+'</span><span class="g49-pill">'+(s.closed||0)+' CLOSED</span></span><span class="r"><span><i>W/L</i> <b>'+(s.wins||0)+"/"+(s.losses||0)+'</b></span><span><i>PF</i> '+g50pf(s.profit_factor)+'</span><span class="'+g50cls(sp)+'"><i>P&amp;L</i> '+g50money(sp,true)+"</span></span></div>";
  h+='<div class="g50-track"><div class="g50-fill '+k+'" style="width:'+wr.toFixed(1)+'%"></div><div class="g50-mid" title="50%"></div></div>';
  h+='<div class="g50-ssub"><span>win rate <b>'+g50pct(s.win_rate_pct)+"</b></span><span>"+(s.open!=null?("<i>open</i> <b>"+esc(s.open)+"</b>"):"")+"</span></div></div>";
 });
 h+="</div>";
 const bt=V.best_trade,wt=V.worst_trade;const sym=t=>t?esc(String(t.symbol||"").replace(/^poly-/,""))+" #"+esc(t.id):"";
 h+='<div class="g49-sec"><span class="t">Edge Stats</span><span class="s">per closed trade · net of fees</span></div><div class="g50-edge">';
 h+='<div class="g50-e"><span>Avg Win</span><b class="g50-pos">'+g50money(V.avg_win_usd,true)+"</b><small>"+(V.wins||0)+" wins</small></div>";
 h+='<div class="g50-e"><span>Avg Loss</span><b class="g50-neg">'+g50money(V.avg_loss_usd,true)+"</b><small>"+(V.losses||0)+" losses</small></div>";
 h+='<div class="g50-e" title="'+(bt?esc(bt.closed_at||""):"")+'"><span>Best</span><b class="'+g50cls(bt?bt.pnl_usd:0)+'">'+(bt?g50money(bt.pnl_usd,true):"—")+"</b><small>"+sym(bt)+"</small></div>";
 h+='<div class="g50-e" title="'+(wt?esc(wt.closed_at||""):"")+'"><span>Worst</span><b class="'+g50cls(wt?wt.pnl_usd:0)+'">'+(wt?g50money(wt.pnl_usd,true):"—")+"</b><small>"+sym(wt)+"</small></div></div>";
 const cs=V.coins||[];
 if(cs.length){h+='<div class="g49-sec"><span class="t">By Coin · Biggest Movers</span><span class="s">closed · win rate · net P&amp;L</span></div><div class="g50-coins">';
  cs.forEach(c=>{const p=Number(c.net_pnl||0);h+='<div class="g50-coin"><span class="s">'+esc(String(c.symbol||"").replace(/^poly-/,""))+'<small>'+(c.closed||0)+" closed · "+(c.win_rate_pct==null?"—":Math.round(Number(c.win_rate_pct))+"%")+' win</small></span><span class="v '+g50cls(p)+'">'+g50money(p,true)+"</span></div>";});
  h+="</div>";}
 h+='<div class="g49-foot"><b>'+esc(vlab)+"</b> · "+(V.total||0)+" closed · "+(V.wins||0)+"W / "+(V.losses||0)+"L · fees "+g50money(V.fees_usd)+(vk==="active"?" · excludes retired Polymarket &amp; kill-drill closes":"")+"</div></div>";
 setHTML("sc50",h);
}
function renderHb50(j){if(panelDataUnchanged("heartbeats",(j.gb50||{}).heartbeats||null))return;const H=(j.gb50||{}).heartbeats;
 if(!H){setHTML("hb50Hd","");const hu=$("hb50");if(hu)hu.__gb81slots=false;setHTML("hb50",'<div class="muted mono" style="font-size:11px">Heartbeats unavailable</div>');return;}
 const tot=Number(H.agents_total||0),fr=Number(H.agents_fresh||0),allOk=tot>0&&fr===tot;const cds=H.active_cooldowns||[];
 setHTML("hb50Hd",'<span class="g49-pill '+(allOk?"ok":(fr===0?"bad":"warn"))+'">'+fr+"/"+tot+(allOk?" ONLINE":" FRESH")+'</span><span class="g49-pill '+(cds.length?"warn":"ok")+'" title="Active cooldowns (Perps directional + Polymarket 1h per-coin loss) · recorded loss-memory lessons">'+cds.length+(cds.length?" ACTIVE":" COOLDOWNS")+" · "+(H.lessons_total||0)+" LESSONS</span>");
 let hCd='',hLs='';
 let hTop='<div class="g49-sec"><span class="t">Agent Heartbeat Matrix</span><span class="s">green ≤'+esc(H.fresh_seconds)+'s · amber ≤'+esc(H.stale_seconds)+'s · red older</span></div><div class="g50-hb">';
 (H.agents||[]).forEach(a=>{const hl=a.health||"unknown";const note=[a.status||"",a.note||""].filter(Boolean).join(" · ");
  hTop+='<div class="g50-ag '+esc(hl)+'" title="'+esc(a.last_beat||"no beat")+(a.loop_count!=null?(" · loop #"+esc(a.loop_count)):"")+'"><i class="g50-dot '+esc(hl)+'"></i><span class="n"><b>'+esc(a.label||a.name)+'</b><small>'+esc(note||hl.toUpperCase())+'</small></span><span class="a">'+age(a.age_sec)+"</span></div>";});
 hTop+="</div>";
 const ism=j.intel_summary||{};
 hCd+='<div class="g49-sec"><span class="t">Cooldowns &amp; Loss Memory</span><span class="s">intel feed '+(ism.age_sec!=null?age(ism.age_sec)+" old":"—")+" · "+(H.lessons_today||0)+" lessons today</span></div>";
 if(cds.length){hCd+='<div class="g50-list">';cds.forEach(c=>{const poly=String(c.sleeve||"").toUpperCase()==="POLY";
  if(poly){hCd+='<div class="g50-cd poly" title="'+esc(c.reason||"")+'"><span class="g50-slv POLY">POLY</span>'+gb90Badge(c)+'<span class="m"><b>'+esc(c.symbol)+'</b> <span class="dim">1H LOSS COOLDOWN</span><small>after '+esc(String(c.market||"").replace(/^poly-/,""))+" #"+esc(c.id)+" · "+g50money(c.pnl_usd,true)+" · since "+esc(g50tm(c.closed_at||c.created_at))+'</small></span><span class="t">'+g50dur(c.remaining_sec)+' left<small>until '+esc(String(c.expires_at||"").slice(11,16))+" CST</small></span></div>";}
  else{hCd+='<div class="g50-cd" title="'+esc(c.lesson||"")+'"><span class="g50-slv PERPS">PERPS</span>'+gb90Badge(c)+'<span class="m"><b>'+esc(c.symbol)+'</b> <span class="g50-side '+esc(c.side)+'">'+esc(c.side)+'</span> <span class="dim">lesson #'+esc(c.id)+'</span><small title="'+esc(c.lesson||"")+'">'+esc(c.hours)+'h cooldown · since '+esc(g50tm(c.created_at))+'</small></span><span class="t">'+g50dur(c.remaining_sec)+' left<small>until '+esc(String(c.expires_at||"").slice(11,16))+" CST</small></span></div>";}});hCd+="</div>";}
 else{const rc=H.last_expired_cooldown||(H.recent_cooldowns||[])[0];hCd+='<div class="g50-clear"><i class="g50-dot"></i>NO ACTIVE COOLDOWNS'+((H.lessons_total||0)?"":" · MEMORY CLEAR")+"</div>";
  if(rc){const poly=String(rc.sleeve||"").toUpperCase()==="POLY";hCd+='<div class="g50-ssub" style="margin-top:0"><span>last '+(poly?"Polymarket":"Perps")+' cooldown: <b>'+esc(poly?("POLY "+rc.symbol):(rc.side+" "+rc.symbol))+"</b> · "+esc(g50tm(rc.created_at))+'</span><span>'+(rc.active?"active":"expired "+esc(g50tm(rc.expires_at)))+"</span></div>";}}
 const ls=H.lessons||[];
 if(ls.length){hLs+='<div class="g49-sec"><span class="t">Recent Lessons</span><span class="s">latest '+ls.length+" of "+(H.lessons_total||0)+'</span></div><div class="g50-list g50-scroll">';
  ls.forEach(l=>{const sl=String(l.sleeve||"").toUpperCase();const cd=l.cooldown;hLs+='<div class="g50-ls" title="'+esc(l.lesson||"")+'"><span class="sl '+esc(sl)+'">'+esc(sl==="PREDICTION"?"POLY":sl)+'</span><span class="x">'+gb90Badge(l)+' <b>'+esc(String(l.symbol||"").replace(/^poly-/,""))+"</b>"+(cd?(' <span class="g50-side '+esc(cd.side)+'" style="padding:1px 4px">'+esc(cd.side)+(cd.active?" ACTIVE":" expired")+"</span>"):"")+'<span>'+esc(l.lesson||"")+'</span></span><span class="tm">'+esc(g50tm(l.created_at))+"</span></div>";});
  hLs+="</div>";}
 else{hLs+='<div class="g50-clear"><i class="g50-dot"></i>MEMORY CLEAR · NO LESSONS RECORDED</div>';}
 const host=$("hb50");
 if(host&&!host.__gb81slots){host.innerHTML='<div class="g50"><div class="gb81-slot" id="hb50Agents"></div><div class="gb81-slot" id="hb50Cd"></div><div class="gb81-slot" id="hb50LessonsWrap"></div></div>';host.__h=undefined;host.__gb81slots=true;["hb50Agents","hb50Cd","hb50LessonsWrap"].forEach(id=>{const e=$(id);if(e)e.__h=undefined;});}
 setHTML("hb50Agents",hTop);setHTML("hb50Cd",hCd);setHTML("hb50LessonsWrap",hLs);
}
function closedTotal(j){const c=j.counts||{},cs=j.closed_stats||{};if(c.closed_positions_total!=null)return Number(c.closed_positions_total);if(cs.n!=null)return Number(cs.n);return (j.closed_positions||[]).length}
function renderCockpit49(j){
 if(panelDataUnchanged("guardrails",[j.cockpit49||null,j.counts||null,j.closed_stats||null,j.fundamentals_guard||null]))return;
 const c=j.cockpit49||{},T=c.telemetry,G=c.guardrails;
 const M=v=>(v==null||isNaN(Number(v)))?"—":((Number(v)<0?"-$":"$")+Math.abs(Number(v)).toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:2}));
 const S=v=>(v==null||isNaN(Number(v)))?"—":((Number(v)>0?"+$":(Number(v)<0?"-$":"$"))+Math.abs(Number(v)).toFixed(2));
 const P=(v,d)=>(v==null||isNaN(Number(v)))?"—":((Number(v)>0?"+":"")+Number(v).toFixed(d==null?2:d)+"%");
 const pc0=v=>(v==null||isNaN(Number(v)))?"—":Math.round(Number(v))+"%";
 if(!T){setHTML("tele49",'<div class="muted mono" style="font-size:11px">Telemetry unavailable'+(c.error?(" ("+esc(c.error)+")"):"")+"</div>");}
 else{
  const tot=Number(T.agents_total||0),fr=Number(T.agents_fresh||0),allOk=tot>0&&fr===tot;
  const reg=String(T.regime||"—").toUpperCase();
  setHTML("tele49Hd",'<span class="g49-pill '+(allOk?"ok":"warn")+'" title="Agent heartbeats fresh / total">'+fr+"/"+tot+(allOk?" ONLINE":" FRESH")+'</span><span class="g49-pill '+(reg==="CALM"?"ok":(reg==="NO_BUYS"?"bad":"warn"))+'" title="Active market regime">REGIME '+esc(reg)+"</span>");
  const xeq=T.exposure_to_equity,sr=Number(T.est_stop_risk_usd||0),eq=Number(T.equity_usd||0);
  const sv=T.sleeves||[],over=sv.some(s=>s.over_cap);
  const mode=String(T.mode||"PAPER").toUpperCase();
  let h='<div class="g49"><div class="g49-kpis">';
  h+='<div class="g49-kpi"><span>Exposure / Eq</span><b class="cyn" title="Open exposure '+M(T.exposure_usd)+' / equity '+M(eq)+'">'+(xeq==null?"—":Number(xeq).toFixed(2)+"x")+"</b></div>";
  h+='<div class="g49-kpi k-amb"><span>Est. Stop Risk</span><b class="amb small" title="Perps: sum(size x |stop '+P(Number(T.stop_loss_pct)*100,0)+'|) '+M(T.perps_stop_risk_usd)+' + Polymarket max loss '+M(T.poly_max_loss_usd)+'">'+M(sr)+(eq>0?' <i style="font-style:normal;font-size:9px;color:var(--mut)">'+(sr/eq*100).toFixed(1)+"%</i>":"")+"</b></div>";
  h+='<div class="g49-kpi '+(over?"k-amb":"k-ok")+'"><span>Open Slots</span><b class="'+(over?"amb":"")+'">'+esc(T.open_slots)+'<i style="font-style:normal;color:var(--mut);font-size:12px"> / '+esc(T.total_slots)+"</i></b></div>";
  h+='<div class="g49-kpi '+(mode==="PAPER"?"k-ok":"k-amb")+'"><span>Mode</span><b class="small '+(mode==="PAPER"?"up":"amb")+'">'+esc(mode)+"</b></div></div>";
  h+='<div class="g49-sec"><span class="t">Sleeve Slot Occupancy</span><span class="s">used / max · exposure · uPnL</span></div><div class="g49-sl">';
  sv.forEach(s=>{const used=Number(s.used||0),mx=Number(s.max||0),n=Math.max(used,mx,1);let segs="";
   for(let i=0;i<n;i++){const on=i<used,ov=on&&i>=mx;segs+='<div class="g49-seg'+(on?" on "+(ov?"over":esc(s.key)):"")+(i===mx&&used>mx?" cap":"")+'"></div>';}
   const up=Number(s.unrealized_usd||0);
   h+='<div class="g49-srow'+(s.over_cap?" over":"")+'"><div class="g49-stop"><span class="l"><span class="g49-nm '+esc(s.key)+'">'+esc(s.label)+'</span><span class="g49-pill '+(s.over_cap?"warn":(used>=mx&&mx>0?"warn":"ok"))+'">'+used+" / "+mx+(s.over_cap?" OVER CAP":(used>=mx&&mx>0?" FULL":""))+'</span></span><span class="r"><span><i>EXP</i> '+M(s.exposure_usd)+'</span><span class="'+(up>=0?"up":"neg")+'" style="'+(up<0?"color:#ff6b9a":"")+'"><i>uPnL</i> '+S(up)+"</span></span></div>";
   h+='<div class="g49-segs">'+segs+"</div>";
   const syms=(s.symbols||[]).map(x=>esc(String(x).replace(/^poly-/,"")));
   h+='<div class="g49-ssub">'+(s.over_cap?'<b class="amb" style="color:var(--amb)">+'+esc(s.over_by)+' above cap</b> · opened before the cap fix, draining as they close · ':"")+(syms.length?("open: <b>"+syms.join(", ")+"</b>"):"no open positions")+(s.includes_memes?(" · incl. "+esc(s.includes_memes)+" MEMES"):"")+"</div></div>";
  });
  h+="</div>";
  const al=T.alerts||[];const ta=T.tick_age_s;
  h+='<div class="g49-foot'+(al.length?" warn":"")+'"><b>DB</b> '+(T.db_ok?'<span class="up">OK</span>':'<span style="color:#ff6b9a">CHECK</span>')+' · <b>LAST TICK</b> '+(ta==null?"—":(ta<90?Math.round(ta)+"s ago":Math.round(ta/60)+"m ago"))+(T.tick_at?(" ("+esc(String(T.tick_at).slice(11,19))+" CST)"):"")+' · <b>uPnL</b> <span class="'+(Number(T.unrealized_usd||0)>=0?"up":"")+'">'+S(T.unrealized_usd)+"</span>";
  h+=al.length?("<br>"+al.map(a=>'<span class="amb">▲ '+esc(a)+"</span>").join(" · ")):' · <span class="up">no active alerts</span>';
  h+="</div></div>";
  setHTML("tele49",h);
 }
 if(!G){setHTML("guard49",'<div class="muted mono" style="font-size:11px">Guardrails unavailable</div>');return;}
 const hit=G.overall==="LIMIT HIT";
 const FG=j.fundamentals_guard||null;
 const fgSt=FG&&FG.guard_status?String(FG.guard_status).toUpperCase():"CLEAR";
 const fgPill=fgSt!=="CLEAR"?('<span class="g49-pill '+(fgSt==="NEWS_SHOCK"?"bad":"warn")+'" title="'+esc((FG.active_guard&&FG.active_guard.reason)||fgSt)+'">'+(fgSt==="MACRO_BLACKOUT"?"MACRO PAUSE":"NEWS SHOCK")+'</span>'):"";
 setHTML("guard49Hd",'<span class="g49-pill '+(hit?"bad":(G.overall==="GUARDRAILS ARMED"?"ok":"warn"))+'">'+esc(G.overall)+'</span>'+fgPill+'<span class="g49-pill '+(G.paper_locked?"pur":"warn")+'" title="PAPER mode + PAPER_ONLY + LIVE_MAX_USD 0 + Polymarket live off">'+(G.paper_locked?"PAPER LOCKED":"CHECK LOCKS")+'</span>');
 let g='<div class="g49"><div class="g49-sec"><span class="t">Live Limit Gauges</span><span class="s">current vs limit · % of limit used</span></div><div class="g49-gg">';
 (G.gauges||[]).forEach(q=>{const uf=q.used_frac==null?0:Math.max(0,Math.min(1,Number(q.used_frac)));const cls=q.status==="TRIPPED"?"bad":(q.status==="WARN"?"warn":"");
  let cur,lim;
  if(q.key==="streak"){cur=esc(q.current);lim=" / "+esc(q.limit);}
  else{cur=P(q.current_pct);lim=" / "+(q.limit_pct==null?"—":Number(q.limit_pct).toFixed(0)+"%");}
  const pct=q.used_frac==null?"—":Math.round(Number(q.used_frac)*100)+"%";
  g+='<div class="g49-grow" title="'+esc(q.source||"")+(q.basis?(" · "+esc(q.basis)):"")+'"><span class="nm">'+esc(q.label)+"<small>"+esc(q.note||"")+'</small></span><div class="g49-track"><div class="g49-fill '+cls+'" style="width:'+(uf*100).toFixed(1)+'%"></div></div><span class="vl">'+cur+'<i>'+lim+'</i> <i>·</i> '+pct+'</span><span class="g49-st '+esc(q.status)+'">'+esc(q.status)+"</span></div>";
 });
 g+='</div><div class="g49-sec"><span class="t">Hard Rules &amp; Locks</span><span class="s">risk.py '+(G.risk_integrity_ok?'<span class="up">integrity OK</span>':'<span style="color:#ff6b9a">INTEGRITY FAIL</span>')+"</span></div>";
 g+='<div class="g49-locks">'+(G.locks||[]).map(l=>'<div class="g49-lock" title="'+esc(l.key)+'"><span class="k">'+esc(l.label)+'</span><span class="v"><b>'+esc(l.value)+'</b><span class="g49-st '+(l.locked?"OK":"WARN")+'">'+(l.locked?(l.key==="PAPER_ONLY"||l.key==="LIVE_MAX_USD"||l.key==="POLYMARKET_LIVE_ENABLED"?"LOCKED":"SET"):"OPEN")+"</span></span></div>").join("")+"</div>";
 const fgFoot=fgSt!=="CLEAR"?(' · <span class="amb">▲ '+esc((FG&&FG.active_guard&&FG.active_guard.reason)||fgSt)+'</span>'):((FG&&FG.next_macro&&FG.next_macro.event_type)?(' · Next macro: <b>'+esc(FG.next_macro.event_type)+'</b> in '+esc(FG.next_macro.countdown||"—")):"");
 g+='<div class="g49-foot'+((hit||fgSt!=="CLEAR")?" warn":"")+'">'+(hit?('<span class="amb">▲ Limit hit: '+esc((G.tripped||[]).join(", "))+"</span>"):('<b>All loss limits clear.</b> Mode <b>'+esc(G.mode)+"</b>"+(G.paper_locked?" · real-money trading locked off":"")))+fgFoot+"</div></div>";
 setHTML("guard49",g);
}
function renderBrief48(j){if(panelDataUnchanged("brief",[j.ledger_mode||"PAPER",j.research_brief||null,j.nightly_brief||null]))return;const b=j.research_brief||j.nightly_brief;
if(!b&&j.ledger_mode==="LIVE"){setText("briefDate","LIVE");setHTML("researchBrief",'<div class="gb90-empty">No LIVE research brief yet.</div>');return;}const GL={no_lookahead:"Look-ahead",sample_size:"Sample Size",costs_x2_return:"2x Costs Return",unseen_30pct_sharpe:"Unseen Sharpe",walk_forward_windows:"Walk-Forward",t_statistic:"t-stat",deflated_sharpe:"Deflated Sharpe"};const gl=g=>GL[g]||String(g||"—").replace(/_/g," ");const num=(v,d)=>(v==null||isNaN(Number(v)))?"—":Number(v).toFixed(d);const pctv=v=>{if(v==null||isNaN(Number(v)))return "—";const x=Number(v)*100;return '<span class="'+(x>0?"mb48-pos":(x<0?"mb48-neg":""))+'">'+(x>0?"+":"")+x.toFixed(1)+"%</span>";};if(!b){setText("briefDate","no run yet");setHTML("researchBrief",'<div class="muted mono" style="font-size:11px">No research brief yet. The 8:00 AM CST routine writes one after its 7-gate backtest.</div>');return;}
let runLbl=b.date||"—";const ga=b.generated_at||b.run_at;if(ga){const dt=new Date(ga);if(!isNaN(dt.getTime())){try{const p=new Intl.DateTimeFormat("en-CA",{timeZone:"America/Mexico_City",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}).formatToParts(dt).reduce((o,x)=>(o[x.type]=x.value,o),{});runLbl=p.year+"-"+p.month+"-"+p.day+" · "+(p.hour==="24"?"00":p.hour)+":"+p.minute+" CST";}catch(e){}}}
setHTML("briefDate",'<span class="mb48-pills">'+gb90RowBadge(b.shared?Object.assign({},b,{mode:"SYSTEM"}):b)+'<span class="mb48-pill" title="Latest research run">RUN '+esc(runLbl)+'</span><span class="mb48-pill next" title="Next scheduled morning research run">NEXT 08:00 CST</span></span>');
const tr=b.top_reject||{};const ac=Number(b.approved_count||0);
let h='<div class="mb48"><div class="mb48-kpis"><div class="mb48-kpi"><span>Tested</span><b>'+esc(b.ideas_tested??"—")+'</b></div><div class="mb48-kpi '+(ac>0?"k-ok":"k-bad")+'"><span>Approved (7/7)</span><b class="'+(ac>0?"up":"")+'">'+esc(b.approved_count??"—")+'</b></div><div class="mb48-kpi"><span>Trials</span><b>'+esc(b.trials_to_date??b.n_trials_to_date??"—")+'</b></div><div class="mb48-kpi k-amb"><span>Top Reject</span><b class="amb small">'+esc(tr.gate?gl(tr.gate):"—")+(tr.count!=null?('<br><span style="font-size:9px;color:var(--mut)">'+esc(tr.count)+"/"+esc(tr.total??b.ideas_tested??"")+" failed</span>"):"")+"</b></div></div>";
const rb=(b.rejection_breakdown&&b.rejection_breakdown.length)?b.rejection_breakdown:(tr.gate?[{reason:tr.gate,label:gl(tr.gate),count:tr.count,total:tr.total,pct:(tr.count!=null&&tr.total)?tr.count/tr.total*100:null}]:[]);
h+='<div class="mb48-sec"><span class="t">Rejection Breakdown</span><span class="s">candidates failing each gate'+(b.ideas_tested!=null?(" · of "+esc(b.ideas_tested)):"")+"</span></div>";
if(rb.length){h+='<div class="mb48-rej">'+rb.map((r,i)=>{const p=r.pct!=null?Math.max(0,Math.min(100,Number(r.pct))):0;const cls=i===0?"top":(p>=50?"mid":"");return '<div class="mb48-rrow '+cls+'" title="'+esc(r.reason)+'"><span class="nm">'+esc(r.label||gl(r.reason))+'</span><div class="mb48-track"><div class="mb48-fill" style="width:'+p.toFixed(1)+'%"></div></div><span class="ct">'+esc(r.count??"—")+"/"+esc(r.total??b.ideas_tested??"—")+' <i>('+(r.pct!=null?Math.round(Number(r.pct))+"%":"—")+")</i></span></div>";}).join("")+"</div>";}else{h+='<div class="muted mono" style="font-size:10.5px">No rejection details recorded for this run.</div>';}
let tc=(b.top_candidates&&b.top_candidates.length)?b.top_candidates.slice(0,5):[];if(!tc.length&&b.best_candidate&&(b.best_candidate.strategy||b.best_candidate.name)){const bc=b.best_candidate;tc=[{rank:1,strategy:bc.strategy||bc.name,coin:bc.coin,sharpe:bc.sharpe,ret_2x_cost:bc.return_2x_costs,max_dd:bc.max_drawdown_2x,t_stat:bc.t_stat,dsr:bc.dsr,failed_gates:bc.failed_gates||[],verdict:String(bc.verdict||"").toUpperCase()==="PASS"?"APPROVED":(bc.verdict||"REJECTED")}];}
const hasSh=tc.some(c=>c.sharpe!=null);
h+='<div class="mb48-sec"><span class="t">Top Candidates</span><span class="s">'+(tc.length>1?("top "+tc.length+" · ranked by t-stat"):"best candidate from brief")+"</span></div>";
if(tc.length){h+='<div class="mb48-cands" style="--mc:'+(hasSh?5:4)+'"><div class="mb48-chd"><span>#</span><span>STRATEGY</span>'+(hasSh?"<span>SHARPE</span>":"")+'<span>2X COST</span><span>MAX DD</span><span>T-STAT</span><span>DSR</span><span>VERDICT</span></div>'+tc.map((c,i)=>{const rk=c.rank||i+1;const best=rk===1;const ok=String(c.verdict||"").toUpperCase()==="APPROVED"||String(c.verdict||"").toUpperCase()==="PASS";const fg=(c.failed_gate_labels&&c.failed_gate_labels.length)?c.failed_gate_labels:(c.failed_gates||[]).map(gl);const gp=c.gates_passed;const vd=ok?'<span class="mb48-vd ok">APPROVED 7/7</span>':'<span class="mb48-vd rej" title="Failed: '+esc(fg.join(", "))+'">REJECTED'+(fg.length?(" · "+esc(fg[0])):(gp!=null?(" · "+esc(gp)+"/7"):""))+"</span>";const sub=(!ok&&fg.length)?('<span class="mb48-sub" title="Failed gates">failed: '+esc(fg.join(" · "))+"</span>"):"";return '<div class="mb48-crow'+(best?" best":"")+'"><span class="rk">'+(best?"★":"#"+rk)+'</span><div class="st"><div><span class="mb48-name">'+esc(c.strategy||"—")+'</span>'+(c.coin?'<span class="mb48-coin">'+esc(c.coin)+"</span>":"")+(best?'<span class="mb48-best">BEST</span>':"")+"</div>"+sub+"</div>"+(hasSh?("<span class=\"m\">"+num(c.sharpe,2)+"</span>"):"")+"<span class=\"m\">"+pctv(c.ret_2x_cost)+"</span><span class=\"m\">"+pctv(c.max_dd)+"</span><span class=\"m\">"+num(c.t_stat,3)+"</span><span class=\"m\">"+num(c.dsr,4)+"</span><span class=\"vd\">"+vd+"</span></div>";}).join("")+"</div>";}else{h+='<div class="muted mono" style="font-size:10.5px">No candidate details recorded for this run.</div>';}
const appr=b.approved_strategies||[];if(appr.length){h+='<div class="mb48-foot"><b class="up">APPROVED 7/7:</b> '+appr.map(a=>esc(a.strategy||a.name||"—")+(a.coin?(" on "+esc(a.coin)):"")).join(", ")+"</div>";}
if(b.summary)h+='<div class="mb48-foot">'+esc(b.summary)+"</div>";
h+="</div>";setHTML("researchBrief",h);}
function renderDeck(j){const st=j.desk_state||{},rk=j.risk||{},si=slotInfo(j),sc=scPick(j),tot=(sc&&sc.totals)||{},wr=tot.win_rate!=null?Number(tot.win_rate):((j.closed_stats&&j.closed_stats.win_rate)!=null?Number(j.closed_stats.win_rate):0),eq=Number(st.equity_usd||1000),dep=(j.positions||[]).reduce((a,p)=>a+Number(p.size_usd||0),0),depPct=eq>0?Math.min(100,dep/eq*100):0;try{renderHb50(j);}catch(e){console.error('hb50',e);}renderScorecard(j);renderBrief48(j);try{renderCockpit49(j);}catch(e){console.error('cockpit49',e);}}
// GB-53: header second row (market ticker, PAPER soak, desk pulse) — values from /api/state only
let GB53_UP=null;
function gb53Clock(){try{return new Intl.DateTimeFormat("en-GB",{timeZone:"America/Mexico_City",hour:"2-digit",minute:"2-digit",hour12:false}).format(new Date());}catch(e){const d=new Date(Date.now()-6*3600e3);return String(d.getUTCHours()).padStart(2,"0")+":"+String(d.getUTCMinutes()).padStart(2,"0");}}
function gb53Up(sec){if(sec==null||isNaN(sec))return "UP —";sec=Math.max(0,Math.floor(sec));const d=Math.floor(sec/86400),h=Math.floor(sec%86400/3600),m=Math.floor(sec%3600/60);return "UP "+(d>0?d+"d ":"")+(d>0||h>0?h+"h ":"")+m+"m";}
function gb53TickClock(){const k=$("gb53Clock");if(k)setText(k,gb53Clock()+" CST");const u=$("gb53Up");if(u&&GB53_UP)setText(u,gb53Up(GB53_UP.s+(Date.now()-GB53_UP.at)/1000));}
function renderGb53(j){
  const H=j.header_tickers||j.header53||{},T=Array.isArray(H.tickers)?H.tickers:[];
  let t='';
  (T.length?T:["BTC","ETH","SOL","XRP"].map(s=>({sym:s}))).forEach(x=>{
    const stale=x.age_s!=null&&x.age_s>120&&x.src!=="desk_state";
    t+='<span class="gb53-tk'+(stale?" stale":"")+'" title="'+esc(x.sym)+' price'+(x.src==="desk_state"?" (desk feed)":" (Hyperliquid mark, intel snapshot)")+(x.pct_1h!=null?" · 1h change":"")+'"><b>'+esc(x.sym)+'</b><span class="p">'+(x.px!=null?"$"+px(x.px):"—")+'</span>'+(x.pct_1h!=null?'<span class="c '+cls(x.pct_1h)+'">'+pc(x.pct_1h)+'</span>':"")+'</span>';
  });
  setHTML("gb53Ticks",t);
  const S=H.soak;let s='<span class="gb53-lbl">SOAK</span>';
  if(S&&S.clean_nights!=null){const n=Math.max(0,Number(S.clean_nights)||0),tg=Math.max(1,Number(S.target)||3);let pips="";for(let i=0;i<tg;i++)pips+='<i class="gb53-pip'+(i<n?" on":"")+'"></i>';
    s+='<span class="gb53-pips" title="'+n+' of '+tg+' clean PAPER nights">'+pips+'</span><span class="t"><em>'+n+'/'+tg+'</em> NIGHTS</span>';
    const m=[];if(S.paper_trades!=null)m.push(Number(S.paper_trades).toLocaleString("en-US")+" trades");if(S.hours_run!=null)m.push(Math.round(Number(S.hours_run))+"h");
    if(m.length)s+='<span class="m">'+m.join(" · ")+"</span>";
  }else{s+='<span class="t">SOAK —</span>';}
  setHTML("gb53Soak",s);
  const hbs=j.heartbeats||[],on=hbs.filter(x=>x.health==="fresh").length,tot=hbs.length;
  if(H.uptime_s!=null){GB53_UP={s:Number(H.uptime_s),at:Date.now()};}else{GB53_UP=null;}
  const ks=(j.desk_state||{}).kill_switch;const dc=ks?"bad":(tot&&on===tot?"ok":(on?"amb":"bad"));
  let p='<i class="gb53-dot'+(dc==="ok"?"":" "+dc)+'"></i><span class="t">'+on+"/"+tot+" ONLINE</span>";
  p+='<span class="u" id="gb53Up">'+gb53Up(H.uptime_s)+'</span><span class="k" id="gb53Clock">'+gb53Clock()+' CST</span>';
  setHTML("gb53Pulse",p);
}
function _safeR(n,fn){try{fn();}catch(e){if(window.console&&console.error)console.error("[dashboard] "+n+" error:",e);}}
/* ---- GB-90: LIVE / PAPER separation ---- */
const GB90_KEY="td-ledger-mode-filter";
let gb90Choice=null,gb90Filter="ALL";
try{const v=localStorage.getItem(GB90_KEY);if(["ALL","LIVE","PAPER"].includes(v)){gb90Choice=v;gb90Filter=v;}}catch(e){}
function gb90Mode(p){return p&&String(p.mode||"PAPER").trim().toUpperCase()==="LIVE"?"LIVE":"PAPER";}
function gb90Badge(p){const m=gb90Mode(p);return '<span class="gb90-badge '+(m==="LIVE"?"gb90-live":"gb90-paper")+'" title="'+(m==="LIVE"?"LIVE · real money":"PAPER · simulated money")+'">'+m+'</span>';}
function gb90Match(p){return gb90Filter==="ALL"||(!!p&&String(p.mode||"").toUpperCase()==="SYSTEM")||gb90Mode(p)===gb90Filter;}
function gb90List(j,key){
 const v=j&&j.mode_views&&j.mode_views[gb90Filter];
 if(gb90Filter!=="ALL"&&v&&Array.isArray(v[key]))return v[key].filter(gb90Match);
 let base=[];
 if(key==="poly_closed"){
   const a=j&&j.poly_arena;
   base=a&&Array.isArray(a.closed)&&a.closed.length?a.closed:((j&&j.closed_positions)||[]).filter(p=>normS(p.sleeve)==="PREDICTION").slice(0,10);
 }else base=(j&&j[key])||[];
 return base.filter(gb90Match);
}
function gb90Resolve(j){
 if(gb90Choice){gb90Filter=gb90Choice;return;}
 const L=(j&&j.poly_live_ledger)||{};
 const liveN=Number((j&&j.live_positions_total)||0);
 gb90Filter=(L.armed&&liveN>0)?"LIVE":"ALL";
}
function gb90Metric(label,value,c,title){return '<div class="gb90-metric"'+(title?' title="'+esc(title)+'"':'')+'><small>'+esc(label)+'</small><strong class="'+(c||"")+'">'+esc(value)+'</strong></div>';}
function gb90Count(v){return v==null?"—":String(v);}
function gb90LiveHTML(j){
 const L=j.poly_live_ledger||{},st=j.desk_state||{};
 const lv=(j.ledger_views&&j.ledger_views.LIVE&&j.ledger_views.LIVE.summary)||{};
 const hlEq=st.live_equity_usd!=null?Number(st.live_equity_usd):((lv.equity_by_venue||{}).hyperliquid);
 const addr=String(L.funder_address||"");
 const short=addr.length>12?addr.slice(0,6)+"…"+addr.slice(-4):addr;
 let bal=L.wallet_pusd!=null?usd(L.wallet_pusd):(L.wallet_loading?"Loading…":"Unavailable");
 let balLabel="Polymarket pUSD";
 if(L.wallet_stale)balLabel+=" (stale)";
 const hlArmed=String(st.mode||"").toUpperCase()==="LIVE";
 const anyArmed=!!(L.armed||hlArmed);
 const status=L.error?"UNAVAILABLE":(anyArmed?"LIVE ARMED":"LIVE OFF (PAPER)");
 const totOpen=lv.open!=null?lv.open:L.open_count;
 const totExp=lv.open_exposure_usd!=null?lv.open_exposure_usd:L.open_exposure_usd;
 const totPnl=lv.realized_pnl_usd!=null?lv.realized_pnl_usd:L.realized_pnl_usd;
 const totW=lv.wins!=null?lv.wins:L.wins,totL=lv.losses!=null?lv.losses:L.losses;
 return '<div class="gb90-title"><b>LIVE Accounts (HL + Poly)</b><span class="gb90-status '+(anyArmed?"armed":"")+'">'+status+'</span>'+(addr?'<span class="gb90-note" title="'+esc(addr)+'">'+esc(short)+'</span>':'')+'</div>'
 +gb90Metric("Hyperliquid eq",hlEq!=null?usd(hlEq):"—","",hlArmed?"LIVE Perps armed":"Perps PAPER")
 +gb90Metric(balLabel,bal,"",L.wallet_checked_at?"Checked "+L.wallet_checked_at:"Read-only wallet balance")
 +gb90Metric("Live open",usd(totExp)+" · "+gb90Count(totOpen)+" open")
 +gb90Metric("Live realized P&L",sgn(totPnl),totPnl==null?"":cls(totPnl))
 +gb90Metric("Live W / L",gb90Count(totW)+"W / "+gb90Count(totL)+"L","","Live fees "+usd(lv.fees_usd!=null?lv.fees_usd:L.fees_usd));
}
function gb90TradeTable(list){
 if(!list.length)return '<div class="empty">No '+(gb90Filter==="ALL"?"":gb90Filter+" ")+'recent trades</div>';
 return '<table class="gb90-table"><thead><tr><th>Mode</th><th>Time (CST)</th><th>Market</th><th>Side</th><th>Type</th><th>Price</th><th>Size</th><th>Fee</th></tr></thead><tbody>'
 +list.map(t=>'<tr data-mode="'+gb90Mode(t)+'" title="'+esc(t.note||"")+'"><td>'+gb90Badge(t)+'</td><td>'+esc(String(t.created_at||"").slice(5,19))+'</td><td>'+sleeve(t.sleeve)+' '+g51sym(t)+'</td><td>'+esc(t.side||"")+'</td><td>'+esc(t.kind||"")+'</td><td>'+px(t.price)+'</td><td>'+usd(t.size_usd)+'</td><td>'+usd(t.fee_usd||0)+'</td></tr>').join("")
 +'</tbody></table>';
}
function gb90RenderPoly(j){
 setHTML("gb90PolyLive",gb90LiveHTML(j));
 const v=j.ledger_mode?j:gb90View(j);
 setHTML("gb90PolyTrades",gb90TradeTable(gb90List(v,"trades").filter(t=>normS(t.sleeve)==="PREDICTION")));
}
function gb90Render(j){
 const st=j.desk_state||{},cs=j.closed_stats||{},L=j.poly_live_ledger||{};
 setHTML("gb90Live",gb90LiveHTML(j));
 const paperOpen=(j.positions||[]).filter(p=>gb90Mode(p)==="PAPER");
 const perps=paperOpen.filter(p=>normS(p.sleeve)!=="PREDICTION").length;
 const pnl=j.paper_trading_pnl_usd!=null?j.paper_trading_pnl_usd:cs.realized;
 setHTML("gb90Paper",'<div class="gb90-title"><b>PAPER Account</b><span class="gb90-status">Simulated money</span></div>'
  +gb90Metric("Paper equity",usd(st.equity_usd))
  +gb90Metric("Paper P&L",sgn(pnl),pnl==null?"":cls(pnl))
  +gb90Metric("Paper open",paperOpen.length+" · "+perps+" perps"));
 document.querySelectorAll("[data-gb90]").forEach(b=>{
   const m=b.getAttribute("data-gb90"),on=m===gb90Filter;
   b.classList.toggle("on",on);
   b.setAttribute("aria-pressed",on?"true":"false");
   b.classList.toggle("gb90-armed",m==="LIVE"&&!!L.armed);
 });
 setText("gb90Note",gb90Filter==="ALL"?"All tabs show LIVE and PAPER separately. Paper and live totals are never added together.":
   (gb90Filter==="LIVE"?"All tabs show only LIVE real-money data. Changing this view does not change trading settings.":"All tabs show only PAPER simulated data."));
 gb90ApplyChrome(j);
 const tr=gb90List(gb90View(j),"trades");
 setText("gb90TradeCount",tr.length);
 setText("gb90TradeMode",gb90Filter);
 setHTML("gb90TradeList",gb90TradeTable(tr));
 if(ui.stage==="poly")gb90RenderPoly(j);
}
document.addEventListener("click",ev=>{
 const b=ev.target&&ev.target.closest?ev.target.closest("[data-gb90]"):null;
 if(!b)return;
 const m=b.getAttribute("data-gb90");
 if(!["ALL","LIVE","PAPER"].includes(m))return;
 gb90Choice=m;gb90Filter=m;
 try{localStorage.setItem(GB90_KEY,m);}catch(e){}
 gb90Changed();
});
window.addEventListener("storage",ev=>{
 if(ev.key!==GB90_KEY)return;
 const v=ev.newValue;
 gb90Choice=["ALL","LIVE","PAPER"].includes(v)?v:null;
 gb90Resolve(LAST);
 gb90Changed();
});

/* ---- GB-90: global separation across every dashboard tab ---- */
function gb90Label(m){return m==="LIVE"?"LIVE (REAL MONEY)":(m==="PAPER"?"PAPER (SIMULATED)":"ALL (SEPARATED)");}
function gb90RowBadge(p){
 if(p&&String(p.mode||"").toUpperCase()==="SYSTEM")return '<span class="gb90-badge gb90-system" title="Shared system event">SYSTEM</span>';
 return gb90Badge(p);
}
function gb90EmptyView(m,err){
 const zero={closed:0,wins:0,losses:0,win_rate:null,realized_pnl_usd:0,open:0,open_exposure_usd:0,unrealized_pnl_usd:0,fees_usd:0};
 return {ledger_mode:m,error:err||null,summary:Object.assign({},zero,{mode:m,empty:true,equity_usd:null,pnl_usd:0,max_drawdown_usd:0,max_drawdown_pct:0,perps:Object.assign({},zero),poly:Object.assign({},zero)}),
 positions:[],closed_positions:[],trades:[],poly_closed:[],decisions:[],queue:[],events:[],lessons:[],orders:[],orders_recent:[],poly_orders:[],pending_approvals:[],
 counts:{},closed_stats:{n:0,wins:0,losses:0,realized:0},equity_curve:[],slots:{},poly_arena:{closed:[],stats:{},rules:{}},swarm:{latest:{},brain:null},
 heartbeats:[],fills:{},desk_state:{equity_usd:null},cockpit49:{},gb50:{},prediction:{},research_brief:null,nightly_brief:null,header_tickers:{}};
}
function gb90View(j,forced){
 if(!j||!j.ledger_views)return j;
 const m=forced||(gb90Filter==="ALL"?"PAPER":gb90Filter);
 let v=j.ledger_views[m];
 if(!v||v.error)v=gb90EmptyView(m,v&&v.error);
 const out=Object.assign({},j,v);
 out.ledger_mode=m;
 out.mode_views={};
 out.poly_arena=Object.assign({},v.poly_arena||{});
 out.poly_arena.intel=(j.poly_arena||{}).intel||null;
 if(m==="LIVE"&&v.desk_state){
   // Display-only values; actual trading controls remain in LAST.
   out.desk_state=v.desk_state;
 }
 if(!forced&&gb90Filter==="ALL"){
   const P=j.ledger_views.PAPER||{},L=j.ledger_views.LIVE||{};
   const merge=(a,b,key)=>{
     const arr=(Array.isArray(a)?a:[]).concat(Array.isArray(b)?b:[]);
     arr.sort((x,y)=>String(y[key]||y.created_at||"").localeCompare(String(x[key]||x.created_at||""))||Number(y.id||0)-Number(x.id||0));
     return arr;
   };
   out.positions=(P.positions||[]).concat(L.positions||[]);
   out.closed_positions=merge(P.closed_positions,L.closed_positions,"closed_at");
   out.trades=merge(P.trades,L.trades,"created_at");
   out.poly_arena.closed=merge((P.poly_arena||{}).closed,(L.poly_arena||{}).closed,"closed_at");
   out.decisions=merge(P.decisions,L.decisions,"created_at");
   out.events=merge(P.events,L.events,"created_at").filter((e,i,a)=>a.findIndex(x=>x.id===e.id)===i);
   out.orders=(P.orders||[]).concat(L.orders||[]);
   out.orders_recent=merge(P.orders_recent,L.orders_recent,"created_at");
   out.pending_approvals=(P.pending_approvals||[]).concat(L.pending_approvals||[]);
   out.lessons=merge(P.lessons,L.lessons,"created_at");
 }
 return out;
}
function gb90Rate(v){return v==null?"—":Number(v).toFixed(1)+"%";}
function gb90Money(v){return v==null?"—":usd(v);}
function gb90Signed(v){return v==null?"—":sgn(v);}
function gb90Spark(curve,m){
 const pts=(curve||[]).filter(p=>p&&p.equity!=null&&isFinite(Number(p.equity)));
 if(pts.length<2)return '<div class="gb90-empty">'+(m==="LIVE"?"No closed LIVE trades yet":"No closed PAPER trades yet")+'</div>';
 const vals=pts.map(p=>Number(p.equity));let lo=Math.min.apply(null,vals),hi=Math.max.apply(null,vals);
 if(hi-lo<1e-9){lo-=1;hi+=1;}
 const d=vals.map((v,i)=>(8+i*(584)/(vals.length-1)).toFixed(1)+","+(72-(v-lo)/(hi-lo)*64).toFixed(1)).join(" ");
 return '<svg viewBox="0 0 600 80" preserveAspectRatio="none" style="width:100%;height:80px;display:block" role="img" aria-label="'+esc(gb90Label(m))+' curve"><polyline points="'+d+'" fill="none" stroke="'+(m==="LIVE"?"#34d399":"#d6c7a1")+'" stroke-width="2"/></svg>';
}
function gb90PositionTable(list,m,closed){
 if(!list.length)return '<div class="gb90-empty">No '+(closed?"closed ":"open ")+m+' positions</div>';
 return '<div class="gb90-scroll"><table class="gb90-table"><thead><tr><th>Mode</th><th>Market</th><th>Sleeve</th><th>Side</th><th>Size</th><th>P&amp;L</th></tr></thead><tbody>'
 +list.map(p=>{const v=closed?p.pnl_usd:p.unrealized_usd;return '<tr data-mode="'+gb90Mode(p)+'"><td>'+gb90Badge(p)+'</td><td>'+esc(hudSym(p,normS(p.sleeve)==="PREDICTION"))+'</td><td>'+esc(normS(p.sleeve)==="PREDICTION"?"POLY":(p.sleeve||""))+'</td><td>'+esc(p.side||"")+'</td><td>'+usd(p.size_usd)+'</td><td class="'+(v==null?"":cls(v))+'">'+(v==null?"—":sgn(v))+'</td></tr>';}).join("")
 +'</tbody></table></div>';
}
function gb90SummaryCard(j,m,stage){
 const V=(j.ledger_views||{})[m];
 if(!V||V.error)return '<div class="gb90-panel '+(m==="LIVE"?"live":"paper")+'"><div class="gb90-panel-title">'+esc(gb90Label(m))+'</div><div class="gb90-empty">Data unavailable'+(V&&V.error?' ('+esc(V.error)+')':'')+'</div></div>';
 const S=V.summary||{};
 let h='<div class="gb90-panel '+(m==="LIVE"?"live":"paper")+'" data-ledger="'+m+'"><div class="gb90-panel-title">'+gb90Badge({mode:m})+' '+esc(gb90Label(m))+'</div>';
 if(S.empty)h+='<div class="gb90-empty">No '+m+' trades yet</div>';
 const met=(a,b,c)=>gb90Metric(a,b,c);
 if(stage==="poly"){
   const P=S.poly||{},F=((V.fills||{}).poly)||{};
   h+='<div class="gb90-metrics">'+met("Realized P&L",gb90Signed(P.realized_pnl_usd),cls(P.realized_pnl_usd))
    +met("Win rate",gb90Rate(P.win_rate))+met("Closed",gb90Count(P.closed))
    +met("Open",gb90Count(P.open))+met("Open exposure",gb90Money(P.open_exposure_usd))
    +met("Fill rate",gb90Rate(F.fill_rate_pct))+met("Orders",gb90Count(F.filled||0)+" filled / "+gb90Count(F.total_orders||0))
    +met("Pending orders",gb90Count(F.pending||0))+"</div>";
 }else if(stage==="swarm"){
   const sw=V.swarm||{},latest=sw.latest||{};
   const names=Object.keys(latest);
   h+='<div class="gb90-metrics">'+met("Decisions",gb90Count((V.counts||{}).decisions_total))
    +met("Agent messages",gb90Count((V.counts||{}).queue_total))
    +met("Open positions",gb90Count(S.open))+met("Realized P&L",gb90Signed(S.realized_pnl_usd),cls(S.realized_pnl_usd))+"</div>";
   if(names.length)h+='<div class="gb90-scroll"><table class="gb90-table"><thead><tr><th>Mode</th><th>Agent</th><th>Signal</th><th>Market</th><th>Time (CST)</th></tr></thead><tbody>'
    +names.map(n=>{const x=latest[n],p=x.payload||{};return '<tr data-mode="'+m+'"><td>'+gb90Badge(x)+'</td><td>'+esc(n==="PREDICT"?"ORACLE":n)+'</td><td>'+esc(x.topic||"")+'</td><td>'+esc(p.symbol||p.coin||"—")+'</td><td>'+esc(String(x.at||"").slice(5,19))+'</td></tr>';}).join("")
    +'</tbody></table></div>';
   else h+='<div class="gb90-empty">No '+m+' agent signals yet</div>';
 }else if(stage==="intel"){
   const I=(typeof INTEL!=="undefined"&&INTEL)||{};
   const iv=(I.by_mode||{})[m]||(I.ledger_mode===m?{shadow:I.shadow||{},positions:I.positions||[]}:{shadow:{},positions:[]});
   const sh=iv.shadow||{},coins=Object.keys(sh);
   h+='<div class="gb90-metrics">'+met("Open positions",gb90Count(S.open))+met("Open exposure",gb90Money(S.open_exposure_usd))
    +met("Realized P&L",gb90Signed(S.realized_pnl_usd),cls(S.realized_pnl_usd))+met("Agent shadow signals",String(coins.length))+"</div>";
   if(coins.length)h+='<div class="gb90-scroll"><table class="gb90-table"><thead><tr><th>Mode</th><th>Coin</th><th>SHADOW vote</th><th>Time (CST)</th></tr></thead><tbody>'
    +coins.map(c=>'<tr data-mode="'+m+'"><td>'+gb90Badge({mode:m})+'</td><td>'+esc(c)+'</td><td>'+esc(sh[c].vote||"—")+'</td><td>'+esc(String(sh[c].created_at||"").slice(5,19))+'</td></tr>').join("")+'</tbody></table></div>';
   else h+='<div class="gb90-empty">No '+m+' agent intelligence signals yet</div>';
   h+=gb90PositionTable(V.positions||[],m,false);
 }else{
   h+='<div class="gb90-metrics">'+met(m==="LIVE"?"Real pUSD wallet":"Paper equity",gb90Money(S.equity_usd))
    +met(m==="LIVE"?"Realized P&L":"Paper P&L",gb90Signed(S.pnl_usd),cls(S.pnl_usd))
    +met("Win rate",gb90Rate(S.win_rate))+met("Closed",gb90Count(S.closed))
    +met("Open",gb90Count(S.open))+met("Open exposure",gb90Money(S.open_exposure_usd))
    +met("Unrealized P&L",gb90Signed(S.unrealized_pnl_usd),cls(S.unrealized_pnl_usd))
    +met("Max drawdown",usd(S.max_drawdown_usd||0))+"</div>";
   const ps=S.perps||{},ys=S.poly||{};
   h+='<div class="gb90-scroll"><table class="gb90-table"><thead><tr><th>Mode</th><th>Sleeve</th><th>Open</th><th>Exposure</th><th>Closed</th><th>Win rate</th><th>Realized P&amp;L</th></tr></thead><tbody>'
    +[["PERPS",ps],["POLYMARKET",ys]].map(x=>'<tr data-mode="'+m+'"><td>'+gb90Badge({mode:m})+'</td><td>'+x[0]+'</td><td>'+gb90Count(x[1].open)+'</td><td>'+gb90Money(x[1].open_exposure_usd)+'</td><td>'+gb90Count(x[1].closed)+'</td><td>'+gb90Rate(x[1].win_rate)+'</td><td class="'+cls(x[1].realized_pnl_usd)+'">'+gb90Signed(x[1].realized_pnl_usd)+'</td></tr>').join("")
    +'</tbody></table></div>';
   if(gb90Filter==="ALL"&&m==="LIVE"){
     h+='<div class="gb90-sub">LIVE (REAL MONEY) · cumulative realized P&amp;L</div>'+gb90Spark(V.equity_curve,m);
   }
 }
 return h+"</div>";
}
function gb90PolyOrdersHTML(j){
 const modes=gb90Filter==="ALL"?["LIVE","PAPER"]:[gb90Filter];
 return modes.map(m=>{
   const V=(j.ledger_views||{})[m]||{},list=V.poly_orders||[];
   let h='<div class="gb90-panel '+(m==="LIVE"?"live":"paper")+'" data-ledger="'+m+'"><div class="gb90-panel-title">'+gb90Badge({mode:m})+' '+esc(gb90Label(m))+' · Polymarket orders</div>';
   if(!list.length)return h+'<div class="gb90-empty">No '+m+' Polymarket orders yet</div></div>';
   return h+'<div class="gb90-scroll"><table class="gb90-table"><thead><tr><th>Mode</th><th>Time (CST)</th><th>Market</th><th>Status</th><th>Limit</th><th>Size</th></tr></thead><tbody>'
    +list.map(o=>'<tr data-mode="'+m+'"><td>'+gb90Badge(o)+'</td><td>'+esc(String(o.created_at||"").slice(5,19))+'</td><td title="'+esc(o.question||"")+'">'+esc(hudSym(o,true))+'</td><td>'+esc(o.status||"")+'</td><td>'+px(o.limit_price)+'</td><td>'+usd(o.size_usd)+'</td></tr>').join("")
    +'</tbody></table></div></div>';
 }).join("");
}
function gb90RenderTabs(j){
 if(!j||!j.ledger_views)return;
 const modes=gb90Filter==="ALL"?["LIVE","PAPER"]:[gb90Filter];
 ["battlefield","swarm","poly","intel"].forEach(stage=>{
   const pane=$("stage-"+stage);if(!pane)return;
   let host=$("gb90Tab-"+stage);
   if(!host){host=document.createElement("div");host.id="gb90Tab-"+stage;host.className="gb90-tabpanel";pane.insertBefore(host,pane.firstChild);}
   let h='<div class="gb90-pair'+(modes.length===1?" single":"")+'">'+modes.map(m=>gb90SummaryCard(j,m,stage)).join("")+'</div>';
   if(gb90Filter==="ALL"){
     const L=j.ledger_views.LIVE||{};
     if(stage==="battlefield"||stage==="poly"){
       let op=L.positions||[],cl=L.closed_positions||[];
       if(stage==="poly"){op=op.filter(p=>normS(p.sleeve)==="PREDICTION");cl=(L.poly_arena||{}).closed||[];}
       h+='<details class="gb90-details" data-keep="'+stage+'"><summary>'+gb90Badge({mode:"LIVE"})+' LIVE (REAL MONEY) positions and history · '+op.length+' open · '+cl.length+' recent closed</summary>'
        +'<div class="gb90-sub">Open LIVE positions</div>'+gb90PositionTable(op,"LIVE",false)
        +'<div class="gb90-sub">Closed LIVE positions</div>'+gb90PositionTable(cl,"LIVE",true)+'</details>';
     }
     h+='<div class="gb90-note gb90-detailnote">Detailed panels below: '+gb90Badge({mode:"PAPER"})+' PAPER (SIMULATED). Combined lists label each row LIVE or PAPER.</div>';
   }
   // Preserve expanded details across polling updates.
   const old=host.querySelector("details");const wasOpen=!!(old&&old.open);
   if(setElHTML(host,h)&&wasOpen){const d=host.querySelector("details");if(d)d.open=true;}
 });
 const polyPane=$("stage-poly");
 if(polyPane){
   let o=$("gb90PolyOrders");
   if(!o){o=document.createElement("div");o.id="gb90PolyOrders";o.className="gb90-pair";(polyPane.querySelector(".pa-wrap")||polyPane).appendChild(o);}
   o.classList.toggle("single",modes.length===1);
   setElHTML(o,gb90PolyOrdersHTML(j));
 }
}
function gb90ApplyChrome(j){
 const m=gb90Filter;
 document.body.setAttribute("data-ledger",m);
 const live=$("gb90Live"),paper=$("gb90Paper"),bar=$("gb90Bar");
 if(live)live.hidden=m==="PAPER";
 if(paper)paper.hidden=m==="LIVE";
 if(bar)bar.classList.toggle("gb90-single",m!=="ALL");
 const pl=$("gb90PolyLive");if(pl)pl.hidden=m==="PAPER";
 setText("gb90Active",gb90Label(m));
 const title=$("gb90EqTitle");
 if(title)title.textContent=m==="LIVE"?"LIVE (REAL MONEY) · CUMULATIVE REALIZED P&L":"PAPER (SIMULATED) · EQUITY & UNDERWATER DRAWDOWN WAVE";
 const sc=$("gb90ScoreTitle");
 if(sc)sc.textContent=(m==="LIVE"?"LIVE (REAL MONEY)":"PAPER (SIMULATED)")+" SCORECARD BY COIN & SLEEVE";
 document.querySelectorAll(".gb90-shared").forEach(e=>{e.textContent=m==="ALL"?"Shared public market data · trading activity separated into LIVE and PAPER":"Shared public market data · viewing "+gb90Label(m);});
 const detail=m==="ALL"?"PAPER":m;
 document.querySelectorAll("[data-gb90-detail]").forEach(e=>{e.textContent=gb90Label(detail);e.className="gb90-badge "+(detail==="LIVE"?"gb90-live":"gb90-paper");});
}
function gb90Header(j,v){
 const m=gb90Filter;
 const eq=document.querySelector("#kEq"),pn=document.querySelector("#kPnl");
 const el=eq&&eq.parentElement?eq.parentElement.querySelector(".kl"):null;
 const pl=pn&&pn.parentElement?pn.parentElement.querySelector(".kl"):null;
 const sl=$("kSlots"),sll=sl&&sl.parentElement?sl.parentElement.querySelector(".kl"):null;
 if(sl){const base=m==="LIVE"?v:gb90View(j,"PAPER");setText("kSlots",slotInfo(base).label);}
 if(m==="LIVE"){
   const S=v.summary||{};
   if(el)el.textContent="LIVE EQ";
   if(pl)pl.textContent="LIVE P&L";
   if(sll)sll.textContent="LIVE SLOTS";
   const bv=S.equity_by_venue||{};
   const subParts=[];
   if(bv.hyperliquid!=null)subParts.push("HL "+usd(bv.hyperliquid));
   if(bv.polymarket!=null)subParts.push("Poly "+usd(bv.polymarket));
   setText("kEq",gb90Money(S.equity_usd));setText("kEqSub",subParts.length?subParts.join(" · "):"real money");
   setText("kPnl",gb90Signed(S.pnl_usd));setCls("kPnl","kv "+cls(S.pnl_usd));
   $("faucetBox").style.display="none";
 }else{
   if(el)el.textContent="PAPER EQ";
   if(pl)pl.textContent="PAPER P&L";
   if(sll)sll.textContent="PAPER SLOTS";
 }
 // Approval requests are filtered independently of the actual desk controls.
 const ab=$("approvalBanner"),aps=v.pending_approvals||[];
 if(ab){
   if(!aps.length){ab.style.display="none";}
   else{
     ab.style.display="block";
     setHTML(ab,'<div style="font:700 12px var(--mono);color:var(--amb);margin-bottom:6px">⚡ PENDING L1 ENTRY APPROVALS ('+aps.length+")</div>"+aps.map(a=>
       '<div data-mode="'+gb90Mode(a)+'" style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:6px 0;border-top:1px solid rgba(255,255,255,0.08)"><div>'+gb90Badge(a)+' <b>#'+esc(a.id)+"</b> "+sleeve(a.sleeve)+" <b>"+esc(a.symbol)+"</b> "+usd(a.size_usd)+" @ "+px(a.entry_price)+'</div><div style="display:flex;gap:6px"><button class="btn btn-paper" onclick="decideApproval('+Number(a.id)+',\x27APPROVED\x27)">Approve</button><button class="btn btn-kill" onclick="decideApproval('+Number(a.id)+',\x27REJECTED\x27)">Reject</button></div></div>').join(""));
   }
 }
}
function gb90IntelSync(){
 if(typeof INTEL==="undefined"||!INTEL)return;
 const m=gb90Filter==="LIVE"?"LIVE":"PAPER";
 if(INTEL.by_mode&&INTEL.by_mode[m]){INTEL.shadow=INTEL.by_mode[m].shadow||{};INTEL.shadow_mode=m;}
}
(function(){
 const main=$("gb90Global");if(!main||typeof main.cloneNode!=="function")return;
 const floating=main.cloneNode(true);
 floating.id="gb90Floating";floating.hidden=true;
 floating.querySelectorAll("[id]").forEach(e=>{if(e.id==="gb90Active")e.id="gb90FloatingActive";else e.removeAttribute("id");});
 document.body.appendChild(floating);
 function sync(){
   const r=main.getBoundingClientRect();
   floating.hidden=r.bottom>0;
   if(!floating.hidden){
     const a=floating.querySelector("#gb90FloatingActive");if(a)a.textContent=gb90Label(gb90Filter);
     floating.querySelectorAll("[data-gb90]").forEach(b=>{const on=b.getAttribute("data-gb90")===gb90Filter;b.classList.toggle("on",on);b.setAttribute("aria-pressed",on?"true":"false");});
   }
 }
 window.addEventListener("scroll",sync,{passive:true});
 window.addEventListener("resize",sync,{passive:true});
 document.addEventListener("click",()=>setTimeout(sync,0));
})();
function gb90Changed(){
 const x=window.scrollX,y=window.scrollY;
 const inner=[];document.querySelectorAll(".feed-scroll,.gb90-scroll,.q-term").forEach(e=>inner.push([e,e.scrollTop,e.scrollLeft]));
 gb90IntelSync();
 if(LAST)render(LAST);
 if(typeof REPORTS!=="undefined"&&REPORTS){rpSelId=null;rpSig="";
   if(REPORTS.mode&&REPORTS.mode!==gb90Filter&&!(REPORTS.by_mode)){
     REPORTS={ok:true,mode:gb90Filter,roster:[],history:[],total_runs:0};
   }
   renderReports();}
 if(ui.stage==="reports")refreshReports();
 QUANT=null;
 gb90QuantLoading();
 if(ui.stage==="quant")refreshQuant();
 if(ui.stage==="intel"&&typeof INTEL!=="undefined"&&INTEL){renderIntel();renderIntel46();if(intelView==="poly")renderPolyIntel();}
 inner.forEach(a=>{if(a[0].isConnected){a[0].scrollTop=a[1];a[0].scrollLeft=a[2];}});
 if(window.scrollX!==x||window.scrollY!==y)window.scrollTo(x,y);
}
function gb98gDrift(j){const D=j.drift_guards||{};
 const one=(x,label)=>{if(!x||x.multiplier==null)return label+" unknown";return label+" "+esc(x.state)+" "+Number(x.multiplier).toFixed(2)+"× ("+esc(x.n_trades)+" closed)";};
 const html="<b>DRIFT GUARD</b>"+["LIVE","PAPER"].map(m=>{const d=D[m]||{};return '<div><b>'+m+"</b> · "+one(d.poly,"Polymarket")+" · "+one(d.perps,"Perps")+"</div>";}).join("");
 ["gb98gDriftSwarm","gb98gDriftPoly"].forEach(id=>setHTML(id,html));}
function render(j){LAST=j;_safeR("drift guards",()=>gb98gDrift(j));gb90Resolve(j);gb90IntelSync();const v=gb90View(j);_safeR("ledger",()=>gb90Render(j));_safeR("top",()=>{renderTop(j);if(j.ledger_views)gb90Header(j,v);});_safeR("gb53",()=>renderGb53(v));_safeR("ledger tabs",()=>gb90RenderTabs(j));_safeR("battlefield",()=>renderBattlefield(v));_safeR("chart",()=>{if(gb90Filter==="LIVE"&&!(v.equity_curve||[]).length){panelDataUnchanged("equity",["LIVE-empty"]);curvePts=[];setHTML("chart",'<text x="410" y="95" text-anchor="middle" fill="#6ee7b7" font-family="monospace" font-size="12">No LIVE trades yet</text>');setText("eqMeta","LIVE · no closed trades");}else renderChart(v.equity_curve||[],gb90Filter==="LIVE"?0:((j.risk||{}).PAPER_STARTING_EQUITY_USD||0));});if(ui.stage==="swarm")_safeR("swarm",()=>renderSwarm(v));_safeR("poly",()=>renderPoly(v));_safeR("killfeed",()=>renderKillFeed(v));_safeR("dispatches",()=>renderDispatches(v));_safeR("deck",()=>renderDeck(v));}
function tick(){try{gb53TickClock();}catch(e){}if(!lastOk)return;const s=Math.round((Date.now()-lastOk)/1000);if($("livedot").classList.contains("off"))return;setText("updated","1s LIVE · "+(s<=1?"just now":s+"s ago"));}
let refreshBusy=false;
async function refresh(){if(refreshBusy)return;refreshBusy=true;try{const r=await fetch("/api/state",{cache:"no-store"});if(!r.ok)throw 0;const j=await r.json();render(j);lastOk=Date.now();$("livedot").classList.remove("off");tick();}catch(e){$("livedot").classList.add("off");setText("updated","Reconnecting…");}finally{refreshBusy=false;}}
let statePollTimer=null;const STATE_POLL_MS=2000;function stopStatePoll(){if(statePollTimer){clearInterval(statePollTimer);statePollTimer=null;}}function startStatePoll(){stopStatePoll();if(document.hidden)return;statePollTimer=setInterval(refresh,STATE_POLL_MS);}document.addEventListener("visibilitychange",()=>{if(document.hidden){stopStatePoll();}else{refresh();startStatePoll();}});refresh();startStatePoll();setInterval(tick,1000);
</script><div id="qLightbox" class="q-lb" hidden aria-hidden="true">
  <div class="q-lb-backdrop" data-qlb-close="1"></div>
  <div class="q-lb-panel" role="dialog" aria-modal="true" aria-labelledby="qLbTitle">
    <div class="q-lb-head"><div><span id="qLbTitle">QUANT CHART</span><small id="qLbSub">Expanded view · live data · Esc or ✕ to close</small></div><button type="button" class="q-lb-x" id="qLbClose" data-qlb-close="1" aria-label="Close expanded chart" title="Close (Esc)">✕</button></div>
    <div id="qLbBody" class="q-lb-body"></div>
  </div>
</div>
</body></html>
"""



# ------------------------------------------------------------------ GB-27 Intel
def _build_intel_base():
    """Serve the latest intel_snapshot.json written by desk.py's Intel loop (no network)."""
    path = os.path.join(BASE, "intel_snapshot.json")
    try:
        with open(path, encoding="utf-8") as f:
            snap = json.load(f)
    except FileNotFoundError:
        return {"ok": False, "error": "Intel snapshot not written yet (desk Intel loop warming up)", "coins": {},
                "polymarket": build_poly_intel_view(), "fundamentals": _build_fundamentals_intel()}
    except Exception as e:
        return {"ok": False, "error": "Intel snapshot unreadable: %s" % type(e).__name__, "coins": {},
                "polymarket": build_poly_intel_view(), "fundamentals": _build_fundamentals_intel()}
    now = time.time()
    gen = snap.get("generated_at")
    snap["age_sec"] = round(now - gen, 1) if isinstance(gen, (int, float)) else None
    snap["stale"] = snap["age_sec"] is None or snap["age_sec"] > 120
    for c in (snap.get("coins") or {}).values():
        ts = c.get("ts")
        c["age_sec"] = round(now - ts, 1) if isinstance(ts, (int, float)) else None
        c["fresh"] = c["age_sec"] is not None and c["age_sec"] <= 120
    shadow = {}
    try:
        conn = db.connect()
        try:
            for r in conn.execute("SELECT payload_json, created_at FROM queue_messages WHERE topic='shadow.view'"
                                  " AND sleeve='PERPS' ORDER BY id DESC LIMIT 400"):
                try:
                    p = json.loads(r["payload_json"])
                except Exception:
                    continue
                sym = p.get("symbol")
                if sym and sym not in shadow:
                    shadow[sym] = {"vote": p.get("vote"), "long_whales": p.get("long_whales"),
                                   "short_whales": p.get("short_whales"), "why": p.get("why"),
                                   "created_at": r["created_at"]}
        finally:
            conn.close()
    except Exception:
        pass
    snap["shadow"] = shadow
    snap["ok"] = True
    snap["polymarket"] = build_poly_intel_view()
    snap["fundamentals"] = _build_fundamentals_intel()
    return snap


def build_intel(mode=None):
    """Public market intelligence is shared; agent signals and held positions are per ledger."""
    import quant_telemetry
    selected = quant_telemetry.parse_view_mode(mode, default="ALL")
    snap = _build_intel_base()
    views = {}
    conn = None
    try:
        conn = ro_connect()
        for m in ("PAPER", "LIVE"):
            gb90_scope(conn, m)
            shadow = {}
            if table_exists(conn, "queue_messages"):
                for r in conn.execute("SELECT payload_json, created_at FROM queue_messages WHERE topic='shadow.view'"
                                      " AND sleeve='PERPS' ORDER BY id DESC LIMIT 400"):
                    try:
                        p = json.loads(r["payload_json"])
                    except Exception:
                        continue
                    if not isinstance(p, dict):
                        continue
                    sym = p.get("symbol")
                    if sym and sym not in shadow:
                        shadow[sym] = {"vote": p.get("vote"), "long_whales": p.get("long_whales"),
                                       "short_whales": p.get("short_whales"), "why": p.get("why"),
                                       "created_at": r["created_at"], "mode": m}
            held = []
            if table_exists(conn, "positions"):
                held = rows(conn, "SELECT id, symbol, sleeve, side, size_usd, mode FROM positions"
                                  " WHERE status='OPEN' ORDER BY id")
                for h in held:
                    h["mode"] = m
            views[m] = {"mode": m, "shadow": shadow, "positions": held}
    except Exception as e:
        snap["ledger_error"] = type(e).__name__
    finally:
        if conn is not None:
            conn.close()
    snap["market_data_shared"] = True
    snap["ledger_mode"] = selected
    if selected == "ALL":
        snap["by_mode"] = views
        snap["shadow"] = (views.get("PAPER") or {}).get("shadow", {})
        snap["shadow_mode"] = "PAPER"
    else:
        v = views.get(selected) or {"shadow": {}, "positions": []}
        snap["shadow"] = v["shadow"]
        snap["shadow_mode"] = selected
        snap["positions"] = v["positions"]
    return snap


def build_poly_intel_view():
    """GB-32: Polymarket Intel written by prediction_poly.py each scan (file read only, no network)."""
    empty = {"ok": False, "markets": [], "markets_count": 0, "ready_count": 0, "aligned_count": 0,
             "vetoed_count": 0, "avg_spread_cents": None, "total_clob_depth_usd": None, "age_sec": None,
             "stale": True}
    path = os.environ.get("TIMELESS_POLY_INTEL_SNAPSHOT") or os.path.join(BASE, "poly_intel_snapshot.json")
    try:
        with open(path, encoding="utf-8") as f:
            snap = json.load(f)
    except FileNotFoundError:
        empty["error"] = "Polymarket Intel not written yet (ORACLE scan warming up)"
        return empty
    except Exception as e:
        empty["error"] = "Polymarket Intel unreadable: %s" % type(e).__name__
        return empty
    if not isinstance(snap, dict):
        empty["error"] = "Polymarket Intel unreadable"
        return empty
    out = dict(empty)
    out.update(snap)
    if not isinstance(out.get("markets"), list):
        out["markets"] = []
    ts = out.get("ts")
    out["age_sec"] = round(time.time() - ts, 1) if isinstance(ts, (int, float)) else None
    out["stale"] = out["age_sec"] is None or out["age_sec"] > 90
    out["ok"] = True
    return out


# ------------------------------------------------------------------ GB-73: [5] REPORTS tab data
REPORTS_CACHE_TTL = 5.0  # seconds; /api/reports reuses one serialized response
_reports_cache_lock = threading.Lock()
_reports_cache = {"at": 0.0, "raw": None, "gz": None}
_reports_mode_cache = {}

REPORT_ROSTER = [
    {"key": "hourly_chief", "name": "Hourly Chief Status Report", "short": "HOURLY",
     "schedule": "Every hour 8:00 AM–10:00 PM CST; every hour 24h while LIVE", "destination": "Chief Telegram (chief.py)", "status": "ENABLED"},
    {"key": "pulse_4h", "name": "4-Hour Operative & Loss Pulse", "short": "4H PULSE",
     "schedule": "Every 4 hours (8 AM, 12 PM, 4 PM, 8 PM CST; quiet if 0 losses)",
     "destination": "Chief Telegram (Telegram)", "status": "ENABLED"},
    {"key": "daily_post_mortem", "name": "Daily Operative & Loss Post-Mortem", "short": "DAILY",
     "schedule": "Daily 9:00 PM CST", "destination": "Chief Telegram (Telegram)", "status": "ENABLED"},
    {"key": "morning_research", "name": "Morning Research Brief", "short": "MORNING",
     "schedule": "Weekdays 8:00 AM CST", "destination": "Chief Telegram (Telegram)", "status": "ENABLED"},
    {"key": "poly_4h_shadow_review", "name": "Polymarket 4H 3-Day Shadow Review", "short": "4H SHADOW",
     "schedule": "One-off Dec 28, 2026 12:00 PM CST", "destination": "assistant chat (poly_4h_shadow_log)",
     "status": "SCHEDULED — Dec 28 12:00 PM CST"},
    {"key": "web3_weekly_audit", "name": "Web3 Weekly Leak & Edge Audit", "short": "WEB3 AUDIT",
     "schedule": "Sun 7:00 PM CST", "destination": "assistant chat + Reports tab", "status": "ENABLED"},
    {"key": "hip3_2day_shadow_review", "name": "HIP-3 2-Day US-Session Shadow Review", "short": "HIP-3 SHADOW",
     "schedule": "Once Tue Dec 29 3:15 PM CST", "destination": "assistant chat + Reports tab",
     "status": "SCHEDULED — Tue Dec 29 3:15 PM CST"},
]


def _gb90_reports_one(mode, history_limit=60):
    """GB-73/GB-90: roster of scheduled reports + report runs for one ledger (read-only)."""
    out = {"ok": True, "generated_at": db.ts(), "timezone": "CST (UTC-6)", "roster": [], "history": [],
           "total_runs": 0, "table_ready": False, "mode": mode}
    counts, latest = {}, {}
    conn = None
    try:
        conn = ro_connect()
        try:
            all_runs = rows(conn, "SELECT * FROM report_runs ORDER BY id DESC")
            out["table_ready"] = True
            selected = []
            for r in all_runs:
                m = gb90_report_mode(r)
                shared = gb97_shared_report(r)
                if m != mode and not shared:
                    continue
                d = {k: r.get(k) for k in ("id", "report_key", "report_name", "generated_at", "window_label",
                                           "status", "delivery_channels", "summary_text", "metrics_json")}
                d["mode"] = mode if shared else m
                if shared:
                    d["shared_ledgers"] = True
                if d.get("report_key") == "morning_brief":
                    d["report_key"] = "morning_research"
                selected.append(d)
            out["total_runs"] = len(selected)
            out["shared_runs"] = sum(1 for r in selected if r.get("shared_ledgers"))
            for r in selected:
                key = r["report_key"]
                counts[key] = counts.get(key, 0) + 1
                if key not in latest:
                    latest[key] = {"id": r["id"], "generated_at": r["generated_at"], "status": r["status"], "mode": mode}
            out["history"] = selected[:int(history_limit)]
        except sqlite3.OperationalError:
            pass  # table not created yet
        if "hourly_chief" not in latest:
            try:
                gb90_scope(conn, mode)
                ev = conn.execute("SELECT created_at, detail FROM events WHERE kind='HOURLY_REPORT'"
                                  " ORDER BY id DESC LIMIT 1").fetchone()
                if ev is not None:
                    latest["hourly_chief"] = {"generated_at": ev["created_at"], "status": "SENT", "id": None, "mode": mode}
            except sqlite3.OperationalError:
                pass
    except Exception as e:
        out["ok"] = False
        out["error"] = type(e).__name__
    finally:
        if conn is not None:
            conn.close()
    if "morning_research" not in latest:
        try:
            import quant_telemetry
            bp = os.path.join(BASE, "journal", "latest_brief.json")
            if os.path.exists(bp):
                with open(bp, encoding="utf-8") as f:
                    b = json.load(f)
                bm = quant_telemetry.explicit_ledger_mode(b) or "PAPER"
                if bm == mode:
                    latest["morning_research"] = {"generated_at": b.get("run_at") or b.get("date"),
                                               "status": "ON DISK", "id": None, "mode": bm}
        except Exception:
            pass
    for item in REPORT_ROSTER:
        d = dict(item)
        lr = latest.get(item["key"]) or {}
        d["runs"] = counts.get(item["key"], 0)
        d["last_run_at"] = lr.get("generated_at")
        d["last_status"] = lr.get("status")
        d["last_run_id"] = lr.get("id")
        d["mode"] = mode
        out["roster"].append(d)
    return out


def gb97_shared_report(r):
    """Local reports contain separately labeled LIVE and PAPER sections."""
    try:
        m = json.loads(r.get("metrics_json") or "{}")
        return isinstance(m, dict) and m.get("shared_ledgers") is True
    except (ValueError, TypeError, AttributeError):
        return False


def build_reports(history_limit=60, mode=None):
    import quant_telemetry
    selected = quant_telemetry.parse_view_mode(mode, default="ALL")
    if selected != "ALL":
        return _gb90_reports_one(selected, history_limit)
    paper = _gb90_reports_one("PAPER", history_limit)
    live = _gb90_reports_one("LIVE", history_limit)
    out = dict(paper)
    out.update(ok=bool(paper["ok"] and live["ok"]), mode="ALL", separated=True,
               history=sorted(paper["history"] + [r for r in live["history"] if not r.get("shared_ledgers")],
                              key=lambda r: r.get("id") or 0, reverse=True),
               total_runs=paper["total_runs"] + live["total_runs"] - live.get("shared_runs", 0),
               table_ready=bool(paper["table_ready"] or live["table_ready"]),
               by_mode={"PAPER": paper, "LIVE": live})
    return out


def cached_reports_payload(mode=None):
    """Return (raw_json_bytes, gzip_bytes) for /api/reports, cached separately per mode."""
    import quant_telemetry
    selected = quant_telemetry.parse_view_mode(mode, default="ALL")
    with _reports_cache_lock:
        cache = _reports_cache if selected == "ALL" else _reports_mode_cache.setdefault(
            selected, {"at": 0.0, "raw": None, "gz": None})
        now = time.monotonic()
        if cache["raw"] is not None and (now - cache["at"]) < REPORTS_CACHE_TTL:
            return cache["raw"], cache["gz"]
    raw = json.dumps(build_reports(mode=selected), default=str).encode("utf-8")
    gz = gzip.compress(raw, compresslevel=6)
    with _reports_cache_lock:
        cache["at"] = time.monotonic()
        cache["raw"] = raw
        cache["gz"] = gz
    return raw, gz


# ------------------------------------------------------------------ GB-83: [6] QUANT tab data (read-only)
# Measurement / display only. Every number comes from db.sqlite, intel_snapshot.json,
# poly_intel_snapshot.json, quant_telemetry (scorecard) or the public Polymarket CLOB book.
# Nothing here writes to the DB, reads .env, or touches trading logic.
import random as _q83_random

QUANT_CACHE_TTL = 4.5          # seconds; /api/quant reuses one serialized response
QUANT_CLOB_TTL = 10.0          # seconds; public CLOB books refreshed in the background at most this often
QUANT_CLOB_TIMEOUT = 1.5       # seconds per public book request (background thread only)
QUANT_CLOB_MAX_TOKENS = 24
QUANT_MC_PATHS = 500
QUANT_MC_HORIZON = 30
_quant_cache_lock = threading.Lock()
_quant_cache = {"at": 0.0, "raw": None, "gz": None, "builds": 0}
_quant_mc_lock = threading.Lock()
_quant_mc_cache = {"key": None, "value": None, "computes": 0}
_quant_mc_live_cache = {"key": None, "value": None, "computes": 0}
_quant_mode_cache = {}
_quant_clob_lock = threading.Lock()
_quant_clob = {"books": {}, "at": 0.0, "tokens": [], "busy": False, "last_error": None, "fetches": 0}


def _q83_num(v):
    try:
        if v is None:
            return None
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    except Exception:
        return None


def _q83_round(v, d=4):
    f = _q83_num(v)
    return None if f is None else round(f, d)


def _q83_epoch(s):
    """Parse desk timestamps like '2026-12-26 15:04:02 UTC-6' (CST) to epoch seconds."""
    if not s:
        return None
    try:
        txt = str(s).strip()
        m = re.match(r"(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)", txt)
        if not m:
            return None
        dt = datetime.strptime(m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M:%S")
        from datetime import timezone, timedelta
        off = -6
        mo = re.search(r"UTC([+-]\d{1,2})", txt)
        if mo:
            off = int(mo.group(1))
        elif txt.endswith("Z") or "UTC" in txt:
            off = 0 if (txt.endswith("Z") or txt.rstrip().endswith("UTC")) else -6
        return dt.replace(tzinfo=timezone(timedelta(hours=off))).timestamp()
    except Exception:
        return None


def _q83_cst(s):
    """'HH:MM:SS' CST from a desk timestamp string."""
    if not s:
        return None
    m = re.search(r"(\d\d:\d\d:\d\d)", str(s))
    return m.group(1) if m else str(s)


def _q83_read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _q83_risk_label(market_mode):
    mm = str(market_mode or "").upper()
    if mm == "NO_BUYS":
        return "NO_BUYS"
    if mm in ("CAREFUL", "ELEVATED"):
        return "ELEVATED"
    if mm == "CALM":
        return "NORMAL"
    return mm or "UNKNOWN"


_Q83_VOTE_RE = re.compile(r"\b(HOUND|VAULT|FLASH|SHADOW|ALARM|CASHOUT|ECHO|CHIEF|INTEL)=(LONG|SHORT|ABSTAIN)\b")


def _q83_latest_votes(conn, max_age_s=6 * 3600):
    """Latest BRAIN vote tally per PERPS symbol from decision text (read-only)."""
    out = {}
    if not table_exists(conn, "decisions"):
        return out
    now = time.time()
    for d in rows(conn, "SELECT id, created_at, symbol, action, reason FROM decisions WHERE sleeve='PERPS'"
                       " AND reason LIKE '%HOUND=%' ORDER BY id DESC LIMIT 1500"):
        sym = str(d.get("symbol") or "").upper()
        if not sym or sym in out:
            continue
        votes = dict(_Q83_VOTE_RE.findall(d.get("reason") or ""))
        if not votes:
            continue
        ep = _q83_epoch(d.get("created_at"))
        age = (now - ep) if ep else None
        if age is not None and age > max_age_s:
            out[sym] = None  # too old: mark seen so older rows are not used
            continue
        out[sym] = {"at": d.get("created_at"), "age_s": round(age, 1) if age is not None else None,
                    "action": d.get("action"), "votes": votes,
                    "long": sum(v == "LONG" for v in votes.values()),
                    "short": sum(v == "SHORT" for v in votes.values()),
                    "abstain": sum(v == "ABSTAIN" for v in votes.values())}
    return {k: v for k, v in out.items() if v}


def _q83_latest_hound(conn):
    out = {}
    if not table_exists(conn, "queue_messages"):
        return out
    for r in rows(conn, "SELECT created_at, topic, payload_json FROM queue_messages WHERE sender='HOUND'"
                        " ORDER BY id DESC LIMIT 400"):
        try:
            p = json.loads(r.get("payload_json") or "{}")
        except Exception:
            continue
        sym = str((p or {}).get("symbol") or "").upper()
        if not sym or sym in out:
            continue
        out[sym] = {"at": r.get("created_at"), "topic": r.get("topic"), "direction": p.get("direction"),
                    "ratio": _q83_round(p.get("ratio"), 3)}
    return out


def q83_score_ladder(conn, market_mode):
    snap = _q83_read_json(os.path.join(BASE, "intel_snapshot.json")) or {}
    coins = snap.get("coins") if isinstance(snap.get("coins"), dict) else {}
    order = snap.get("coins_order") if isinstance(snap.get("coins_order"), list) else list(coins.keys())
    gen = _q83_num(snap.get("generated_at"))
    votes = _q83_latest_votes(conn)
    hound = _q83_latest_hound(conn)
    risk_label = _q83_risk_label(market_mode)
    now = time.time()
    items = []
    for coin in order:
        c = coins.get(coin)
        if not isinstance(c, dict):
            continue
        p = _q83_num(c.get("pressure"))
        ts = _q83_num(c.get("ts"))
        book = c.get("book") if isinstance(c.get("book"), dict) else {}
        flow = c.get("flow") if isinstance(c.get("flow"), dict) else {}
        comp = c.get("pressure_components") if isinstance(c.get("pressure_components"), dict) else {}
        v = votes.get(str(coin).upper())
        h = hound.get(str(coin).upper())
        direction = "FLAT"
        if p is not None:
            direction = "LONG" if p >= 0.25 else ("SHORT" if p <= -0.25 else "FLAT")
        items.append({
            "coin": coin,
            "score": None if p is None else round(max(0.0, min(100.0, 50.0 + 50.0 * p)), 1),
            "pressure": _q83_round(p, 4),
            "lean": c.get("lean"),
            "direction": direction,
            "mark": _q83_num(c.get("mark")),
            "funding_annual_pct": _q83_round(c.get("funding_annual_pct"), 2),
            "oi_change_pct": _q83_round(c.get("oi_change_pct"), 3),
            "book_imbalance": _q83_round(book.get("imbalance"), 4),
            "flow_imbalance": _q83_round(flow.get("imbalance"), 4),
            "components": {k: _q83_round(comp.get(k), 4) for k in ("book", "flow", "premium", "funding") if k in comp},
            "age_s": round(now - ts, 1) if ts else None,
            "votes": v,
            "hound": h,
            "risk": risk_label,
        })
    items.sort(key=lambda x: (x["score"] is None, -(x["score"] or 0.0)))
    for i, it in enumerate(items):
        it["rank"] = i + 1
    return {"coins": items, "count": len(items), "risk": risk_label, "market_mode": market_mode,
            "snapshot_age_s": round(now - gen, 1) if gen else None,
            "score_formula": "score = 50 + 50 x Intel pressure (-1..1); 50 = neutral, >50 = LONG lean, <50 = SHORT lean",
            "note": None if items else "0 rows yet (intel_snapshot.json has no coins)"}


def _q83_fetch_clob_book(token_id, timeout=QUANT_CLOB_TIMEOUT):
    """Public read-only Polymarket CLOB book. Returns {'bids': [(px, sz)], 'asks': [(px, sz)]} or None."""
    try:
        import urllib.parse
        import urllib.request
        url = "https://clob.polymarket.com/book?" + urllib.parse.urlencode({"token_id": str(token_id)})
        req = urllib.request.Request(url, headers={"User-Agent": "timeless-desk-dashboard", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        if not isinstance(d, dict):
            return None

        def lv(side, reverse):
            out = []
            for x in d.get(side) or []:
                try:
                    px, sz = float(x["price"]), float(x["size"])
                except Exception:
                    continue
                if 0.0 < px < 1.0 and sz > 0:
                    out.append((px, sz))
            out.sort(key=lambda t: t[0], reverse=reverse)
            return out[:5]
        return {"bids": lv("bids", True), "asks": lv("asks", False), "at": time.time()}
    except Exception as e:
        return {"error": type(e).__name__}


def _q83_clob_worker(tokens):
    try:
        from concurrent.futures import ThreadPoolExecutor
        wanted = list(tokens[:QUANT_CLOB_MAX_TOKENS])
        with ThreadPoolExecutor(max_workers=6) as pool:
            fetched = list(pool.map(_q83_fetch_clob_book, wanted))
        for tok, res in zip(wanted, fetched):
            with _quant_clob_lock:
                _quant_clob["fetches"] += 1
                if res and "error" not in res:
                    _quant_clob["books"][tok] = res
                    _quant_clob["last_error"] = None
                elif res:
                    _quant_clob["last_error"] = res.get("error")
    finally:
        with _quant_clob_lock:
            # Drop expired markets' books so the cache does not grow forever.
            current = set(_quant_clob.get("tokens") or [])
            for old in list(_quant_clob["books"]):
                if old not in current:
                    _quant_clob["books"].pop(old, None)
            _quant_clob["busy"] = False
            _quant_clob["at"] = time.monotonic()


def _q83_clob_refresh_async(tokens):
    tokens = [t for t in tokens if t]
    with _quant_clob_lock:
        _quant_clob["tokens"] = tokens
        if not tokens or _quant_clob["busy"]:
            return
        if _quant_clob["at"] and (time.monotonic() - _quant_clob["at"]) < QUANT_CLOB_TTL:
            return
        _quant_clob["busy"] = True
    threading.Thread(target=_q83_clob_worker, args=(list(tokens),), daemon=True, name="gb83-clob").start()


def q83_poly_depth(conn):
    snap = build_poly_intel_view()
    markets = [m for m in (snap.get("markets") or []) if isinstance(m, dict)]
    tok_by_slug = {}
    if table_exists(conn, "prediction_fast_markets"):
        for r in rows(conn, "SELECT slug, up_token, down_token FROM prediction_fast_markets"):
            if r.get("slug"):
                tok_by_slug[r["slug"]] = [r.get("up_token"), r.get("down_token")]
    # token ids recorded by the desk for the same market slug (orders / positions / 4H shadow log)
    for tbl, slug_col, side_col in (("prediction_poly_orders", "slug", "direction"),
                                    ("prediction_poly_positions", "slug", "direction"),
                                    ("poly_4h_shadow_log", "market_slug", "side")):
        if not table_exists(conn, tbl):
            continue
        try:
            for r in rows(conn, "SELECT %s AS slug, %s AS side, token_id FROM %s WHERE token_id IS NOT NULL"
                                % (slug_col, side_col, tbl)):
                if not r.get("slug") or not r.get("token_id"):
                    continue
                pair = tok_by_slug.setdefault(r["slug"], [None, None])
                idx = 0 if str(r.get("side") or "").upper().startswith("UP") else 1
                if not pair[idx]:
                    pair[idx] = r["token_id"]
        except sqlite3.OperationalError:
            continue
    out = []
    tokens = []
    for m in markets:
        slug = m.get("slug")
        up_tok, down_tok = tok_by_slug.get(slug, (None, None))
        # GB-96: the scanner now publishes token ids for every current market.
        up_tok = m.get("up_token") or up_tok
        down_tok = m.get("down_token") or down_tok
        for t in (up_tok, down_tok):
            if t and str(t) not in tokens:
                tokens.append(str(t))
        sides = m.get("sides") if isinstance(m.get("sides"), dict) else {}
        best = str(m.get("best_side") or "").upper() or None
        bs = sides.get(best) if best and isinstance(sides.get(best), dict) else {}
        bid = _q83_num(bs.get("bid")) if bs else None
        ask = _q83_num(bs.get("ask")) if bs else None
        if bid is None and best:
            bid = _q83_num(m.get(best.lower() + "_bid"))
        if ask is None and best:
            ask = _q83_num(m.get(best.lower() + "_ask"))
        mid = (bid + ask) / 2.0 if (bid is not None and ask is not None) else None
        spread_pct = ((ask - bid) / mid * 100.0) if (mid and bid is not None and ask is not None) else None
        tf = str(m.get("tf") or "").lower()
        band = snap.get("band_15m") if tf == "15m" else snap.get("band")
        out.append({
            "coin": m.get("coin"), "tf": tf, "slug": slug, "question": m.get("question"),
            "t_left_sec": _q83_round(m.get("t_left_sec"), 0),
            "best_side": best,
            "bid": _q83_round(bid, 4), "ask": _q83_round(ask, 4), "mid": _q83_round(mid, 4),
            "spread_cents": _q83_round(m.get("spread_cents"), 2),
            "spread_pct": _q83_round(spread_pct, 2),
            "p_est": _q83_round(bs.get("fair") if bs else None, 4),
            "edge_pct": _q83_round(bs.get("edge_pct") if bs else m.get("edge_pct"), 3),
            "stressed_edge_pct": _q83_round(bs.get("stressed_edge_pct") if bs else m.get("stressed_edge_pct"), 3),
            "in_band": bool(bs.get("in_band")) if bs else bool(m.get("in_band")),
            "gate": bs.get("gate") if bs else None,
            "liquidity_usd": _q83_round(m.get("liquidity_usd"), 2),
            "volume_usd": _q83_round(m.get("volume_usd"), 2),
            "up": {"bid": _q83_round(m.get("up_bid"), 4), "ask": _q83_round(m.get("up_ask"), 4),
                   "bid_usd": _q83_round(m.get("up_bid_usd"), 2), "ask_usd": _q83_round(m.get("up_ask_usd"), 2)},
            "down": {"bid": _q83_round(m.get("down_bid"), 4), "ask": _q83_round(m.get("down_ask"), 4),
                     "bid_usd": _q83_round(m.get("down_bid_usd"), 2), "ask_usd": _q83_round(m.get("down_ask_usd"), 2)},
            "clob_pressure": _q83_round(m.get("clob_pressure"), 4),
            "oracle_status": m.get("oracle_status"), "oracle_reason": m.get("oracle_reason"),
            "band": band,
            "_up_tok": str(up_tok) if up_tok else None, "_down_tok": str(down_tok) if down_tok else None,
        })
    _q83_clob_refresh_async(tokens)
    with _quant_clob_lock:
        books = dict(_quant_clob["books"])
        clob_err = _quant_clob["last_error"]
        clob_at = _quant_clob["at"]
    live = 0
    for o in out:
        depth = {}
        for side, key in (("up", "_up_tok"), ("down", "_down_tok")):
            b = books.get(o.get(key)) if o.get(key) else None
            if b:
                depth[side] = {"bids": [[round(p, 4), round(s, 2)] for p, s in b["bids"]],
                               "asks": [[round(p, 4), round(s, 2)] for p, s in b["asks"]],
                               "age_s": round(time.time() - b["at"], 1)}
        o.pop("_up_tok", None)
        o.pop("_down_tok", None)
        o["clob"] = depth or None
        o["clob_source"] = "clob" if depth else "snapshot"
        if depth:
            live += 1
    return {"markets": out, "count": len(out), "clob_live_count": live,
            "band": snap.get("band"), "band_15m": snap.get("band_15m"),
            "snapshot_age_s": snap.get("age_sec"), "snapshot_ok": bool(snap.get("ok")),
            "tokens_known": len(tokens), "clob_error": clob_err,
            "clob_refreshed_age_s": round(time.monotonic() - clob_at, 1) if clob_at else None,
            "note": None if out else "0 rows yet (Polymarket Intel snapshot has no markets)"}


def _q83_sleeve_label(p, poly_tf):
    if str(p.get("sleeve") or "").upper() != "PREDICTION":
        return "PERPS"
    tf = poly_tf.get(p.get("id"))
    if not tf:
        m = re.match(r"poly-[a-z0-9]+-(\w+?)-", str(p.get("symbol") or ""), re.I)
        tf = m.group(1) if m else None
    return ("POLY " + str(tf).upper()) if tf else "POLY"


def q83_trade_tape(conn, limit=40):
    ex_clause = db.excluded_bug_clause(conn)
    poly_tf = {}
    for tbl in ("prediction_poly_positions", "prediction_fast_positions"):
        if table_exists(conn, tbl):
            for r in rows(conn, "SELECT position_id, timeframe FROM %s" % tbl):
                if r.get("timeframe"):
                    poly_tf[r["position_id"]] = r["timeframe"]
    closed = rows(conn, "SELECT * FROM positions WHERE status='CLOSED'" + gb90_paper_clause(conn) + ex_clause +
                        " ORDER BY COALESCE(closed_at,'') DESC, id DESC LIMIT ?", (int(limit),))
    opened = rows(conn, "SELECT * FROM positions WHERE status='OPEN'" + gb90_paper_clause(conn) + " ORDER BY id DESC")
    now = time.time()
    tape = []
    for p in opened + closed:
        is_open = p.get("status") == "OPEN"
        t0 = _q83_epoch(p.get("filled_at") or p.get("opened_at"))
        t1 = now if is_open else _q83_epoch(p.get("closed_at"))
        hold = round((t1 - t0) / 60.0, 1) if (t0 and t1 and t1 >= t0) else None
        pnl = unrealized(p) if is_open else _q83_num(p.get("pnl_usd"))
        tape.append({
            "id": p.get("id"), "mode": gb90_mode(p.get("mode")), "status": p.get("status"), "sleeve": _q83_sleeve_label(p, poly_tf),
            "symbol": p.get("symbol"), "side": p.get("side"),
            "entry_price": _q83_num(p.get("entry_price")), "size_usd": _q83_round(p.get("size_usd"), 2),
            "pnl_usd": _q83_round(pnl, 4), "pnl_kind": "unrealized" if is_open else "realized",
            "hold_min": hold,
            "opened_at": p.get("opened_at"), "closed_at": p.get("closed_at"),
            "t": (p.get("opened_at") if is_open else p.get("closed_at")),
            "t_cst": _q83_cst(p.get("opened_at") if is_open else p.get("closed_at")),
            "t_epoch": t0 if is_open else _q83_epoch(p.get("closed_at")),
            "exit_reason": (p.get("exit_reason") or "")[:120] if not is_open else None,
        })
    tape = tape[:int(limit)] if len(tape) > limit else tape
    return {"fills": tape, "count": len(tape), "open_count": sum(1 for t in tape if t["status"] == "OPEN"),
            "closed_count": sum(1 for t in tape if t["status"] == "CLOSED"),
            "note": None if tape else "0 rows yet"}


def _q83_pct(sorted_vals, q):
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def _q83_max_dd(curve):
    peak, mdd = None, 0.0
    for v in curve:
        peak = v if peak is None else max(peak, v)
        mdd = max(mdd, peak - v)
    return mdd


def q83_monte_carlo(conn):
    ex_clause = db.excluded_bug_clause(conn)
    closed = rows(conn, "SELECT id, sleeve, pnl_usd, closed_at FROM positions WHERE status='CLOSED'" + gb90_paper_clause(conn) + ex_clause +
                        " ORDER BY COALESCE(closed_at,''), id")
    pnls = [float(r.get("pnl_usd") or 0.0) for r in closed]
    n = len(pnls)
    last_id = closed[-1]["id"] if closed else None
    selected = gb90_selected(conn)
    key = (n, last_id, round(sum(pnls), 6))
    cache = _quant_mc_cache if selected == "PAPER" else _quant_mc_live_cache
    with _quant_mc_lock:
        if cache["key"] == key and cache["value"] is not None:
            return cache["value"]
    cum, run = [], 0.0
    for x in pnls:
        run += x
        cum.append(round(run, 4))
    wins = sum(1 for x in pnls if x > 0)
    mean = (sum(pnls) / n) if n else None
    sd = None
    if n >= 2:
        sd = (sum((x - mean) ** 2 for x in pnls) / (n - 1)) ** 0.5
    sharpe = (mean / sd) if (sd and sd > 0) else None
    srt = sorted(pnls)
    out = {
        "sample_n": n, "last_closed_id": last_id, "paths": QUANT_MC_PATHS, "horizon": QUANT_MC_HORIZON,
        "seed_key": "%d:%s" % (n, last_id),
        "cum_pnl": cum,
        "cum_ids": [r["id"] for r in closed],
        "total_pnl_usd": round(run, 4) if n else None,
        "win_rate": round(wins / n, 4) if n else None,
        "wins": wins, "losses": n - wins,
        "sharpe_per_trade": round(sharpe, 4) if sharpe is not None else None,
        "max_hist_dd_usd": round(_q83_max_dd(cum), 4) if n else None,
        "var95_trade_usd": round(-_q83_pct(srt, 0.05), 4) if n else None,
        "fan": None, "terminal": None,
    }
    if n == 0:
        out["note"] = "0 rows yet (no clean closed trades)"
    else:
        rng = _q83_random.Random("gb83|%d|%s" % (n, last_id))
        start = cum[-1]
        cols = [[] for _ in range(QUANT_MC_HORIZON + 1)]
        cols[0] = [start] * QUANT_MC_PATHS
        term_pnl, path_dd = [], []
        for _ in range(QUANT_MC_PATHS):
            eq, peak, mdd, s = start, start, 0.0, 0.0
            for k in range(1, QUANT_MC_HORIZON + 1):
                x = pnls[rng.randrange(n)]
                eq += x
                s += x
                peak = max(peak, eq)
                mdd = max(mdd, peak - eq)
                cols[k].append(eq)
            term_pnl.append(s)
            path_dd.append(mdd)
        fan = {q: [] for q in ("p05", "p25", "p50", "p75", "p95")}
        for k in range(QUANT_MC_HORIZON + 1):
            c = sorted(cols[k])
            for q, qq in (("p05", 0.05), ("p25", 0.25), ("p50", 0.50), ("p75", 0.75), ("p95", 0.95)):
                fan[q].append(round(_q83_pct(c, qq), 4))
        tp = sorted(term_pnl)
        dd = sorted(path_dd)
        out["fan"] = fan
        out["start_cum_pnl"] = round(start, 4)
        out["terminal"] = {
            "p05": round(_q83_pct(tp, 0.05), 4), "p50": round(_q83_pct(tp, 0.50), 4),
            "p95": round(_q83_pct(tp, 0.95), 4),
            "prob_loss": round(sum(1 for x in term_pnl if x < 0) / len(term_pnl), 4),
            "var95_horizon_usd": round(-_q83_pct(tp, 0.05), 4),
            "dd95_usd": round(_q83_pct(dd, 0.95), 4),
            "dd_median_usd": round(_q83_pct(dd, 0.50), 4),
        }
        out["note"] = ("bootstrap of the next %d trades from %d real clean closed-trade PnLs; "
                       "recomputed only when a trade closes" % (QUANT_MC_HORIZON, n))
    with _quant_mc_lock:
        out["mode"] = selected
        cache["key"] = key
        cache["value"] = out
        _quant_mc_cache["computes"] += 1
    return out


def q83_terminal(conn, limit=40):
    ev = []
    if table_exists(conn, "decisions"):
        for d in rows(conn, "SELECT * FROM decisions ORDER BY id DESC LIMIT ?",
                      (int(limit),)):
            ev.append({"src": "BRAIN" if d.get("sleeve") == "PERPS" else "ORACLE", "kind": "decision",
                       "at": d.get("created_at"), "tag": d.get("action"), "symbol": d.get("symbol"),
                       "sleeve": d.get("sleeve"), "msg": (d.get("reason") or "")[:260], "_id": d.get("id"), "mode": d.get("mode") or "PAPER"})
    if table_exists(conn, "events"):
        for e in rows(conn, "SELECT * FROM events ORDER BY id DESC LIMIT ?", (int(limit),)):
            ev.append({"src": "DESK", "kind": "event", "at": e.get("created_at"), "tag": e.get("kind"),
                       "symbol": None, "sleeve": None, "msg": (e.get("detail") or "")[:260], "_id": e.get("id"), "mode": e.get("mode") or "PAPER"})
    if table_exists(conn, "queue_messages"):
        for q in rows(conn, "SELECT * FROM queue_messages"
                            " WHERE topic IN ('hound.flag','shadow.view','vault.verdict','market.mode')"
                            " ORDER BY id DESC LIMIT ?", (int(limit),)):
            try:
                p = json.loads(q.get("payload_json") or "{}")
            except Exception:
                p = {}
            if not isinstance(p, dict):
                p = {}
            bits = []
            for k in ("symbol", "direction", "vote", "verdict", "mode", "ratio"):
                if p.get(k) is not None:
                    val = p.get(k)
                    bits.append("%s=%s" % (k, round(val, 3) if isinstance(val, float) else val))
            ev.append({"src": q.get("sender"), "kind": "signal", "at": q.get("created_at"), "tag": q.get("topic"),
                       "symbol": p.get("symbol"), "sleeve": q.get("sleeve"), "msg": " ".join(bits)[:260],
                       "_id": q.get("id"), "mode": q.get("mode") or "PAPER"})
    ev.sort(key=lambda x: (str(x.get("at") or ""), x.get("_id") or 0), reverse=True)
    ev = ev[:int(limit)]
    for e in ev:
        e["t_cst"] = _q83_cst(e.get("at"))
        e.pop("_id", None)
    return {"lines": ev, "count": len(ev), "note": None if ev else "0 rows yet"}


def q83_kpis(conn, mc):
    st = dict(conn.execute("SELECT * FROM desk_state WHERE id=1").fetchone() or {})
    eq = _q83_num(st.get("equity_usd"))
    try:
        faucet = float(db.paper_faucet_total(conn) or 0.0)
    except Exception:
        faucet = 0.0
    opens = rows(conn, "SELECT * FROM positions WHERE status='OPEN'" + gb90_paper_clause(conn))
    perps_exp = sum(float(p.get("size_usd") or 0.0) * (p["remaining_frac"] if p.get("remaining_frac") is not None else 1.0)
                    for p in opens if p.get("sleeve") != "PREDICTION")
    poly_exp = sum(float(p.get("size_usd") or 0.0) * (p["remaining_frac"] if p.get("remaining_frac") is not None else 1.0)
                   for p in opens if p.get("sleeve") == "PREDICTION")
    mm = st.get("market_mode")
    return {
        "mode": st.get("mode"),
        "equity_usd": round(eq, 2) if eq is not None else None,
        "paper_pnl_usd": round(eq - float(risk.PAPER_STARTING_EQUITY_USD) - faucet, 2) if eq is not None else None,
        "sharpe_per_trade": mc.get("sharpe_per_trade"),
        "win_rate": mc.get("win_rate"),
        "closed_n": mc.get("sample_n"),
        "regime": mm,
        "risk": _q83_risk_label(mm),
        "open_exposure_usd": round(perps_exp + poly_exp, 2),
        "perps_exposure_usd": round(perps_exp, 2),
        "poly_exposure_usd": round(poly_exp, 2),
        "open_positions": len(opens),
    }


def _gb90_build_quant_one(mode):
    import quant_telemetry
    out = {"ok": True, "generated_at": db.ts(), "timezone": "CST (UTC-6)", "measurement_only": True,
           "mode": mode, "mode_label": "LIVE (REAL MONEY)" if mode == "LIVE" else "PAPER (SIMULATED)"}
    conn = None
    try:
        conn = ro_connect()
        gb90_scope(conn, mode)
        st = dict(conn.execute("SELECT market_mode FROM desk_state WHERE id=1").fetchone() or {})
        mm = st.get("market_mode")
        try:
            mc = q83_monte_carlo(conn)
        except Exception as e:
            mc = {"error": type(e).__name__, "sample_n": 0}
        out["monte_carlo"] = mc
        for key, fn in (("kpis", lambda: q83_kpis(conn, mc)),
                        ("score_ladder", lambda: q83_score_ladder(conn, mm)),
                        ("poly_depth", lambda: q83_poly_depth(conn)),
                        ("trade_tape", lambda: q83_trade_tape(conn)),
                        ("terminal", lambda: q83_terminal(conn))):
            try:
                out[key] = fn()
            except Exception as e:
                out[key] = {"error": type(e).__name__}
        try:
            out["quant_telemetry"] = quant_telemetry.compute_quant_metrics(conn, mode=mode)
        except Exception as e:
            out["quant_telemetry"] = {"error": type(e).__name__}
        fm = (out.get("quant_telemetry") or {}).get("fill_markouts") or {}
        if isinstance(out.get("kpis"), dict):
            out["kpis"]["fill_markouts_rows"] = fm.get("total", 0) if isinstance(fm, dict) else 0
            ab = (out.get("quant_telemetry") or {}).get("perps_alpha_beta") or {}
            out["kpis"]["alpha_pnl_usd"] = ab.get("alpha_pnl_usd") if isinstance(ab, dict) else None
            out["kpis"]["beta_pnl_usd"] = ab.get("btc_beta_pnl_usd") if isinstance(ab, dict) else None
        npos = conn.execute("SELECT COUNT(*) FROM positions WHERE 1=1" + db.excluded_bug_clause(conn)).fetchone()[0]
        ntr = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] if table_exists(conn, "trades") else 0
        out["position_count"] = npos
        out["trade_count"] = ntr
        out["empty"] = npos == 0 and ntr == 0
        out["empty_message"] = ("No %s trades yet" % mode) if out["empty"] else None
        k = out.get("kpis")
        if isinstance(k, dict) and "error" not in k:
            k["mode"] = mode
            if mode == "LIVE":
                wallet = gb90_wallet_snapshot().get("wallet_pusd")
                _live_st = conn.execute("SELECT * FROM main.desk_state WHERE id=1").fetchone()
                wallet = gb96_live_equity(conn, dict(_live_st) if _live_st is not None else {}, wallet)[0]
                realized = conn.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM positions WHERE status='CLOSED'"
                                        + db.excluded_bug_clause(conn)).fetchone()[0]
                k.update(equity_usd=round(float(wallet), 2) if wallet is not None else None,
                         paper_pnl_usd=None, live_pnl_usd=round(float(realized or 0.0), 2),
                         pnl_usd=round(float(realized or 0.0), 2))
            else:
                k["pnl_usd"] = k.get("paper_pnl_usd")
        for key in ("score_ladder", "poly_depth"):
            if isinstance(out.get(key), dict):
                out[key]["market_data_shared"] = True
                out[key]["mode"] = mode
    except Exception as e:
        out["ok"] = False
        out["error"] = type(e).__name__
    finally:
        if conn is not None:
            conn.close()
    out["monte_carlo_computes"] = _quant_mc_cache["computes"]
    return out


def build_quant(mode=None):
    """Default PAPER. ALL returns two independently computed, labeled ledgers."""
    import quant_telemetry
    selected = quant_telemetry.parse_view_mode(mode, default="PAPER")
    if selected != "ALL":
        return _gb90_build_quant_one(selected)
    paper = _gb90_build_quant_one("PAPER")
    live = _gb90_build_quant_one("LIVE")
    # Compatibility fields describe PAPER only and are explicitly labeled; no combined totals.
    out = dict(paper)
    out.update(ok=bool(paper.get("ok") and live.get("ok")), mode="ALL", mode_label="ALL (SEPARATED)",
               separated=True, primary_mode="PAPER", by_mode={"PAPER": paper, "LIVE": live})
    return out


def cached_quant_payload(mode=None):
    """Return (raw_json_bytes, gzip_bytes) for /api/quant, cached separately for each mode."""
    import quant_telemetry
    selected = quant_telemetry.parse_view_mode(mode, default="PAPER")
    with _quant_cache_lock:
        cache = _quant_cache if selected == "PAPER" else _quant_mode_cache.setdefault(
            selected, {"at": 0.0, "raw": None, "gz": None, "builds": 0})
        now = time.monotonic()
        if cache["raw"] is not None and (now - cache["at"]) < QUANT_CACHE_TTL:
            return cache["raw"], cache["gz"]
    raw = json.dumps(build_quant(selected), default=str).encode("utf-8")
    gz = gzip.compress(raw, compresslevel=6)
    with _quant_cache_lock:
        cache["at"] = time.monotonic()
        cache["raw"] = raw
        cache["gz"] = gz
        cache["builds"] += 1
    return raw, gz


class Handler(BaseHTTPRequestHandler):
    server_version = "TimelessDeskDashboard/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype, extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            pass

    def _send_json_bytes(self, code, raw, gz=None):
        headers = {"Vary": "Accept-Encoding"}
        body = raw
        if gz is not None and client_accepts_gzip(self.headers.get("Accept-Encoding")):
            body = gz
            headers["Content-Encoding"] = "gzip"
        elif client_accepts_gzip(self.headers.get("Accept-Encoding")):
            body = gzip.compress(raw, compresslevel=6)
            headers["Content-Encoding"] = "gzip"
        self._send(code, body, "application/json; charset=utf-8", headers)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, default=str), "application/json; charset=utf-8")

    def _local_host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._local_host_ok():
            return self._json(403, {"ok": False, "error": "local only"})
        path = self.path.split("?")[0]
        try:
            if path == "/":
                return self._send(200, HTML, "text/html; charset=utf-8")
            if path in ("/api/state", "/api/intel", "/api/reports", "/api/quant"):
                from urllib.parse import parse_qs, urlsplit
                import quant_telemetry
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                requested = query.get("mode", [None])[-1]
                default_mode = "PAPER" if path == "/api/quant" else "ALL"
                try:
                    selected = quant_telemetry.parse_view_mode(requested, default=default_mode)
                except ValueError:
                    return self._json(400, {"ok": False, "error": "mode must be PAPER, LIVE or ALL"})
                if path == "/api/state":
                    raw, gz = cached_state_payload()
                    if selected != "ALL":
                        projected = gb90_state_for_mode(json.loads(raw.decode("utf-8")), selected)
                        return self._json(500 if projected.get("error") else 200, projected)
                    return self._send_json_bytes(200, raw, gz)
                if path == "/api/intel":
                    raw = json.dumps(build_intel(selected), default=str).encode("utf-8")
                    return self._send_json_bytes(200, raw)
                if path == "/api/reports":
                    raw, gz = cached_reports_payload(selected)
                    return self._send_json_bytes(200, raw, gz)
                raw, gz = cached_quant_payload(selected)  # GB-83: [6] QUANT tab (read-only, cached)
                return self._send_json_bytes(200, raw, gz)
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            return self._json(404, {"ok": False, "error": "not found"})
        except Exception as e:
            return self._json(500, {"ok": False, "error": type(e).__name__})

    def do_POST(self):
        if not self._local_host_ok() or self.headers.get("X-Timeless-Desk") != "1":
            return self._json(403, {"ok": False, "error": "local dashboard only"})
        invalidate_state_cache()
        path = self.path.split("?")[0]
        try:
            if path == "/api/kill":
                return self._json(200, do_kill())
            if path == "/api/restart":
                return self._json(200, do_restart())
            if path in ("/api/paper_settle", "/api/live_settle"):  # GB-52 / GB-98
                try:
                    ln = min(int(self.headers.get("Content-Length") or 0), 4096)
                    raw = self.rfile.read(ln) if ln > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                    if not isinstance(body, dict):
                        body = {}
                except Exception:
                    return self._json(400, {"ok": False, "error": "Invalid JSON body"})
                code, payload = do_live_settle(body) if path == "/api/live_settle" else do_paper_settle(body)
                return self._json(code, payload)
            if path == "/api/scorecard/reset-baseline":
                return self._json(200, do_reset_baseline())
            if path in ("/api/entries/pause", "/api/entries/resume", "/api/pause", "/api/toggle_pause",
                        "/api/flat", "/api/flatten"):
                try:
                    ln = int(self.headers.get("Content-Length") or 0)
                    if ln < 0 or ln > 4096:
                        raise ValueError("invalid body length")
                    raw = self.rfile.read(ln) if ln > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                    if not isinstance(body, dict):
                        raise ValueError("body must be an object")
                    scope = body.get("scope", "ALL")
                    if not isinstance(scope, str) or scope.strip().upper() not in ("LIVE", "PAPER", "ALL"):
                        raise ValueError("scope must be LIVE, PAPER or ALL")
                    scope = scope.strip().upper()
                except Exception:
                    return self._json(400, {"ok": False, "error": "Invalid request; scope must be LIVE, PAPER or ALL"})
                if path in ("/api/flat", "/api/flatten"):
                    code, res = do_flat(scope)
                elif path in ("/api/entries/pause",):
                    code, res = do_set_entries_paused(True, scope)
                elif path == "/api/entries/resume":
                    code, res = do_set_entries_paused(False, scope)
                else:
                    if "paused" in body and path == "/api/pause":
                        if not isinstance(body["paused"], bool):
                            return self._json(400, {"ok": False, "error": "paused must be true or false"})
                        code, res = do_set_entries_paused(body["paused"], scope)
                    else:
                        conn = db.connect()
                        try:
                            ps = db.pause_state(conn)
                        finally:
                            conn.close()
                        key = {"LIVE": "live_paused", "PAPER": "paper_paused", "ALL": "paused"}[scope]
                        code, res = do_set_entries_paused(not bool(ps[key]), scope)
                invalidate_state_cache()
                return self._json(code, res)
            if path.startswith("/api/approvals/") and path.endswith("/decide"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[2].isdigit():
                    ln = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(min(ln, 8192)) if ln > 0 else b"{}"
                    try:
                        body = json.loads(raw.decode("utf-8") or "{}")
                    except Exception:
                        body = {}
                    code, res = do_decide_approval(int(parts[2]), body)
                    return self._json(code, res)
            if path == "/api/paper/faucet":
                try:
                    ln = min(int(self.headers.get("Content-Length") or 0), 4096)
                    raw = self.rfile.read(ln) if ln > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                    if not isinstance(body, dict):
                        body = {}
                except Exception:
                    return self._json(400, {"ok": False, "error": "Invalid JSON body"})
                code, payload = do_paper_faucet(body)
                return self._json(code, payload)
            if path == "/api/poly_preflight":
                code, payload = gb91_poly_preflight()
                return self._json(code, payload)
            if path in ("/api/mode", "/api/poly_mode", "/api/mode/prepare"):
                try:
                    ln = min(int(self.headers.get("Content-Length") or 0), 4096)
                    raw = self.rfile.read(ln) if ln > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    return self._json(400, {"ok": False, "error": "Invalid JSON body"})
                if path == "/api/poly_mode":
                    code, payload = do_set_poly_mode(body)
                elif path == "/api/mode/prepare":
                    code, payload = gb91_prepare_mode(body)
                else:
                    code, payload = gb91_dispatch_mode(body)
                invalidate_state_cache()
                return self._json(code, payload)
            return self._json(404, {"ok": False, "error": "not found"})
        except Exception as e:
            return self._json(500, {"ok": False, "error": type(e).__name__})


def do_set_entries_paused(paused, scope="ALL"):
    conn = db.connect()
    try:
        if scope == "ALL":
            db.set_entries_paused(conn, paused, by="dashboard")
        else:
            db.set_scoped_entries_paused(conn, scope, paused, by="dashboard")
        ps = db.pause_state(conn)
        label = "All" if scope == "ALL" else scope
        return 200, dict(ps, ok=True, scope=scope, entries_paused=bool(ps["paused"]),
                         message=("%s new entries PAUSED. Open stops stay active." % label) if paused
                         else ("%s new entries RESUMED." % label))
    finally:
        conn.close()


def do_flat(scope="ALL"):
    conn = db.connect()
    try:
        if scope != "ALL":
            res = killswitch.flatten_scoped(conn, scope, reason="Flatten %s from Dashboard UI" % scope, by="dashboard")
            return (200 if res.get("ok") else 502), res
        res = killswitch.flatten_all(conn, reason="Flatten All from Dashboard UI", by="dashboard")
        res["message"] = "Flattened %d position(s) · cancelled %d order(s) · realized $%+.2f" % (
            len(res.get("closed") or []), res.get("cancelled", 0), res.get("total_pnl_usd", 0.0))
        return 200, res
    finally:
        conn.close()


def do_decide_approval(approval_id, body):
    dec = str((body or {}).get("decision") or "").strip().upper()
    if dec not in ("APPROVED", "REJECTED"):
        return 400, {"ok": False, "error": "decision must be APPROVED or REJECTED"}
    conn = db.connect()
    try:
        res = db.decide_pending_approval(conn, approval_id, dec, decided_by="dashboard")
        if res is None:
            return 404, {"ok": False, "error": "Approval #%s not found" % approval_id}
        if not res.get("ok"):
            return 409, res
        res["message"] = "Approval #%d marked %s" % (res["id"], res["status"])
        return 200, res
    finally:
        conn.close()


def do_paper_faucet(body):
    """GB-17: PAPER-only faucet. db.paper_faucet enforces the PAPER guard (403 otherwise)."""
    conn = db.connect()
    try:
        return db.paper_faucet(conn, (body or {}).get("action"), (body or {}).get("amount"))
    finally:
        conn.close()


def _gb52_paper_locks(conn):
    """GB-52: True only when the desk is fully PAPER-locked.
    risk.py has no PAPER_ONLY constant, so the PAPER_ONLY lock is read from prediction_poly.py
    (same source the Risk Guardrails panel shows). LIVE_MAX_USD is checked both in runtime
    desk_state and in .env / process env. Any unreadable value fails closed."""
    try:
        if hasattr(risk, "PAPER_ONLY") and getattr(risk, "PAPER_ONLY") is not True:
            return False, "risk.PAPER_ONLY is not True"
        if _gb49_src_const("prediction_poly.py", "PAPER_ONLY", lambda s: s == "True") is not True:
            return False, "PAPER_ONLY lock is not True"
        # raw desk_state values (db.get_runtime_mode normalises LIVE+$0 back to PAPER, so read raw)
        st = db.state(conn)
        mode = str((st["mode"] if st is not None else "PAPER") or "PAPER").strip().upper()
        if mode != "PAPER":
            return False, "desk mode is %s" % mode
        if float((st["live_max_usd"] if st is not None else 0.0) or 0.0) != 0.0:
            return False, "runtime LIVE_MAX_USD is not 0"
        env_live = _gb49_env_flag("LIVE_MAX_USD")
        if env_live not in (None, ""):
            try:
                if float(env_live) != 0.0:
                    return False, "env LIVE_MAX_USD is not 0"
            except Exception:
                return False, "env LIVE_MAX_USD unreadable"
        if _gb49_env_flag("MODE") not in (None, "", "PAPER", "paper"):
            return False, "env MODE is not PAPER"
        return True, ""
    except Exception as e:
        return False, "lock check failed: %s" % type(e).__name__


def do_paper_settle(body):
    """GB-52: queue a manual PAPER exit for ONE open PAPER Perps position.
    Only publishes a flash.exit message (same path ALARM / CASHOUT use); FLASH closes it at the
    live mark on its next 0.5s step. Never writes positions / trades / desk_state itself.
    GB-63: an open PAPER Polymarket (PREDICTION) position is closed directly here instead
    (see _gb63_settle_poly); the Perps path below is unchanged."""
    raw = (body or {}).get("position_id")
    if isinstance(raw, bool):
        return 400, {"ok": False, "error": "position_id must be an integer"}
    try:
        if isinstance(raw, float) and not raw.is_integer():
            raise ValueError
        pid = int(raw)
    except Exception:
        return 400, {"ok": False, "error": "position_id must be an integer"}
    if pid <= 0:
        return 400, {"ok": False, "error": "position_id must be a positive integer"}
    conn = db.connect()
    try:
        pre = conn.execute("SELECT sleeve, mode FROM positions WHERE id=?", (pid,)).fetchone()
        if pre is None:
            return 404, {"ok": False, "error": "Position #%d not found" % pid}
        if str(pre["mode"] or "PAPER").strip().upper() != "PAPER":
            return 403, {"ok": False, "error": "Refused: position #%d is not PAPER (use /api/live_settle)" % pid}
        if str(pre["sleeve"] or "").upper() == "PREDICTION":
            return _gb63_settle_poly(conn, pid)
        conn.execute("BEGIN IMMEDIATE")
        try:
            pos = conn.execute("SELECT id, symbol, side, sleeve, mode, status FROM positions WHERE id=?",
                               (pid,)).fetchone()
            if pos is None:
                conn.execute("ROLLBACK")
                return 404, {"ok": False, "error": "Position #%d not found" % pid}
            if str(pos["status"] or "").upper() != "OPEN":
                conn.execute("ROLLBACK")
                return 409, {"ok": False, "error": "Position #%d is %s, not OPEN" % (pid, pos["status"])}
            if str(pos["sleeve"] or "").upper() != "PERPS":
                conn.execute("ROLLBACK")
                return 403, {"ok": False, "error": "Refused: only PERPS positions can be settled here"}
            if str(pos["mode"] or "PAPER").strip().upper() != "PAPER":
                conn.execute("ROLLBACK")
                return 403, {"ok": False, "error": "Refused: position #%d is not PAPER" % pid}
            for r in conn.execute("SELECT payload_json FROM queue_messages WHERE topic='flash.exit' AND processed=0"):
                try:
                    p = json.loads(r["payload_json"] or "{}")
                except Exception:
                    continue
                try:
                    if int(p.get("position_id")) == pid:
                        conn.execute("ROLLBACK")
                        return 200, {"ok": True, "already_queued": True, "position_id": pid, "symbol": pos["symbol"]}
                except Exception:
                    continue
            db.publish(conn, "DASHBOARD", "flash.exit", "PERPS",
                       {"position_id": pid, "fraction": 1.0, "reason": "manual settle from dashboard"})
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        return 200, {"ok": True, "queued": True, "position_id": pid, "symbol": pos["symbol"]}
    finally:
        conn.close()


# ---------------------------------------------------------------- GB-63: PAPER Polymarket settle
_GB63_POLY_RE = re.compile(r"^poly-(BTC|ETH|SOL|XRP)-(15M|1H|4H)-(UP|DOWN)$")
_GB63_EXIT_REASON = "MANUAL_SETTLE: Paper Settle from Dashboard UI"


def _gb63_poly_best_bid(token_id, timeout=4.0):
    """Read-only public Polymarket CLOB book -> best bid (same ordering as prediction_poly.fetch_clob_book).
    Returns None when unavailable. Never places, cancels or signs anything."""
    if not token_id:
        return None
    try:
        import urllib.parse
        import urllib.request
        url = "https://clob.polymarket.com/book?" + urllib.parse.urlencode({"token_id": str(token_id)})
        req = urllib.request.Request(url, headers={"User-Agent": "timeless-desk-dashboard", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        bids = []
        for x in (d.get("bids") or []) if isinstance(d, dict) else []:
            try:
                bids.append(float(x["price"]))
            except Exception:
                continue
        bids = [b for b in bids if 0.0 < b < 1.0]
        return max(bids) if bids else None
    except Exception:
        return None


def _gb63_poly_fee_rate(conn, pid):
    """fee_rate stored on the Polymarket position meta; DEFAULT_FEE_RATE (0.07) fallback, read from source."""
    try:
        if table_exists(conn, "prediction_poly_positions"):
            m = conn.execute("SELECT fee_rate FROM prediction_poly_positions WHERE position_id=?", (pid,)).fetchone()
            if m is not None and m["fee_rate"] is not None:
                return max(0.0, float(m["fee_rate"]))
    except Exception:
        pass
    v = _gb49_src_const("prediction_poly.py", "DEFAULT_FEE_RATE", float)
    return v if v is not None else 0.07


def _gb63_settle_poly(conn, pid):
    """GB-63: close ONE open PAPER Polymarket position now, at the live best bid (fallback: the last
    best bid PREDICT recorded in positions.last_price). PAPER accounting mirrors
    prediction.close_paper(): gross = (exit/entry - 1) * size * remaining_frac, exit fee = Polymarket
    taker fee (rate * p * (1-p) per share, the market-sell-at-bid convention), equity += gross - fee.
    The close is one atomic transaction guarded by WHERE status='OPEN' AND mode='PAPER' AND
    sleeve='PREDICTION', so a second click or PREDICT's expiry settlement (close_paper uses the same
    status='OPEN' guard) can never close or count it twice. Automated Hold-to-Expiry is untouched."""
    pos0 = conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
    if pos0 is None:
        return 404, {"ok": False, "error": "Position #%d not found" % pid}
    if str(pos0["status"] or "").upper() != "OPEN":
        return 409, {"ok": False, "error": "Position #%d is %s, not OPEN" % (pid, pos0["status"])}
    if str(pos0["mode"] or "PAPER").strip().upper() != "PAPER":
        return 403, {"ok": False, "error": "Refused: position #%d is not PAPER" % pid}
    if not _GB63_POLY_RE.match(str(pos0["symbol"] or "")):
        return 403, {"ok": False, "error": "Refused: #%d is not a Polymarket 15m/1h/4h position" % pid}
    live_bid = _gb63_poly_best_bid(pos0["mint"])  # network outside the write lock
    conn.execute("BEGIN IMMEDIATE")
    try:
        ok, why = _gb52_paper_locks(conn)
        if not ok:
            conn.execute("ROLLBACK")
            return 403, {"ok": False, "error": "Refused: desk is not PAPER-locked (%s)" % why}
        pos = conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        if pos is None:
            conn.execute("ROLLBACK")
            return 404, {"ok": False, "error": "Position #%d not found" % pid}
        if str(pos["status"] or "").upper() != "OPEN":
            conn.execute("ROLLBACK")
            return 409, {"ok": False, "error": "Position #%d is %s, not OPEN" % (pid, pos["status"])}
        if str(pos["sleeve"] or "").upper() != "PREDICTION":
            conn.execute("ROLLBACK")
            return 403, {"ok": False, "error": "Refused: position #%d is not PREDICTION" % pid}
        if str(pos["mode"] or "PAPER").strip().upper() != "PAPER":
            conn.execute("ROLLBACK")
            return 403, {"ok": False, "error": "Refused: position #%d is not PAPER" % pid}
        if live_bid is not None:
            px, src = float(live_bid), "live best bid"
        elif pos["last_price"] is not None and 0.0 <= float(pos["last_price"]) <= 1.0:
            px, src = float(pos["last_price"]), "last recorded best bid"
        else:
            conn.execute("ROLLBACK")
            return 409, {"ok": False, "error": "No live bid or recorded mark price for #%d; nothing was changed" % pid}
        entry = float(pos["entry_price"] or 0.0)
        if entry <= 0:
            conn.execute("ROLLBACK")
            return 409, {"ok": False, "error": "Position #%d has no entry price; nothing was changed" % pid}
        frac = float(pos["remaining_frac"]) if pos["remaining_frac"] is not None else 1.0
        part = float(pos["size_usd"] or 0.0) * frac
        shares = part / entry
        rate = _gb63_poly_fee_rate(conn, pid)
        fee = max(0.0, shares) * rate * max(0.0, min(1.0, px)) * (1.0 - max(0.0, min(1.0, px)))
        gross = (px / entry - 1.0) * part
        realized = float(pos["realized_usd"] or 0.0) + gross - fee
        now = db.ts()
        cur = conn.execute(
            "UPDATE positions SET status='CLOSED', closed_at=?, pnl_usd=?, realized_usd=?, remaining_frac=0.0,"
            " exit_reason=?, last_price=?, fees_usd=COALESCE(fees_usd, 0) + ?"
            " WHERE id=? AND status='OPEN' AND UPPER(COALESCE(mode,'PAPER'))='PAPER' AND UPPER(sleeve)='PREDICTION'",
            (now, realized, realized, _GB63_EXIT_REASON, px, float(fee), pid))
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return 409, {"ok": False, "error": "Position #%d was already closed; nothing was changed" % pid}
        conn.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd,"
                     " slippage_pct, mode, note) VALUES (?,?,?,?, 'SELL', 'EXIT', ?,?,?, NULL, 'PAPER', ?)",
                     (now, pid, "PREDICTION", pos["symbol"], px, part, fee,
                      "%s: sold at %s %.3f (entry %.3f), taker fee $%.4f" % (_GB63_EXIT_REASON, src, px, entry, fee)))
        conn.execute("UPDATE desk_state SET equity_usd=equity_usd+? WHERE id=1", (gross - fee,))
        if realized < 0:
            conn.execute("INSERT INTO lessons (created_at, sleeve, symbol, lesson, check_rule) VALUES (?,?,?,?,?)",
                         (now, "PREDICTION", pos["symbol"],
                          "Loss %.2f USD on PREDICTION %s (%s)" % (realized, pos["symbol"], _GB63_EXIT_REASON),
                          "token:%s" % (pos["mint"] or pos["symbol"])))
        db.event(conn, "PAPER_SETTLE", "Dashboard PAPER settle #%d %s at %s %.3f, pnl %+.2f USD, fee $%.4f"
                 % (pid, pos["symbol"], src, px, realized, fee))
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    db.decide(conn, "PREDICTION", pos["symbol"], "EXIT", "%s @ %.4f, pnl %.2f USD (PAPER) | manual dashboard settle at %s"
              % (_GB63_EXIT_REASON, px, realized, src))
    eq = db.state(conn)["equity_usd"]
    return 200, {"ok": True, "settled": True, "position_id": pid, "sleeve": "PREDICTION", "symbol": pos["symbol"],
                 "exit_price": px, "price_source": src, "fee_usd": fee, "pnl_usd": realized,
                 "equity_usd": eq, "closed_at": now}


def do_reset_baseline():
    """Move the PAPER scorecard baseline to now. Never deletes or changes any trade / position row."""
    conn = db.connect()
    try:
        val = db.set_strategy_baseline(conn)
    finally:
        conn.close()
    return {"ok": True, "strategy_baseline_at": val,
            "message": "PAPER baseline reset to %s. No history was deleted." % val}


def _watch_parent(ppid):
    """Exit if the supervisor that started us is gone (e.g. force-stopped on Windows)."""
    while True:
        time.sleep(2)
        if os.getppid() != ppid:
            os._exit(0)


def main():
    _migration_conn = db.connect()
    try:
        db.ensure_pause_columns(_migration_conn)
    finally:
        _migration_conn.close()
    if poly_live_exec is not None:
        poly_live_exec.migrate_runtime_state()  # GB-91: idempotent; preserves existing Polymarket mode
    if os.environ.get("TIMELESS_DASHBOARD_WATCH_PARENT") == "1":
        threading.Thread(target=_watch_parent, args=(os.getppid(),), daemon=True).start()
    try:
        srv = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as e:
        print("dashboard could not bind %s:%d (%s)" % (HOST, PORT, e), flush=True)
        sys.exit(1)
    srv.daemon_threads = True
    print("Timeless Desk dashboard on http://%s:%d" % (HOST, PORT), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def do_live_settle(body):
    """GB-98: Manual LIVE settle for ONE open LIVE Perps or LIVE Polymarket position."""
    raw = (body or {}).get("position_id")
    if isinstance(raw, bool):
        return 400, {"ok": False, "error": "position_id must be an integer"}
    try:
        if isinstance(raw, float) and not raw.is_integer():
            raise ValueError
        pid = int(raw)
    except Exception:
        return 400, {"ok": False, "error": "position_id must be an integer"}
    if pid <= 0:
        return 400, {"ok": False, "error": "position_id must be a positive integer"}
    conn = db.connect()
    try:
        pos = conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        if pos is None:
            return 404, {"ok": False, "error": "Position #%d not found" % pid}
        if str(pos["status"] or "").upper() != "OPEN":
            return 409, {"ok": False, "error": "Position #%d is %s, not OPEN" % (pid, pos["status"])}
        if str(pos["mode"] or "PAPER").strip().upper() != "LIVE":
            return 403, {"ok": False, "error": "Refused: position #%d is not LIVE" % pid}
        sleeve = str(pos["sleeve"] or "").upper()
        if sleeve == "PERPS":
            for r in conn.execute("SELECT payload_json FROM queue_messages WHERE topic='flash.exit' AND processed=0"):
                try:
                    p = json.loads(r["payload_json"] or "{}")
                    if int(p.get("position_id")) == pid:
                        return 200, {"ok": True, "already_queued": True, "position_id": pid, "symbol": pos["symbol"], "sleeve": "PERPS"}
                except Exception:
                    continue
            db.publish(conn, "DASHBOARD", "flash.exit", "PERPS",
                       {"position_id": pid, "fraction": 1.0, "reason": "MANUAL_SETTLE: Live Settle from Dashboard UI"})
            db.event(conn, "LIVE_MANUAL_SETTLE", "Queued LIVE Perps settle #%d %s" % (pid, pos["symbol"]))
            return 200, {"ok": True, "queued": True, "position_id": pid, "symbol": pos["symbol"], "sleeve": "PERPS"}
        if sleeve == "PREDICTION":
            import poly_live_exec, prediction_poly, prediction
            tok = str(pos["mint"] or "").strip()
            if not tok:
                return 400, {"ok": False, "error": "Missing Polymarket token_id on position #%d" % pid}
            if prediction_poly.reconcile_live_position(conn, pos):
                closed = conn.execute("SELECT last_price, pnl_usd FROM positions WHERE id=?", (pid,)).fetchone()
                return 200, {
                    "ok": True, "settled": True, "position_id": pid, "symbol": pos["symbol"], "sleeve": "PREDICTION",
                    "exit_price": float(closed["last_price"] or 0.0), "pnl_usd": float(closed["pnl_usd"] or 0.0),
                    "price_source": "Polymarket CLOB sync",
                }
            bal = poly_live_exec.conditional_token_balance(tok)
            if bal <= 0.01:
                return 409, {"ok": False, "error": "No conditional shares left on Polymarket for #%d" % pid}
            bid = _gb63_poly_best_bid(tok)
            if bid is None or bid <= 0:
                bid = float(pos["last_price"] or 0.02)
            sell_limit = max(0.01, round(bid - 0.01, 2))
            res = poly_live_exec.place_market_sell(conn, tok, bal, sell_limit, dry_run=False)
            if not res.get("ok"):
                return 502, {"ok": False, "error": res.get("error") or "Polymarket live sell rejected"}
            time.sleep(1.0)
            if prediction_poly.reconcile_live_position(conn, pos):
                closed = conn.execute("SELECT last_price, pnl_usd FROM positions WHERE id=?", (pid,)).fetchone()
                with _gb90_wallet_lock:
                    _gb90_wallet["at"] = None
                return 200, {
                    "ok": True, "settled": True, "position_id": pid, "symbol": pos["symbol"], "sleeve": "PREDICTION",
                    "exit_price": float(closed["last_price"] or bid), "pnl_usd": float(closed["pnl_usd"] or 0.0),
                    "price_source": "Polymarket CLOB FAK sell",
                }
            fills = poly_live_exec.token_sell_fills(tok)
            exit_px = float(fills["avg_price"]) if fills.get("avg_price") is not None else bid
            fee = float(fills.get("fees") or 0.0)
            prediction.close_paper(conn, pos, exit_px,
                                   "MANUAL_SETTLE: Live Settle from Dashboard UI @ $%.3f" % exit_px, fee)
            closed = conn.execute("SELECT last_price, pnl_usd FROM positions WHERE id=?", (pid,)).fetchone()
            with _gb90_wallet_lock:
                _gb90_wallet["at"] = None
            return 200, {
                "ok": True, "settled": True, "position_id": pid, "symbol": pos["symbol"], "sleeve": "PREDICTION",
                "exit_price": float(closed["last_price"] or exit_px), "pnl_usd": float(closed["pnl_usd"] or 0.0),
                "price_source": "Polymarket CLOB FAK sell",
            }
        return 403, {"ok": False, "error": "Refused: unsupported sleeve %s" % sleeve}
    finally:
        conn.close()


if __name__ == "__main__":
    main()
