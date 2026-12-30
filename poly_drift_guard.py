#!/usr/bin/env python3
"""Binary-Outcome Statistical Concept-Drift Throttle (Standardized CUSUM)
for Timeless Desk's Polymarket sleeve.

Why Perps DriftGuard cannot be reused directly:
  A binary market entered at price p in (0, 1) has strongly asymmetric payoffs:
  winning pays +(1 - p)/p while losing pays -100% of stake. At p = 0.75, a
  single routine loss (-1.00) is -20 to -50 sigma under a Perps scale_std
  (0.02-0.05), blasting Perps CUSUM straight to SEVERE on one normal loss.

Standardized Binary Edge-Residual CUSUM:
  For each settled binary trade i with entry price p_i, optional fee per share
  f_i >= 0, effective break-even probability p_eff = clip(p_i + f_i, 0.01, 0.99),
  and realized outcome y_i in [0, 1] (1 = win, 0 = loss; supports fractional
  payout if an early exit occurs):
    e_i = y_i - p_eff                                (raw excess edge residual)
    z_i = clip(e_i / sqrt(p_eff * (1 - p_eff)), -z_clip, +z_clip)
    S_t = clip(S_{t-1} + (-z_i - slack_k), 0, h_severe * 1.6)

  Under the breakeven null E[y_i] = p_eff, z_i has mean 0 and variance 1 across
  all entry bands (55c, 75c, 95c). z_clip (default 3.0) prevents a single
  tail loss at 95c-99c from triggering a false alarm while leaving 73c-78c
  trades completely untouched (|z| <= 1.883 in 73c-78c).

Output is strictly a DEFENSIVE sizing multiplier in [0.25, 1.0]:
  - NORMAL  -> 1.00x
  - WARNING -> 0.50x
  - SEVERE  -> 0.25x
Never > 1.0x, never modifies risk.py, hard stops, or the kill switch.
"""
from collections import deque
import json as _json
import math
import time as _time

POLY_CUSUM_DEFAULT = {
    "slack_k": 0.08,
    "h_warn": 4.0,
    "h_severe": 7.0,
    "warn_mult": 0.50,
    "severe_mult": 0.25,
    "ewma_alpha": 0.12,
    "z_clip": 3.0,
    "warmup_trades": 10,
    "recovery_wins": 6,
}

MULT_FLOOR = 0.25
MULT_CEIL = 1.0
STATE_VERSION = 1


def clamp_multiplier(m):
    """Strictly defensive: never above 1.0x, never below 0.25x; bad values -> 1.0x."""
    try:
        m = float(m)
    except Exception:
        return MULT_CEIL
    if m != m or math.isinf(m):  # NaN or Inf
        return MULT_CEIL
    return max(MULT_FLOOR, min(MULT_CEIL, m))


