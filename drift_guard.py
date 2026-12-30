#!/usr/bin/env python3
"""Causal Statistical Concept-Drift / Live Degradation Throttle (CUSUM + EWMA)
plus a reference WeeklyDemotionGuard matching Timeless Desk's existing rules.

Operates strictly causally on realized closed trades (net return or R-multiple,
plus optional realized slippage) and outputs a risk multiplier in [0.0, 1.0]:
  - NORMAL  -> 1.0x
  - WARNING -> 0.5x
  - SEVERE  -> 0.25x (or 0.0x if pause_on_severe=True)
"""
from collections import deque
import math


class DriftGuard:
    """Two-sided causal CUSUM + EWMA expectancy & slippage degradation throttle.

    Tracks negative drift in standardized realized trade returns:
      z_t = (r_t - target_mean) / scale_std
      S_t = max(0, S_{t-1} - (z_t + slack_k))
    When S_t rises above h_warn -> WARNING (0.5x).
    When S_t rises above h_severe -> SEVERE (0.25x or 0.0x).

    Also tracks EWMA of realized trade returns and optional slippage excess
    so recovery is clean and doesn't stay stuck throttled once edge returns.
    """

    def __init__(
        self,
        target_mean=0.0005,
        scale_std=0.020,
        slack_k=0.20,
        h_warn=3.5,
        h_severe=6.5,
        warn_mult=0.50,
        severe_mult=0.25,
        ewma_alpha=0.12,
        recovery_trades=4,
        slippage_warn_bps=8.0,
        slippage_severe_bps=15.0,
        adaptive_scale=True,
        warmup_trades=15,
    ):
        self.target_mean = float(target_mean)
        self.default_scale_std = float(scale_std)
        self.slack_k = float(slack_k)
        self.h_warn = float(h_warn)
        self.h_severe = float(h_severe)
        self.warn_mult = float(warn_mult)
        self.severe_mult = float(severe_mult)
        self.ewma_alpha = float(ewma_alpha)
        self.recovery_trades = int(recovery_trades)
        self.slippage_warn_bps = float(slippage_warn_bps)
        self.slippage_severe_bps = float(slippage_severe_bps)
        self.adaptive_scale = bool(adaptive_scale)
        self.warmup_trades = int(warmup_trades)
        self.reset()

    def reset(self):
        self.cusum_neg = 0.0
        self.ewma_ret = 0.0
        self.ewma_slip_bps = 0.0
        self.state = "NORMAL"
        self.n_trades = 0
        self.pos_streak = 0
        self._recent_rets = deque(maxlen=60)
        self.history = []

    def current_multiplier(self):
        if self.state == "SEVERE":
            return self.severe_mult
        if self.state == "WARNING":
            return self.warn_mult
        return 1.0

    def _current_scale(self):
        if not self.adaptive_scale or len(self._recent_rets) < 20:
            return self.default_scale_std
        vals = list(self._recent_rets)
        mu = sum(vals) / len(vals)
        var = sum((x - mu) ** 2 for x in vals) / max(1, len(vals) - 1)
        sd = math.sqrt(max(var, 1e-10))
        # Clamp adaptive scale to avoid division blowup or numbness
        return max(self.default_scale_std * 0.5, min(self.default_scale_std * 2.5, sd))

    def update(self, trade_ret, slippage_bps=0.0):
        """Ingest one newly closed trade (strictly causal) and update state."""
        r = float(trade_ret)
        slip = max(0.0, float(slippage_bps))
        scale = self._current_scale()
        self.n_trades += 1
        self._recent_rets.append(r)

        if self.n_trades == 1:
            self.ewma_ret = r
            self.ewma_slip_bps = slip
        else:
            a = self.ewma_alpha
            self.ewma_ret = a * r + (1.0 - a) * self.ewma_ret
            self.ewma_slip_bps = a * slip + (1.0 - a) * self.ewma_slip_bps

        # Standardized return relative to expected target_mean
        z = (r - self.target_mean) / scale
        # Negative-drift Page-Hinkley / CUSUM statistic: grows when z < -slack_k
        # and decays when z > -slack_k (positive trades pull S_t down faster)
        self.cusum_neg = max(0.0, self.cusum_neg + (-z - self.slack_k))
        # Cap CUSUM so an extreme old drawdown doesn't permanently trap the system
        self.cusum_neg = min(self.cusum_neg, self.h_severe * 1.6)

        if r > 0.0:
            self.pos_streak += 1
        else:
            self.pos_streak = 0

        prev_state = self.state
        if self.n_trades < self.warmup_trades:
            self.state = "NORMAL"
        else:
            slip_severe = self.ewma_slip_bps >= self.slippage_severe_bps
            slip_warn = self.ewma_slip_bps >= self.slippage_warn_bps

            if self.cusum_neg >= self.h_severe or slip_severe:
                self.state = "SEVERE"
            elif self.cusum_neg >= self.h_warn or slip_warn:
                # If already SEVERE, require genuine recovery to step up to WARNING
                if prev_state == "SEVERE":
                    if (self.cusum_neg <= self.h_severe * 0.70 and not slip_severe) or (
                        self.ewma_ret > 0.0 and self.pos_streak >= 2 and not slip_severe
                    ):
                        self.state = "WARNING"
                        self.cusum_neg = min(self.cusum_neg, self.h_warn * 1.05)
                else:
                    self.state = "WARNING"
            else:
                # Below warning threshold -> step back up smoothly
                if prev_state == "SEVERE":
                    self.state = "WARNING"
                elif prev_state == "WARNING":
                    if self.cusum_neg <= self.h_warn * 0.65 or (
                        self.ewma_ret > 0.0 and self.pos_streak >= self.recovery_trades
                    ):
                        self.state = "NORMAL"
                        self.cusum_neg = 0.0
                else:
                    self.state = "NORMAL"

            # Fast recovery override if recent expectancy clearly turned positive
            if self.state in ("WARNING", "SEVERE") and self.ewma_ret > self.target_mean * 2.0 and self.pos_streak >= self.recovery_trades and not slip_warn:
                self.state = "NORMAL"
                self.cusum_neg = 0.0

        mult = self.current_multiplier()
        rec = {
            "n": self.n_trades,
            "ret": r,
            "slip_bps": slip,
            "cusum_neg": round(self.cusum_neg, 4),
            "ewma_ret": round(self.ewma_ret, 6),
            "state": self.state,
            "mult": mult,
        }
        self.history.append(rec)
        return rec



# ======================================================================
# GB-84: Timeless Desk integration (persistence + defensive sizing multiplier)
#
# The guard is fed ONLY clean, fully closed PERPS trades (positions listed in
# excluded_bug_positions are skipped), in close order, using the trade's realized
# return on its own size (pnl_usd / size_usd) - the same "net trade return" the
# offline CUSUM_Mild walk-forward used. State lives in db.sqlite table
# drift_guard_state (single row, JSON) so it survives planned restarts.
#
# The output is strictly a DEFENSIVE sizing multiplier: 0.25 <= mult <= 1.0.
# It is applied by desk.py AFTER risk.py caps and never changes risk.py, hard
# stops, position caps or the kill switch. Any error -> 1.0x (no throttle).
# ======================================================================
import json as _json
import time as _time

CUSUM_MILD = {
    "target_mean": 0.0005,
    "scale_std": 0.020,
    "slack_k": 0.20,
    "h_warn": 3.5,
    "h_severe": 6.5,
    "warn_mult": 0.50,
    "severe_mult": 0.25,
}
MULT_FLOOR = 0.25
MULT_CEIL = 1.0
STATE_VERSION = 1


def new_guard():
    return DriftGuard(**CUSUM_MILD)


def clamp_multiplier(m):
    """Strictly defensive: never above 1.0x, never below 0.25x; bad values -> 1.0x."""
    try:
        m = float(m)
    except Exception:
        return MULT_CEIL
    if m != m:  # NaN
        return MULT_CEIL
    return max(MULT_FLOOR, min(MULT_CEIL, m))