class PolyDriftGuard:
    """One-sided causal binary-outcome CUSUM + EWMA excess-edge throttle."""

    def __init__(
        self,
        slack_k=0.08,
        h_warn=4.0,
        h_severe=7.0,
        warn_mult=0.50,
        severe_mult=0.25,
        ewma_alpha=0.12,
        z_clip=3.0,
        warmup_trades=10,
        recovery_wins=6,
    ):
        self.slack_k = float(slack_k)
        self.h_warn = float(h_warn)
        self.h_severe = float(h_severe)
        self.warn_mult = clamp_multiplier(warn_mult)
        self.severe_mult = clamp_multiplier(severe_mult)
        self.ewma_alpha = float(ewma_alpha)
        self.z_clip = float(z_clip)
        self.warmup_trades = int(warmup_trades)
        self.recovery_wins = int(recovery_wins)
        self.reset()

    def reset(self):
        self.cusum_neg = 0.0
        self.ewma_edge = 0.0
        self.state = "NORMAL"
        self.n_trades = 0
        self.win_streak = 0
        self._recent_edges = deque(maxlen=60)
        self.history = []

    def current_multiplier(self):
        if self.state == "SEVERE":
            return clamp_multiplier(self.severe_mult)
        if self.state == "WARNING":
            return clamp_multiplier(self.warn_mult)
        return MULT_CEIL

    @staticmethod
    def compute_residuals(entry_price, outcome, fee_per_share=0.0, z_clip=3.0):
        """Return (p_eff, raw_edge, z_raw, z_clipped) for one settled binary trade."""
        p = float(entry_price)
        f = max(0.0, float(fee_per_share))
        y = max(0.0, min(1.0, float(outcome)))
        p_eff = max(0.01, min(0.99, p + f))
        edge = y - p_eff
        sd = math.sqrt(p_eff * (1.0 - p_eff))
        z_raw = edge / sd
        z_clipped = max(-float(z_clip), min(float(z_clip), z_raw))
        return p_eff, edge, z_raw, z_clipped

    def update(self, entry_price, outcome, fee_per_share=0.0):
        """Ingest one newly settled binary Polymarket trade (strictly causal)."""
        p_eff, edge, z_raw, z = self.compute_residuals(
            entry_price, outcome, fee_per_share=fee_per_share, z_clip=self.z_clip
        )
        self.n_trades += 1
        self._recent_edges.append(edge)

        if self.n_trades == 1:
            self.ewma_edge = edge
        else:
            a = self.ewma_alpha
            self.ewma_edge = a * edge + (1.0 - a) * self.ewma_edge

        # One-sided downward CUSUM on standardized binary edge residual
        self.cusum_neg = max(0.0, self.cusum_neg + (-z - self.slack_k))
        self.cusum_neg = min(self.cusum_neg, self.h_severe * 1.6)

        if edge > 0.0:
            self.win_streak += 1
        else:
            self.win_streak = 0

        prev_state = self.state
        if self.n_trades < self.warmup_trades:
            self.state = "NORMAL"
        else:
            if self.cusum_neg >= self.h_severe:
                self.state = "SEVERE"
            elif self.cusum_neg >= self.h_warn:
                if prev_state == "SEVERE":
                    if self.cusum_neg <= self.h_severe * 0.70 or (
                        self.ewma_edge > 0.01 and self.win_streak >= 3
                    ):
                        self.state = "WARNING"
                        self.cusum_neg = min(self.cusum_neg, self.h_warn * 1.05)
                else:
                    self.state = "WARNING"
            else:
                if prev_state == "SEVERE":
                    self.state = "WARNING"
                elif prev_state == "WARNING":
                    if self.cusum_neg <= self.h_warn * 0.65 or (
                        self.ewma_edge > 0.01 and self.win_streak >= self.recovery_wins
                    ):
                        self.state = "NORMAL"
                        self.cusum_neg = 0.0
                else:
                    self.state = "NORMAL"

            # Fast recovery override only when excess edge clearly turned positive
            if (
                self.state in ("WARNING", "SEVERE")
                and self.ewma_edge > 0.025
                and self.win_streak >= self.recovery_wins
                and self.cusum_neg < self.h_warn * 1.1
            ):
                self.state = "NORMAL"
                self.cusum_neg = 0.0

        mult = self.current_multiplier()
        rec = {
            "n": self.n_trades,
            "p_eff": round(p_eff, 6),
            "outcome": round(max(0.0, min(1.0, float(outcome))), 6),
            "edge": round(edge, 6),
            "z_raw": round(z_raw, 4),
            "z": round(z, 4),
            "cusum_neg": round(self.cusum_neg, 4),
            "ewma_edge": round(self.ewma_edge, 6),
            "state": self.state,
            "mult": mult,
        }
        self.history.append(rec)
        return rec

    def to_dict(self):
        return {
            "version": STATE_VERSION,
            "config": {
                "slack_k": self.slack_k,
                "h_warn": self.h_warn,
                "h_severe": self.h_severe,
                "warn_mult": self.warn_mult,
                "severe_mult": self.severe_mult,
                "ewma_alpha": self.ewma_alpha,
                "z_clip": self.z_clip,
                "warmup_trades": self.warmup_trades,
                "recovery_wins": self.recovery_wins,
            },
            "cusum_neg": self.cusum_neg,
            "ewma_edge": self.ewma_edge,
            "state": self.state,
            "n_trades": self.n_trades,
            "win_streak": self.win_streak,
            "recent_edges": list(self._recent_edges),
        }

    @classmethod
    def from_dict(cls, d):
        if not isinstance(d, dict) or int(d.get("version", 0)) != STATE_VERSION:
            raise ValueError("invalid PolyDriftGuard state version")
        cfg = d.get("config") or {}
        g = cls(**{k: cfg[k] for k in POLY_CUSUM_DEFAULT if k in cfg})
        g.cusum_neg = float(d["cusum_neg"])
        g.ewma_edge = float(d["ewma_edge"])
        st = str(d["state"])
        if st not in ("NORMAL", "WARNING", "SEVERE"):
            raise ValueError(f"invalid state: {st}")
        g.state = st
        g.n_trades = int(d["n_trades"])
        g.win_streak = int(d["win_streak"])
        g._recent_edges = deque([float(x) for x in d.get("recent_edges", [])], maxlen=60)
        return g


# ======================================================================
# Timeless Desk SQLite Integration (mirrors drift_guard.py API)
# ======================================================================

def new_guard(**overrides):
    cfg = dict(POLY_CUSUM_DEFAULT)
    cfg.update(overrides)
    return PolyDriftGuard(**cfg)


def _state_table(mode):
    if mode is None:
        return "poly_drift_guard_state"  # legacy combined state, retained for reference
    m = str(mode).strip().upper()
    if m not in ("LIVE", "PAPER"):
        raise ValueError("unknown drift guard mode")
    return "poly_drift_guard_state_live" if m == "LIVE" else "poly_drift_guard_state_paper"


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
            conn.execute(
                "INSERT INTO events (created_at, kind, detail) VALUES (?,?,?)",
                (_ts(), kind, str(detail)),
            )
        except Exception:
            pass


def _excluded_ids(conn):
    try:
        import db
        return set(int(x) for x in db.excluded_bug_ids(conn))
    except Exception:
        try:
            return {
                int(r[0])
                for r in conn.execute("SELECT position_id FROM excluded_bug_positions")
            }
        except Exception:
            return set()


def _infer_binary_outcome(entry_price, size_usd, pnl_usd, fee_usd=0.0):
    """Infer realized binary outcome y in [0, 1] and fee_per_share from a closed Desk position.

    For hold-to-expiry Polymarket trades:
      shares = size_usd / entry_price
      win  -> pnl_usd ~= shares * (1 - entry_price) - fee_usd  => y = 1.0
      loss -> pnl_usd ~= -size_usd - fee_usd                   => y = 0.0
    Also handles partial/early exits cleanly via y = clip(entry_price * (1 + gross_ret), 0, 1).
    """
    p = float(entry_price)
    size = float(size_usd)
    pnl = float(pnl_usd)
    fee = max(0.0, float(fee_usd or 0.0))
    shares = size / p if p > 0 else 0.0
    fee_per_share = (fee / shares) if shares > 0 else 0.0
    gross_ret = (pnl + fee) / size if size > 0 else 0.0
    y = max(0.0, min(1.0, p * (1.0 + gross_ret)))
    # Snap clean hold-to-expiry settlements to exact 1.0 / 0.0
    if y >= 0.99:
        y = 1.0
    elif y <= 0.01:
        y = 0.0
    return y, fee_per_share


def _clean_closed_poly(conn, mode=None):
    mf, ma = _mode_filter(conn, mode)
    ex = _excluded_ids(conn)
    rows = conn.execute(
        "SELECT id, symbol, side, closed_at, entry_price, size_usd, pnl_usd, fees_usd"
        " FROM positions"
        " WHERE UPPER(status)='CLOSED' AND UPPER(sleeve)='PREDICTION'"
        " AND closed_at IS NOT NULL" + mf,
        ma
    ).fetchall()
    out = []
    for r in rows:
        pid = int(r[0])
        if pid in ex:
            continue
        sym = str(r[1] or "")
        if not sym.startswith("poly-"):
            continue
        try:
            entry = float(r[4] or 0.0)
            size = float(r[5] or 0.0)
            pnl = float(r[6] or 0.0)
            fee = float(r[7] or 0.0)
        except Exception:
            continue
        if not (0.01 <= entry <= 0.99) or size <= 0:
            continue
        y, fps = _infer_binary_outcome(entry, size, pnl, fee)
        out.append({
            "id": pid,
            "symbol": sym,
            "side": r[2],
            "closed_at": str(r[3]),
            "entry_price": entry,
            "size_usd": size,
            "pnl_usd": pnl,
            "outcome": y,
            "fee_per_share": fps,
        })
    out.sort(key=lambda x: (x["closed_at"], x["id"]))
    return out