def _state_table(mode):
    if mode is None:
        return "drift_guard_state"  # legacy combined state, retained for reference
    m = str(mode).strip().upper()
    if m not in ("LIVE", "PAPER"):
        raise ValueError("unknown drift guard mode")
    return "drift_guard_state_live" if m == "LIVE" else "drift_guard_state_paper"


def _mode_filter(conn, mode):
    if mode is None:
        return "", ()
    _state_table(mode)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(positions)")}
    if "mode" not in cols:
        return (" AND 0" if str(mode).upper() == "LIVE" else ""), ()
    return (" AND (CASE WHEN UPPER(TRIM(COALESCE(mode,'PAPER')))='LIVE' THEN 'LIVE' ELSE 'PAPER' END)=?",
            (str(mode).strip().upper(),))


def ensure_table(conn, mode=None):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS " + _state_table(mode) + " (" +
        " id INTEGER PRIMARY KEY CHECK (id = 1)," +
        " updated_at TEXT," +
        " state TEXT," +
        " multiplier REAL," +
        " n_trades INTEGER," +
        " last_position_id INTEGER," +
        " state_json TEXT)"
    )


def _ts():
    try:
        import db
        return db.ts()
    except Exception:
        return _time.strftime("%Y-%m-%d %H:%M:%S UTC-6")


def _event(conn, kind, detail):
    try:
        import db
        db.event(conn, kind, detail)
    except Exception:
        try:
            conn.execute("INSERT INTO events (created_at, kind, detail) VALUES (?,?,?)", (_ts(), kind, str(detail)))
        except Exception:
            pass


def _excluded_ids(conn):
    try:
        import db
        return set(int(x) for x in db.excluded_bug_ids(conn))
    except Exception:
        try:
            return {int(r[0]) for r in conn.execute("SELECT position_id FROM excluded_bug_positions")}
        except Exception:
            return set()


def _clean_closed_perps(conn, mode=None):
    mf, ma = _mode_filter(conn, mode)
    ex = _excluded_ids(conn)
    rows = conn.execute(
        "SELECT id, symbol, side, closed_at, size_usd, pnl_usd FROM positions"
        " WHERE status='CLOSED' AND sleeve='PERPS' AND closed_at IS NOT NULL" + mf,
        ma
    ).fetchall()
    out = []
    for r in rows:
        pid = int(r[0])
        if pid in ex:
            continue
        try:
            size = float(r[4] or 0.0)
            pnl = float(r[5] or 0.0)
        except Exception:
            continue
        if size <= 0:
            continue
        out.append({"id": pid, "symbol": r[1], "side": r[2], "closed_at": str(r[3]), "ret": pnl / size})
    out.sort(key=lambda x: (x["closed_at"], x["id"]))
    return out


def _dump(g, processed):
    return _json.dumps({
        "version": STATE_VERSION,
        "config": "CUSUM_Mild",
        "cusum_neg": g.cusum_neg,
        "ewma_ret": g.ewma_ret,
        "ewma_slip_bps": g.ewma_slip_bps,
        "state": g.state,
        "n_trades": g.n_trades,
        "pos_streak": g.pos_streak,
        "recent_rets": list(g._recent_rets),
        "processed_ids": sorted(int(x) for x in processed),
    }, sort_keys=True)


def _load(blob):
    """Return (guard, processed_ids) or raise on corrupt state."""
    d = _json.loads(blob)
    if not isinstance(d, dict) or int(d.get("version", 0)) != STATE_VERSION:
        raise ValueError("bad drift state version")
    g = new_guard()
    g.cusum_neg = float(d["cusum_neg"])
    g.ewma_ret = float(d["ewma_ret"])
    g.ewma_slip_bps = float(d["ewma_slip_bps"])
    st = str(d["state"])
    if st not in ("NORMAL", "WARNING", "SEVERE"):
        raise ValueError("bad drift state")
    g.state = st
    g.n_trades = int(d["n_trades"])
    g.pos_streak = int(d["pos_streak"])
    for x in d.get("recent_rets") or []:
        g._recent_rets.append(float(x))
    processed = set(int(x) for x in (d.get("processed_ids") or []))
    for v in (g.cusum_neg, g.ewma_ret, g.ewma_slip_bps):
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError("non-finite drift state")
    return g, processed