# GB-89: time-based staleness recovery. If the guard sits in SEVERE with zero new closed
# Polymarket trades for >= this many hours, step down SEVERE (0.25x) -> WARNING (0.50x) so it
# can never wedge permanently if bets are paused or skipped.
SEVERE_STALE_HOURS = 24.0


def _dump(g, processed, severe_since=None):
    payload = g.to_dict()
    payload["processed_ids"] = sorted(int(x) for x in processed)
    if severe_since is not None:
        payload["severe_since"] = float(severe_since)
    return _json.dumps(payload, sort_keys=True)


def _severe_since_from(blob):
    try:
        v = _json.loads(blob).get("severe_since")
        return None if v is None else float(v)
    except Exception:
        return None


def _load(blob):
    d = _json.loads(blob)
    g = PolyDriftGuard.from_dict(d)
    processed = set(int(x) for x in d.get("processed_ids", []))
    return g, processed


def sync_and_multiplier(conn, mode=None):
    """Sync PolyDriftGuard against newly closed clean Polymarket positions and return
    (multiplier, info_dict). Strictly defensive: on any error returns (1.0, {...}).
    """
    try:
        table = _state_table(mode)
        tag = ("[%s] " % str(mode).upper()) if mode is not None else ""
        ensure_table(conn, mode)
        row = conn.execute(
            "SELECT state_json FROM " + table + " WHERE id=1"
        ).fetchone()
        g = None
        processed = set()
        severe_since = None
        if row and row[0]:
            try:
                g, processed = _load(row[0])
                severe_since = _severe_since_from(row[0])
            except Exception:
                g = None
                processed = set()
        if g is None:
            g = new_guard()
            processed = set()

        trades = _clean_closed_poly(conn, mode)
        prev_state = g.state
        newly = 0
        last_id = max(processed) if processed else 0
        for tr in trades:
            if tr["id"] in processed:
                continue
            g.update(tr["entry_price"], tr["outcome"], fee_per_share=tr["fee_per_share"])
            processed.add(tr["id"])
            last_id = max(last_id, tr["id"])
            newly += 1

        # GB-89 staleness clock
        now_ep = _time.time()
        stale_changed = False
        stale_step = False
        if g.state == "SEVERE":
            if newly > 0 or severe_since is None:
                severe_since = now_ep  # (re)start the clock; first observation never steps down
                stale_changed = True
            elif now_ep - severe_since >= SEVERE_STALE_HOURS * 3600.0:
                g.state = "WARNING"
                severe_since = None
                stale_changed = True
                stale_step = True
        elif severe_since is not None:
            severe_since = None
            stale_changed = True

        mult = clamp_multiplier(g.current_multiplier())
        if newly > 0 or not row or stale_changed:
            conn.execute(
                "INSERT OR REPLACE INTO " + table +
                " (id, updated_at, state, multiplier, n_trades, last_position_id, state_json)" +
                " VALUES (1, ?, ?, ?, ?, ?, ?)",
                (_ts(), g.state, mult, g.n_trades, last_id, _dump(g, processed, severe_since)),
            )
            if stale_step:
                _event(
                    conn,
                    "POLY_DRIFT_GUARD",
                    f"{tag}state SEVERE -> WARNING (mult={mult:.2f}x) GB-89 staleness recovery: no new closed"
                    f" Polymarket trades for >= {SEVERE_STALE_HOURS:.0f}h (cusum={g.cusum_neg:.2f}, n={g.n_trades})",
                )
            elif g.state != prev_state:
                _event(
                    conn,
                    "POLY_DRIFT_GUARD",
                    f"{tag}state {prev_state} -> {g.state} (mult={mult:.2f}x, cusum={g.cusum_neg:.2f}, ewma_edge={g.ewma_edge:+.4f}, n={g.n_trades})",
                )
        return mult, {
            "mode": mode,
            "state": g.state,
            "stale_step_down": stale_step,
            "multiplier": mult,
            "n_trades": g.n_trades,
            "cusum_neg": round(g.cusum_neg, 4),
            "ewma_edge": round(g.ewma_edge, 6),
            "newly_processed": newly,
        }
    except Exception as e:
        return MULT_CEIL, {"state": "ERROR_FALLBACK", "multiplier": MULT_CEIL, "error": str(e)}