def _save(conn, g, processed, last_pid, mode=None):
    conn.execute(
        "INSERT INTO " + _state_table(mode) + " (id, updated_at, state, multiplier, n_trades, last_position_id, state_json)" +
        " VALUES (1,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET updated_at=excluded.updated_at, state=excluded.state," +
        " multiplier=excluded.multiplier, n_trades=excluded.n_trades, last_position_id=excluded.last_position_id," +
        " state_json=excluded.state_json",
        (_ts(), g.state, clamp_multiplier(g.current_multiplier()), g.n_trades,
         last_pid, _dump(g, processed)),
    )


def sync(conn, log_events=True, mode=None):
    """Bring the persisted guard up to date with every clean closed PERPS trade.
    Idempotent (each position id is ingested at most once). Never raises.
    Returns a status dict."""
    out = {"ok": False, "state": "NORMAL", "multiplier": 1.0, "n_trades": 0, "new_trades": 0,
           "transitions": [], "rebuilt": False}
    try:
        ensure_table(conn, mode)
        row = conn.execute("SELECT state_json FROM " + _state_table(mode) + " WHERE id=1").fetchone()
        g, processed = None, set()
        if row is not None and row[0]:
            try:
                g, processed = _load(row[0])
            except Exception:
                g = None  # corrupt -> rebuild deterministically from clean closed trades
                out["rebuilt"] = True
        if g is None:
            g, processed = new_guard(), set()
        trades = _clean_closed_perps(conn, mode)
        clean_ids = {t["id"] for t in trades}
        if processed - clean_ids:
            # a previously counted trade was later excluded (bug cleanup) -> rebuild
            g, processed = new_guard(), set()
            out["rebuilt"] = True
        new = [t for t in trades if t["id"] not in processed]
        last_pid = None
        for t in new:
            prev_mult = clamp_multiplier(g.current_multiplier())
            prev_state = g.state
            g.update(t["ret"])
            processed.add(t["id"])
            last_pid = t["id"]
            new_mult = clamp_multiplier(g.current_multiplier())
            if new_mult != prev_mult:
                msg = "%.2fx -> %.2fx (%s -> %s) after PERPS #%d %s %s ret %+.3f%%, cusum %.2f, n=%d" % (
                    prev_mult, new_mult, prev_state, g.state, t["id"], t["side"], t["symbol"],
                    t["ret"] * 100.0, g.cusum_neg, g.n_trades)
                if mode is not None:
                    msg = "[%s] " % str(mode).upper() + msg
                out["transitions"].append(msg)
                if log_events:
                    _event(conn, "DRIFT_THROTTLE", msg)
        if new or row is None or out["rebuilt"]:
            if last_pid is None:
                done = [t["id"] for t in trades if t["id"] in processed]
                last_pid = done[-1] if done else None
            _save(conn, g, processed, last_pid, mode)
        out.update({"ok": True, "state": g.state, "multiplier": clamp_multiplier(g.current_multiplier()),
                    "n_trades": g.n_trades, "new_trades": len(new), "cusum_neg": round(g.cusum_neg, 4),
                    "ewma_ret": round(g.ewma_ret, 6), "last_position_id": last_pid})
    except Exception as e:
        out["error"] = type(e).__name__
        out["multiplier"] = 1.0
    return out


def sizing_multiplier(conn, mode=None):
    """Defensive PERPS sizing multiplier in [0.25, 1.0]. Syncs new closed trades first.
    Any problem -> 1.0 (never throttles on bad data, never above 1.0)."""
    try:
        st = sync(conn, mode=mode)
        if not st.get("ok"):
            return 1.0
        return clamp_multiplier(st.get("multiplier", 1.0))
    except Exception:
        return 1.0


def status(conn, mode=None):
    """Status dict (syncs pending closed trades). Never raises."""
    return sync(conn, mode=mode)
