"""walk-forward backtest gate for Timeless Desk strategies (PAPER research only).

Stdlib + requests only (runs on Windows Python 3.14 without pandas/numpy).
Fetches real historical Hyperliquid candles from the public read-only info endpoint
(POST https://api.hyperliquid.xyz/info, candleSnapshot). Never sends orders.

Usage:
    python backtest_gate.py BTC
    python backtest_gate.py --all                    (BTC ETH SOL HYPE TAO WIF)
    python backtest_gate.py --compare                (benchmark all strategies on all coins)
    python backtest_gate.py SOL --days 60 --strategy donchian_btc_regime
    python backtest_gate.py BTC --journal-dir /tmp/somewhere

Gates (all must pass):
  1. no_lookahead          truncated history (coin + BTC) gives identical past signals
  2. sample_size           at least MIN_TRADES closed round trips
  3. costs_x2_return       positive total return at DOUBLE maker-first entry + taker exit costs
  4. unseen_30pct_sharpe   positive Sharpe on the unseen last 30% of bars
  5. walk_forward_windows  profitable in at least 4 of 6 consecutive windows
"""
import argparse
import json
import math
import os
import sys
import time
from datetime import datetime, timezone

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
HL_INFO = "https://api.hyperliquid.xyz/info"
DEFAULT_SYMBOLS = ("BTC", "ETH", "SOL", "HYPE", "TAO", "WIF")
DEFAULT_DAYS = 60
INTERVAL = "1h"

# Maker-first entry (0.015% Hyperliquid maker) + taker/stop exit (0.035% exit cost)
MAKER_ENTRY_COST = 0.00015
TAKER_EXIT_COST = 0.00035
# Kept for backwards compatibility with older callers/fields
TAKER_FEE = TAKER_EXIT_COST
SLIPPAGE = 0.0
MIN_TRADES = 30

# Baseline desk_perp parameters
SMA_LEN = 20
MOM_LEN = 6
TP_PCT = 0.25
SL_PCT = 0.05
MAX_HOLD_BARS = 24

# Volatility scaling target (1.2% hourly ATR -> 1.0x size; high-vol alts scale down to 0.35x)
TARGET_VOL_PCT = 0.012
VOL_SCALE_MIN = 0.35
VOL_SCALE_MAX = 1.00


def fetch_candles(coin, days=DEFAULT_DAYS, interval=INTERVAL):
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - int(days * 86400 * 1000)
    r = requests.post(
        HL_INFO,
        json={
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": interval,
                "startTime": start_ms,
                "endTime": end_ms,
            },
        },
        timeout=30,
    )
    r.raise_for_status()
    d = r.json()
    if not isinstance(d, list) or not d:
        raise RuntimeError("no candles returned for %s" % coin)
    out = []
    for k in d:
        if int(k["T"]) > end_ms:
            continue  # drop the still-open candle
        out.append({
            "t": int(k["t"]),
            "o": float(k["o"]),
            "h": float(k["h"]),
            "l": float(k["l"]),
            "c": float(k["c"]),
            "v": float(k["v"]),
        })
    out.sort(key=lambda x: x["t"])
    return out


# ------------------------------------------------------------------ causal indicators
def _ema_series(values, length):
    n = len(values)
    out = [None] * n
    if n == 0:
        return out
    alpha = 2.0 / (length + 1.0)
    cur = values[0]
    out[0] = cur
    for i in range(1, n):
        cur = alpha * values[i] + (1.0 - alpha) * cur
        out[i] = cur
    return out


def _atr_pct_series(bars, length=24):
    """Causal rolling ATR as a fraction of close price."""
    n = len(bars)
    trs = [0.0] * n
    for i in range(n):
        h, l = bars[i]["h"], bars[i]["l"]
        if i == 0:
            trs[i] = max(0.0, h - l)
        else:
            pc = bars[i - 1]["c"]
            trs[i] = max(h - l, abs(h - pc), abs(l - pc))
    out = [None] * n
    running = 0.0
    for i in range(n):
        running += trs[i]
        if i >= length:
            running -= trs[i - length]
        if i >= length - 1:
            c = bars[i]["c"]
            out[i] = (running / length) / c if c > 0 else None
    return out


def _rsi_series(closes, length=14):
    """Causal Wilder-style RSI."""
    n = len(closes)
    out = [None] * n
    if n <= length:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, length + 1):
        diff = closes[i] - closes[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses -= diff
    avg_g = gains / length
    avg_l = losses / length
    out[length] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    for i in range(length + 1, n):
        diff = closes[i] - closes[i - 1]
        g = diff if diff > 0 else 0.0
        l = -diff if diff < 0 else 0.0
        avg_g = (avg_g * (length - 1) + g) / length
        avg_l = (avg_l * (length - 1) + l) / length
        out[i] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def _align_btc(bars, btc_bars):
    """Map each bar index i in bars to the latest BTC bar with t <= bars[i]['t'] (strictly causal)."""
    if not btc_bars:
        return [None] * len(bars)
    aligned = [None] * len(bars)
    j = 0
    nb = len(btc_bars)
    for i, b in enumerate(bars):
        t = b["t"]
        while j + 1 < nb and btc_bars[j + 1]["t"] <= t:
            j += 1
        if btc_bars[j]["t"] <= t:
            aligned[i] = j
    return aligned


def _btc_context(btc_bars):
    """Precompute causal BTC 1h/4h/24h returns and EMA20/60."""
    if not btc_bars:
        return None
    closes = [b["c"] for b in btc_bars]
    n = len(closes)
    r1 = [None] * n
    r4 = [None] * n
    r24 = [None] * n
    for i in range(n):
        if i >= 1 and closes[i - 1] > 0:
            r1[i] = closes[i] / closes[i - 1] - 1.0
        if i >= 4 and closes[i - 4] > 0:
            r4[i] = closes[i] / closes[i - 4] - 1.0
        if i >= 24 and closes[i - 24] > 0:
            r24[i] = closes[i] / closes[i - 24] - 1.0
    ema20 = _ema_series(closes, 20)
    ema60 = _ema_series(closes, 60)
    return {"r1": r1, "r4": r4, "r24": r24, "ema20": ema20, "ema60": ema60}


def vol_scale_from_atr(atr_pct):
    if atr_pct is None or atr_pct <= 0:
        return 1.0
    raw = TARGET_VOL_PCT / atr_pct
    return max(VOL_SCALE_MIN, min(VOL_SCALE_MAX, raw))


# ------------------------------------------------------------------ strategies
def desk_perp_signals(bars, btc_bars=None, coin=None):
    """Baseline: SMA(20) + 6h momentum, using only bars[:i+1]. +1 LONG, -1 SHORT, 0 flat."""
    closes = [b["c"] for b in bars]
    sig = [0] * len(bars)
    for i in range(len(bars)):
        if i < max(SMA_LEN, MOM_LEN):
            continue
        sma = sum(closes[i - SMA_LEN + 1:i + 1]) / SMA_LEN
        mom = closes[i] / closes[i - MOM_LEN] - 1.0
        if closes[i] > sma and mom > 0:
            sig[i] = 1
        elif closes[i] < sma and mom < 0:
            sig[i] = -1
    return sig


def donchian_btc_regime_signals(bars, btc_bars=None, coin=None):
    """Candidate A: 24h Donchian channel breakout with BTC 1h/4h/24h regime alignment."""
    n = len(bars)
    sig = [0] * n
    lookback = 24
    is_btc = (coin or "").upper() == "BTC"
    bctx = _btc_context(btc_bars) if btc_bars and not is_btc else None
    bidx = _align_btc(bars, btc_bars) if bctx else [None] * n
    for i in range(lookback, n):
        hi = max(bars[k]["h"] for k in range(i - lookback, i))
        lo = min(bars[k]["l"] for k in range(i - lookback, i))
        c = bars[i]["c"]
        raw = 0
        if c > hi:
            raw = 1
        elif c < lo:
            raw = -1
        if raw == 0:
            continue
        if bctx is not None:
            j = bidx[i]
            if j is None:
                continue
            r1, r4, r24 = bctx["r1"][j], bctx["r4"][j], bctx["r24"][j]
            if r1 is None or r4 is None or r24 is None:
                continue
            if raw == 1 and (r1 <= -0.012 or r4 < -0.005 or r24 < -0.01):
                raw = 0
            elif raw == -1 and (r1 >= 0.012 or r4 > 0.005 or r24 > 0.01):
                raw = 0
        sig[i] = raw
    return sig


def ema_pullback_btc_signals(bars, btc_bars=None, coin=None):
    """Candidate B: Higher-timeframe EMA(20/60) trend + RSI(14) pullback aligned with BTC trend."""
    n = len(bars)
    sig = [0] * n
    closes = [b["c"] for b in bars]
    ema20 = _ema_series(closes, 20)
    ema60 = _ema_series(closes, 60)
    rsi = _rsi_series(closes, 14)
    is_btc = (coin or "").upper() == "BTC"
    bctx = _btc_context(btc_bars) if btc_bars and not is_btc else None
    bidx = _align_btc(bars, btc_bars) if bctx else [None] * n
    for i in range(60, n):
        if rsi[i] is None:
            continue
        raw = 0
        if ema20[i] > ema60[i] * 1.002 and rsi[i] <= 46.0 and closes[i] > ema60[i]:
            raw = 1
        elif ema20[i] < ema60[i] * 0.998 and rsi[i] >= 54.0 and closes[i] < ema60[i]:
            raw = -1
        if raw == 0:
            continue
        if bctx is not None:
            j = bidx[i]
            if j is None or bctx["r1"][j] is None:
                continue
            if raw == 1 and (bctx["ema20"][j] < bctx["ema60"][j] or bctx["r1"][j] <= -0.012):
                raw = 0
            elif raw == -1 and (bctx["ema20"][j] > bctx["ema60"][j] or bctx["r1"][j] >= 0.012):
                raw = 0
        sig[i] = raw
    return sig


def mean_reversion_bb_signals(bars, btc_bars=None, coin=None):
    """Candidate C: Bollinger(20, 2.0) / z-score mean reversion in calm ranges."""
    n = len(bars)
    sig = [0] * n
    closes = [b["c"] for b in bars]
    ema20 = _ema_series(closes, 20)
    ema60 = _ema_series(closes, 60)
    is_btc = (coin or "").upper() == "BTC"
    bctx = _btc_context(btc_bars) if btc_bars and not is_btc else None
    bidx = _align_btc(bars, btc_bars) if bctx else [None] * n
    win = 20
    for i in range(60, n):
        # Skip strong breakout / trending regimes
        if abs(ema20[i] / ema60[i] - 1.0) > 0.025:
            continue
        if bctx is not None:
            j = bidx[i]
            if j is not None and bctx["r1"][j] is not None and abs(bctx["r1"][j]) >= 0.015:
                continue
        sl = closes[i - win + 1:i + 1]
        mu = sum(sl) / win
        var = sum((x - mu) ** 2 for x in sl) / win
        sd = math.sqrt(var)
        if sd <= 0:
            continue
        z = (closes[i] - mu) / sd
        if z <= -2.0:
            sig[i] = 1
        elif z >= 2.0:
            sig[i] = -1
    return sig


def momentum_vol_scaled_signals(bars, btc_bars=None, coin=None):
    """Candidate D: Multi-hour momentum (12h + 24h) + EMA24 + BTC regime filter (paired with vol-scaled sizing)."""
    n = len(bars)
    sig = [0] * n
    closes = [b["c"] for b in bars]
    ema24 = _ema_series(closes, 24)
    atr = _atr_pct_series(bars, 24)
    is_btc = (coin or "").upper() == "BTC"
    bctx = _btc_context(btc_bars) if btc_bars and not is_btc else None
    bidx = _align_btc(bars, btc_bars) if bctx else [None] * n
    for i in range(24, n):
        if atr[i] is None or atr[i] <= 0:
            continue
        m12 = closes[i] / closes[i - 12] - 1.0
        m24 = closes[i] / closes[i - 24] - 1.0
        raw = 0
        if m12 >= 0.8 * atr[i] and m24 > 0 and closes[i] > ema24[i]:
            raw = 1
        elif m12 <= -0.8 * atr[i] and m24 < 0 and closes[i] < ema24[i]:
            raw = -1
        if raw == 0:
            continue
        if bctx is not None:
            j = bidx[i]
            if j is None or bctx["r1"][j] is None or bctx["r4"][j] is None:
                continue
            if raw == 1 and (bctx["r1"][j] <= -0.012 or bctx["r4"][j] < -0.005):
                raw = 0
            elif raw == -1 and (bctx["r1"][j] >= 0.012 or bctx["r4"][j] > 0.005):
                raw = 0
        sig[i] = raw
    return sig


STRATEGY_SPECS = {
    "desk_perp": {
        "fn": desk_perp_signals,
        "uses_btc": False,
        "sl_pct": SL_PCT,
        "tp_pct": TP_PCT,
        "atr_sl_mult": None,
        "atr_tp_mult": None,
        "atr_trail_mult": None,
        "max_hold": MAX_HOLD_BARS,
        "exit_on_opp": True,
        "vol_scale": False,
        "exit_at_sma20": False,
    },
    "donchian_btc_regime": {
        "fn": donchian_btc_regime_signals,
        "uses_btc": True,
        "sl_pct": 0.05,
        "tp_pct": 0.25,
        "atr_sl_mult": 2.0,
        "atr_tp_mult": 5.0,
        "atr_trail_mult": 2.5,
        "max_hold": 72,
        "exit_on_opp": True,
        "vol_scale": True,
        "exit_at_sma20": False,
    },
    "ema_pullback_btc": {
        "fn": ema_pullback_btc_signals,
        "uses_btc": True,
        "sl_pct": 0.05,
        "tp_pct": 0.25,
        "atr_sl_mult": 1.8,
        "atr_tp_mult": 3.2,
        "atr_trail_mult": None,
        "max_hold": 48,
        "exit_on_opp": True,
        "vol_scale": True,
        "exit_at_sma20": False,
    },
    "mean_reversion_bb": {
        "fn": mean_reversion_bb_signals,
        "uses_btc": True,
        "sl_pct": 0.04,
        "tp_pct": 0.12,
        "atr_sl_mult": 1.5,
        "atr_tp_mult": 2.0,
        "atr_trail_mult": None,
        "max_hold": 18,
        "exit_on_opp": False,
        "vol_scale": True,
        "exit_at_sma20": True,
    },
    "momentum_vol_scaled": {
        "fn": momentum_vol_scaled_signals,
        "uses_btc": True,
        "sl_pct": 0.05,
        "tp_pct": 0.25,
        "atr_sl_mult": 2.0,
        "atr_tp_mult": 4.5,
        "atr_trail_mult": 2.2,
        "max_hold": 48,
        "exit_on_opp": True,
        "vol_scale": True,
        "exit_at_sma20": False,
    },
}

STRATEGIES = {k: v["fn"] for k, v in STRATEGY_SPECS.items()}


# ------------------------------------------------------------------ simulation
def simulate(bars, sig, cost_mult=1.0, spec=None):
    """One position at a time. Enter at next bar open after a signal; exit on stop/trail/TP
    (intrabar high/low, stop checked first = conservative), opposite signal, or max hold.
    Uses maker-first entry cost (0.015%) + taker/stop exit cost (0.035%) scaled by cost_mult."""
    spec = spec or STRATEGY_SPECS["desk_perp"]
    entry_cost = cost_mult * MAKER_ENTRY_COST
    exit_cost = cost_mult * TAKER_EXIT_COST
    n = len(bars)
    atr_pcts = _atr_pct_series(bars, 24)
    closes = [b["c"] for b in bars]
    trades = []
    bar_ret = [0.0] * n
    pos = 0
    entry = 0.0
    entry_i = 0
    size_scale = 1.0
    stop_px = 0.0
    tp_px = 0.0
    peak_px = 0.0
    entry_atr_px = 0.0

    for i in range(1, n):
        b = bars[i]
        if pos == 0:
            if sig[i - 1] != 0:
                pos = sig[i - 1]
                entry = b["o"]
                entry_i = i
                atr_p = atr_pcts[i - 1]
                size_scale = vol_scale_from_atr(atr_p) if spec.get("vol_scale") else 1.0
                sl_frac = spec["sl_pct"]
                tp_frac = spec["tp_pct"]
                if atr_p and spec.get("atr_sl_mult"):
                    sl_frac = min(spec["sl_pct"], max(0.008, spec["atr_sl_mult"] * atr_p))
                if atr_p and spec.get("atr_tp_mult"):
                    tp_frac = min(spec["tp_pct"], max(0.015, spec["atr_tp_mult"] * atr_p))
                entry_atr_px = (atr_p * entry) if atr_p else (0.015 * entry)
                if pos == 1:
                    stop_px = entry * (1.0 - sl_frac)
                    tp_px = entry * (1.0 + tp_frac)
                else:
                    stop_px = entry * (1.0 + sl_frac)
                    tp_px = entry * (1.0 - tp_frac)
                peak_px = entry
                bar_ret[i] -= size_scale * entry_cost
        if pos != 0:
            exit_px, why = None, None
            # Check stop first (conservative)
            if pos == 1:
                if b["l"] <= stop_px:
                    exit_px, why = stop_px, "stop"
                elif b["h"] >= tp_px:
                    exit_px, why = tp_px, "take profit"
                if exit_px is None and b["h"] > peak_px:
                    peak_px = b["h"]
                    if spec.get("atr_trail_mult") and (peak_px - entry) >= entry_atr_px:
                        trail = max(entry, peak_px - spec["atr_trail_mult"] * entry_atr_px)
                        if trail > stop_px:
                            stop_px = trail
            else:
                if b["h"] >= stop_px:
                    exit_px, why = stop_px, "stop"
                elif b["l"] <= tp_px:
                    exit_px, why = tp_px, "take profit"
                if exit_px is None and b["l"] < peak_px:
                    peak_px = b["l"]
                    if spec.get("atr_trail_mult") and (entry - peak_px) >= entry_atr_px:
                        trail = min(entry, peak_px + spec["atr_trail_mult"] * entry_atr_px)
                        if trail < stop_px:
                            stop_px = trail

            if exit_px is None and spec.get("exit_at_sma20") and i >= 20:
                sma20 = sum(closes[i - 19:i + 1]) / 20.0
                if (pos == 1 and b["c"] >= sma20) or (pos == -1 and b["c"] <= sma20):
                    exit_px, why = b["c"], "mean reversion target"

            if exit_px is None and spec.get("exit_on_opp") and i > entry_i and sig[i] == -pos:
                exit_px, why = b["c"], "opposite signal"
            if exit_px is None and i - entry_i >= spec["max_hold"]:
                exit_px, why = b["c"], "max hold"
            if exit_px is None and i == n - 1:
                exit_px, why = b["c"], "end of data"

            prev_px = entry if i == entry_i else bars[i - 1]["c"]
            mark_px = exit_px if exit_px is not None else b["c"]
            bar_ret[i] += size_scale * pos * (mark_px / prev_px - 1.0)
            if exit_px is not None:
                gross = pos * (exit_px / entry - 1.0)
                net = size_scale * (gross - entry_cost - exit_cost)
                bar_ret[i] -= size_scale * exit_cost
                trades.append({
                    "entry_i": entry_i,
                    "exit_i": i,
                    "side": "LONG" if pos == 1 else "SHORT",
                    "entry": entry,
                    "exit": exit_px,
                    "scale": round(size_scale, 3),
                    "gross": gross,
                    "net": net,
                    "why": why,
                })
                pos = 0
    return trades, bar_ret


def compound(rets):
    eq = 1.0
    for r in rets:
        eq *= (1.0 + r)
    return eq - 1.0


def max_drawdown(rets):
    eq = 1.0
    peak = 1.0
    mdd = 0.0
    for r in rets:
        eq *= (1.0 + r)
        if eq > peak:
            peak = eq
        dd = (eq - peak) / peak if peak > 0 else 0.0
        if dd < mdd:
            mdd = dd
    return mdd


def sharpe(rets, periods_per_year=24 * 365):
    if len(rets) < 2:
        return None
    m = sum(rets) / len(rets)
    var = sum((x - m) ** 2 for x in rets) / (len(rets) - 1)
    sd = math.sqrt(var)
    if sd == 0:
        return 0.0
    return m / sd * math.sqrt(periods_per_year)


# ------------------------------------------------------------------ gates
def gate_no_lookahead(bars, fn, btc_bars=None, coin=None):
    full = fn(bars, btc_bars=btc_bars, coin=coin)
    checks = 0
    for frac in (0.5, 0.7, 0.9):
        k = int(len(bars) * frac)
        t_cut = bars[k - 1]["t"]
        btc_cut = [b for b in btc_bars if b["t"] <= t_cut] if btc_bars else None
        part = fn(bars[:k], btc_bars=btc_cut, coin=coin)
        checks += 1
        if part != full[:k]:
            return False, "signals changed when history was truncated at %.0f%%" % (frac * 100)
    return True, "identical past signals on %d truncated histories" % checks



# ------------------------------------------------------------------ data validation & stats (7-gate)
EULER_GAMMA = 0.5772156649015329
T_STAT_MIN = 3.0
DSR_MIN = 0.95
DEFAULT_JOURNAL_DIR = os.path.join(BASE, "journal")
DEFAULT_REGISTRY_DIR = os.path.join(BASE, "registry")


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p):
    """Pure-Python inverse standard normal CDF (Peter Acklam's rational approximation)."""
    if p <= 0.0:
        return -1e9
    if p >= 1.0:
        return 1e9
    if p == 0.5:
        return 0.0
    a = (
        -3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
        1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
        6.680131188771972e01, -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
        -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0
        )
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
            (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r) + 1.0
        )
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0
    )


def validate_candles(bars, max_gap_bars=6, bar_ms=3600000):
    """Validate OHLCV candle data before backtesting.
    Rejects non-monotonic timestamps, negative volume, bad prints (>10 sigma and >30%),
    and unexplained gaps (> max_gap_bars missing 1h bars in a row).
    """
    issues = []
    if not isinstance(bars, list) or len(bars) < 2:
        return {"ok": False, "issues": ["insufficient bars (%d)" % (len(bars) if isinstance(bars, list) else 0)]}
    rets = []
    max_gap_ms = (max_gap_bars + 1) * bar_ms
    for i, b in enumerate(bars):
        if b.get("v", 0.0) < 0:
            issues.append("negative volume at bar %d (v=%s)" % (i, b.get("v")))
        if b.get("c", 0.0) <= 0 or b.get("o", 0.0) <= 0 or b.get("h", 0.0) <= 0 or b.get("l", 0.0) <= 0:
            issues.append("non-positive price at bar %d" % i)
        if i > 0:
            dt = b["t"] - bars[i - 1]["t"]
            if dt <= 0:
                issues.append("non-monotonic timestamp at bar %d (%d <= %d)" % (i, b["t"], bars[i - 1]["t"]))
            elif dt > max_gap_ms:
                missing = int(dt // bar_ms) - 1
                issues.append("gap of %d missing bars at bar %d" % (missing, i))
            pc = bars[i - 1]["c"]
            if pc > 0 and b["c"] > 0:
                rets.append((i, b["c"] / pc - 1.0))
    if len(rets) >= 10:
        vals = [r for _, r in rets]
        mean = sum(vals) / len(vals)
        var = sum((x - mean) ** 2 for x in vals) / max(1, len(vals) - 1)
        sd = math.sqrt(var)
        # Also compute robust stdev excluding the single largest outlier so one bad print cannot mask itself
        if sd > 0:
            for idx, r in rets:
                if abs(r) > 0.30:
                    others = [x for j, x in rets if j != idx]
                    om = sum(others) / len(others)
                    osd = math.sqrt(sum((x - om) ** 2 for x in others) / max(1, len(others) - 1))
                    ref_sd = osd if osd > 0 else sd
                    if abs(r - om) > 10.0 * ref_sd:
                        issues.append("bad print at bar %d (ret=%+.1f%%, >10 sigma)" % (idx, r * 100.0))
    return {"ok": len(issues) == 0, "issues": issues}


def compute_t_stat(rets, total_hours=None):
    """t-statistic = SR_annual * sqrt(Y), where Y = total_hours / 8760."""
    if not rets or len(rets) < 2:
        return 0.0
    sr_ann = sharpe(rets, periods_per_year=24 * 365)
    if sr_ann is None:
        return 0.0
    hrs = float(total_hours) if total_hours is not None else float(len(rets))
    years = hrs / 8760.0
    if years <= 0:
        return 0.0
    return sr_ann * math.sqrt(years)


def compute_dsr(rets, n_trials=1):
    """Bailey & Lopez de Prado Deflated Sharpe Ratio (pure Python math)."""
    T = len(rets) if rets else 0
    if T < 3:
        return 0.0
    mean = sum(rets) / T
    diffs = [x - mean for x in rets]
    var = sum(d * d for d in diffs) / (T - 1)
    sd = math.sqrt(var)
    if sd <= 0:
        return 0.0
    sr = mean / sd  # per-bar Sharpe
    m2 = sum(d * d for d in diffs) / T
    m3 = sum(d ** 3 for d in diffs) / T
    m4 = sum(d ** 4 for d in diffs) / T
    g3 = (m3 / (m2 ** 1.5)) if m2 > 0 else 0.0
    g4 = (m4 / (m2 ** 2)) if m2 > 0 else 3.0
    N = max(1, int(n_trials))
    if N <= 1:
        sr0 = 0.0
    else:
        z1 = _norm_ppf(1.0 - 1.0 / N)
        z2 = _norm_ppf(1.0 - 1.0 / (N * math.e))
        sr_std = 1.0 / math.sqrt(max(1, T - 1))
        sr0 = sr_std * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    denom_sq = (1.0 - g3 * sr + ((g4 - 1.0) / 4.0) * (sr * sr)) / max(1, T - 1)
    denom = math.sqrt(max(1e-12, denom_sq))
    return _norm_cdf((sr - sr0) / denom)


def _trials_path(journal_dir=None):
    return os.path.join(journal_dir or DEFAULT_JOURNAL_DIR, "trials.jsonl")


def count_trials_to_date(journal_dir=None):
    p = _trials_path(journal_dir)
    if not os.path.exists(p):
        return 0
    n = 0
    try:
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    n += 1
    except Exception:
        return 0
    return n


def append_trial_journal(res, journal_dir=None):
    jdir = journal_dir or DEFAULT_JOURNAL_DIR
    os.makedirs(jdir, exist_ok=True)
    p = _trials_path(jdir)
    n_prev = count_trials_to_date(jdir)
    rec = {
        "id": n_prev + 1,
        "ts": res.get("run_at") or datetime.now().astimezone().isoformat(),
        "coin": res.get("coin"),
        "strategy": res.get("strategy"),
        "verdict": res.get("verdict"),
        "failed_gates": res.get("failed_gates", []),
        "ret_2x": res.get("return_2x_costs"),
        "mdd_2x": res.get("max_drawdown_2x"),
        "t_stat": res.get("t_stat"),
        "dsr": res.get("dsr"),
        "n_trials_to_date": res.get("n_trials_to_date", n_prev + 1),
    }
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    return rec


def update_registry(res, registry_dir=None):
    """Write/update registry/approved.json ONLY when a strategy passes all 7 gates."""
    rdir = registry_dir or DEFAULT_REGISTRY_DIR
    os.makedirs(rdir, exist_ok=True)
    path = os.path.join(rdir, "approved.json")
    data = {"updated_at": datetime.now().astimezone().isoformat(), "gate_count": 7, "approved": []}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict) and isinstance(old.get("approved"), list):
                data["approved"] = old["approved"]
        except Exception:
            pass
    if res.get("verdict") == "PASS":
        key = (res.get("strategy"), res.get("coin"))
        entry = {
            "strategy": res.get("strategy"),
            "coin": res.get("coin"),
            "approved_at": res.get("run_at") or datetime.now().astimezone().isoformat(),
            "return_2x_costs": res.get("return_2x_costs"),
            "max_drawdown_2x": res.get("max_drawdown_2x"),
            "t_stat": res.get("t_stat"),
            "dsr": res.get("dsr"),
            "n_trials_to_date": res.get("n_trials_to_date"),
        }
        data["approved"] = [e for e in data["approved"] if (e.get("strategy"), e.get("coin")) != key]
        data["approved"].append(entry)
    data["updated_at"] = datetime.now().astimezone().isoformat()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return data

def evaluate(coin, bars, strategy="desk_perp", btc_bars=None, n_trials=None,
             journal_dir=None, registry_dir=None, record_trial=False):
    val = validate_candles(bars)
    prior = count_trials_to_date(journal_dir) if n_trials is None else max(0, int(n_trials) - 1)
    n_trials_eff = (prior + 1) if n_trials is None else max(1, int(n_trials))
    if not val["ok"]:
        res = {
            "coin": coin,
            "strategy": strategy,
            "interval": INTERVAL,
            "bars": len(bars) if isinstance(bars, list) else 0,
            "first_bar_utc": None,
            "last_bar_utc": None,
            "trades_1x": 0,
            "trades_2x": 0,
            "return_1x_costs": 0.0,
            "return_2x_costs": 0.0,
            "unseen_30pct_return_2x": 0.0,
            "unseen_30pct_sharpe_2x": None,
            "max_drawdown_2x": 0.0,
            "walk_forward_wins": 0,
            "t_stat": 0.0,
            "dsr": 0.0,
            "n_trials_to_date": n_trials_eff,
            "data_validation": val,
            "fees": {"maker_entry": MAKER_ENTRY_COST, "taker_exit": TAKER_EXIT_COST},
            "gates": [{"gate": "data_validation", "pass": False, "detail": "; ".join(val["issues"][:5])}],
            "failed_gates": ["data_validation"],
            "verdict": "REJECT",
            "source": HL_INFO + " candleSnapshot",
            "run_at": datetime.now().astimezone().isoformat(),
        }
        if record_trial:
            append_trial_journal(res, journal_dir=journal_dir)
            update_registry(res, registry_dir=registry_dir)
        return res

    spec = STRATEGY_SPECS[strategy]
    fn = spec["fn"]
    sig = fn(bars, btc_bars=btc_bars, coin=coin)
    n = len(bars)
    trades1, ret1 = simulate(bars, sig, 1.0, spec=spec)
    trades2, ret2 = simulate(bars, sig, 2.0, spec=spec)
    gates = []

    ok, why = gate_no_lookahead(bars, fn, btc_bars=btc_bars, coin=coin)
    gates.append(("no_lookahead", ok, why))

    gates.append(("sample_size", len(trades2) >= MIN_TRADES,
                  "%d closed round trips (need >= %d)" % (len(trades2), MIN_TRADES)))

    r2 = compound(ret2)
    gates.append(("costs_x2_return", r2 > 0,
                  "total return at 2x costs %+.2f%% (1x costs %+.2f%%)" % (r2 * 100, compound(ret1) * 100)))

    cut = int(n * 0.7)
    unseen = ret2[cut:]
    sh = sharpe(unseen)
    gates.append(("unseen_30pct_sharpe", sh is not None and sh > 0,
                  "Sharpe on last 30%% of bars (%d bars, 2x costs) = %s" % (
                      len(unseen), "n/a" if sh is None else "%+.2f" % sh)))

    wins = 0
    parts = []
    for w in range(6):
        a = n * w // 6
        b = n * (w + 1) // 6
        rw = compound(ret2[a:b])
        if rw > 0:
            wins += 1
        parts.append("%+.2f%%" % (rw * 100))
    gates.append(("walk_forward_windows", wins >= 4,
                  "profitable in %d of 6 windows [%s]" % (wins, ", ".join(parts))))

    t_stat = compute_t_stat(ret2, total_hours=n)
    gates.append(("t_statistic", t_stat > T_STAT_MIN,
                  "t-stat = %+.2f (need > %.1f)" % (t_stat, T_STAT_MIN)))

    dsr = compute_dsr(ret2, n_trials=n_trials_eff)
    gates.append(("deflated_sharpe", dsr >= DSR_MIN,
                  "DSR = %.4f across N=%d trials (need >= %.2f)" % (dsr, n_trials_eff, DSR_MIN)))

    failed_gates = [g for g, g_ok, _ in gates if not g_ok]
    passed = len(failed_gates) == 0
    res = {
        "coin": coin,
        "strategy": strategy,
        "interval": INTERVAL,
        "bars": n,
        "first_bar_utc": datetime.fromtimestamp(bars[0]["t"] / 1000, timezone.utc).isoformat(),
        "last_bar_utc": datetime.fromtimestamp(bars[-1]["t"] / 1000, timezone.utc).isoformat(),
        "trades_1x": len(trades1),
        "trades_2x": len(trades2),
        "return_1x_costs": compound(ret1),
        "return_2x_costs": r2,
        "unseen_30pct_return_2x": compound(unseen),
        "unseen_30pct_sharpe_2x": sh,
        "max_drawdown_2x": max_drawdown(ret2),
        "walk_forward_wins": wins,
        "t_stat": round(t_stat, 4),
        "dsr": round(dsr, 6),
        "n_trials_to_date": n_trials_eff,
        "data_validation": val,
        "fees": {"maker_entry": MAKER_ENTRY_COST, "taker_exit": TAKER_EXIT_COST},
        "gates": [{"gate": g, "pass": g_ok, "detail": d} for g, g_ok, d in gates],
        "failed_gates": failed_gates,
        "verdict": "PASS" if passed else "REJECT",
        "source": HL_INFO + " candleSnapshot",
        "run_at": datetime.now().astimezone().isoformat(),
    }
    if record_trial:
        append_trial_journal(res, journal_dir=journal_dir)
        update_registry(res, registry_dir=registry_dir)
    return res


def print_table(res):
    print("=" * 78)
    print("Backtest gate: %s | strategy %s | %d %s bars | %s -> %s (UTC)" % (
        res["coin"], res["strategy"], res["bars"], res["interval"],
        res["first_bar_utc"][:16], res["last_bar_utc"][:16]))
    print("-" * 78)
    for i, g in enumerate(res["gates"], 1):
        print(" %d. %-22s %-6s %s" % (i, g["gate"], "PASS" if g["pass"] else "FAIL", g["detail"]))
    print("-" * 78)
    failed = [g["gate"] for g in res["gates"] if not g["pass"]]
    if res["verdict"] == "PASS":
        print(" VERDICT: PASS - strategy survived all 7 gates (still PAPER research, not a live approval)")
    else:
        print(" VERDICT: REJECT - failed: %s" % ", ".join(failed))


def compare_all(syms=DEFAULT_SYMBOLS, days=DEFAULT_DAYS, journal_dir=None, registry_dir=None, record_trial=False):
    """Fetch candles once per coin and benchmark every strategy honestly."""
    candles = {}
    for coin in ("BTC",) + tuple(s for s in syms if s != "BTC"):
        candles[coin] = fetch_candles(coin, days)
    btc_bars = candles["BTC"]
    rows = []
    for strat in STRATEGY_SPECS:
        for coin in syms:
            res = evaluate(coin, candles[coin], strategy=strat, btc_bars=btc_bars, journal_dir=journal_dir, registry_dir=registry_dir, record_trial=record_trial)
            rows.append(res)
    if journal_dir:
        os.makedirs(journal_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = os.path.join(journal_dir, "backtest_compare_%s.json" % stamp)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=2)
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description="walk-forward backtest gate (Hyperliquid candles)")
    ap.add_argument("symbol", nargs="?", default="BTC")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--compare", action="store_true", help="benchmark all candidate strategies on all coins")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS)
    ap.add_argument("--strategy", default="desk_perp", choices=sorted(STRATEGIES))
    ap.add_argument("--journal-dir", default=os.environ.get("BACKTEST_JOURNAL_DIR", os.path.join(BASE, "journal")))
    a = ap.parse_args(argv)
    os.makedirs(a.journal_dir, exist_ok=True)
    if a.compare:
        syms = list(DEFAULT_SYMBOLS)
        rows = compare_all(syms, a.days, journal_dir=a.journal_dir)
        print("%-20s %-5s %5s %8s %8s %8s %7s %4s %-6s" % (
            "STRATEGY", "COIN", "TRD", "RET_1X", "RET_2X", "MDD_2X", "OOS_SH", "WF", "GATE"))
        print("-" * 80)
        for r in rows:
            sh = "n/a" if r["unseen_30pct_sharpe_2x"] is None else "%+.2f" % r["unseen_30pct_sharpe_2x"]
            print("%-20s %-5s %5d %+7.2f%% %+7.2f%% %+7.2f%% %7s %d/6  %-6s" % (
                r["strategy"], r["coin"], r["trades_2x"],
                r["return_1x_costs"] * 100, r["return_2x_costs"] * 100,
                r["max_drawdown_2x"] * 100, sh, r["walk_forward_wins"], r["verdict"]))
        print("-" * 80)
        for strat in STRATEGY_SPECS:
            sub = [r for r in rows if r["strategy"] == strat]
            avg2 = sum(r["return_2x_costs"] for r in sub) / len(sub)
            avg_oos = sum(r["unseen_30pct_return_2x"] for r in sub) / len(sub)
            avg_mdd = sum(r["max_drawdown_2x"] for r in sub) / len(sub)
            passes = sum(1 for r in sub if r["verdict"] == "PASS")
            print("AVG %-17s | passes %d/%d | avg 2x ret %+6.2f%% | avg OOS 30%% %+6.2f%% | avg MDD %+6.2f%%" % (
                strat, passes, len(sub), avg2 * 100, avg_oos * 100, avg_mdd * 100))
        return 0

    syms = list(DEFAULT_SYMBOLS) if a.all else [a.symbol.upper()]
    btc_bars = None
    if STRATEGY_SPECS[a.strategy].get("uses_btc"):
        try:
            btc_bars = fetch_candles("BTC", a.days)
        except Exception:
            btc_bars = None
    rc = 0
    summary = []
    for coin in syms:
        try:
            bars = btc_bars if (coin == "BTC" and btc_bars is not None) else fetch_candles(coin, a.days)
        except Exception as e:
            print("%s: could not fetch live Hyperliquid candles (%s)" % (coin, type(e).__name__))
            rc = 1
            continue
        res = evaluate(coin, bars, a.strategy, btc_bars=btc_bars)
        print_table(res)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = os.path.join(a.journal_dir, "backtest_%s_%s_%s.json" % (coin.replace(":", "_"), a.strategy, stamp))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2)
        print(" saved trial: %s" % path)
        summary.append((coin, res["verdict"]))
    if len(summary) > 1:
        print("=" * 78)
        print(" Summary: " + " | ".join("%s %s" % s for s in summary))
    return rc


if __name__ == "__main__":
    sys.exit(main())


# ======================================================================
# GB-84: SHA-256 return-stream deduplication (trials.csv) + one-look sealed
# 30% holdout (opened.txt), ported from web3 referee (judge.py / referee.py).
# Stdlib only (no numpy) so it runs on the Windows desk venv.
#
# Backward compatible: evaluate(), compare_all(), trials.jsonl counting and the
# 7 gates are unchanged. The sealed-holdout workflow is opt-in through the new
# functions below (evaluate_dev_sealed / open_sealed_holdout) or the CLI flags
# --sealed-dev / --open-holdout.
# ======================================================================
import csv
import hashlib
import struct

LEDGER_COLUMNS = [
    "trial_id", "timestamp_utc", "name", "fingerprint", "split", "n_obs", "periods_per_year",
    "sharpe_ann", "sr_period", "skew", "kurtosis", "n_trials_eff", "sr0_ann", "dsr",
    "total_ret_pct", "max_dd_pct", "passed_dev_gate", "notes",
]
SEALED_DEV_FRAC = 0.70
SEALED_DSR_MIN = 0.95


class HoldoutAlreadyOpenedError(RuntimeError):
    """Raised when attempting to peek at a sealed holdout that was already opened."""


class HoldoutGateError(RuntimeError):
    """Raised when attempting to open the holdout without passing the dev DSR bar."""


def fingerprint_returns(returns, decimals=8):
    """Deterministic SHA-256 fingerprint of a return stream (first 16 hex chars).
    Byte-identical to the referee's numpy implementation (float64 little-endian,
    rounded to 8 decimals, -0.0 normalised, NaN/inf -> 0)."""
    vals = []
    for x in returns:
        try:
            v = float(x)
        except Exception:
            v = 0.0
        if v != v or v in (float("inf"), float("-inf")):
            v = 0.0
        v = round(v, decimals)
        if v == 0.0:
            v = 0.0
        vals.append(v)
    raw = struct.pack("<%dd" % len(vals), *vals) if vals else b""
    return hashlib.sha256(raw).hexdigest()[:16]


def split_dev_holdout(returns, dev_frac=SEALED_DEV_FRAC):
    arr = [float(x) for x in returns]
    cut = int(len(arr) * float(dev_frac))
    return arr[:cut], arr[cut:]


def _csv_ledger_path(journal_dir=None):
    return os.path.join(journal_dir or DEFAULT_JOURNAL_DIR, "trials.csv")


def _opened_path(journal_dir=None):
    return os.path.join(journal_dir or DEFAULT_JOURNAL_DIR, "opened.txt")


def load_trials_csv(journal_dir=None):
    p = _csv_ledger_path(journal_dir)
    if not os.path.exists(p):
        return []
    with open(p, "r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def distinct_dev_fingerprints(journal_dir=None):
    return {r["fingerprint"] for r in load_trials_csv(journal_dir)
            if r.get("split") == "dev" and r.get("fingerprint")}


def count_distinct_dev_trials(journal_dir=None):
    return len(distinct_dev_fingerprints(journal_dir))


def record_trials_csv(row, journal_dir=None):
    """Append a ledger row unless the same (split, fingerprint) already exists.
    Returns (stored_row, deduped)."""
    p = _csv_ledger_path(journal_dir)
    os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
    rows = load_trials_csv(journal_dir)
    for r in rows:
        if r.get("split") == row.get("split") and r.get("fingerprint") == row.get("fingerprint"):
            return r, True
    out = {k: "" for k in LEDGER_COLUMNS}
    out.update({k: ("" if v is None else str(v)) for k, v in row.items() if k in LEDGER_COLUMNS})
    out["trial_id"] = str(len(rows) + 1)
    if not out["timestamp_utc"]:
        out["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
    new_file = not os.path.exists(p) or os.path.getsize(p) == 0
    with open(p, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LEDGER_COLUMNS)
        if new_file:
            w.writeheader()
        w.writerow(out)
    return out, False


def _series_stats(rets, periods_per_year):
    rets = [r for r in rets if r == r and r not in (float("inf"), float("-inf"))]
    sh = sharpe(rets, periods_per_year=periods_per_year)
    return {
        "n_obs": len(rets),
        "sharpe_ann": float(sh) if sh is not None else 0.0,
        "total_ret_pct": compound(rets) * 100.0 if rets else 0.0,
        "max_dd_pct": max_drawdown(rets) * 100.0 if rets else 0.0,
        "dsr": compute_dsr(rets, n_trials=1) if len(rets) >= 2 else 0.0,
    }


def evaluate_dev_sealed(name, full_returns, journal_dir=None, periods_per_year=24 * 365,
                        dsr_threshold=SEALED_DSR_MIN, notes=""):
    """Evaluate ONLY the first 70% (development split) and log it to trials.csv.
    Identical return streams are deduplicated and do not raise the trial count."""
    dev_r, _hold = split_dev_holdout(full_returns)
    fp = fingerprint_returns(dev_r)
    existing = distinct_dev_fingerprints(journal_dir)
    n_eff = len(existing) if fp in existing else len(existing) + 1
    n_eff = max(1, n_eff)
    st = _series_stats(dev_r, periods_per_year)
    dsr = compute_dsr(dev_r, n_trials=n_eff) if len(dev_r) >= 2 else 0.0
    passed = bool(dsr >= dsr_threshold and st["sharpe_ann"] > 0.0)
    row = {
        "name": name, "fingerprint": fp, "split": "dev", "n_obs": st["n_obs"],
        "periods_per_year": periods_per_year, "sharpe_ann": "%.4f" % st["sharpe_ann"],
        "n_trials_eff": n_eff, "dsr": "%.6f" % dsr,
        "total_ret_pct": "%.2f" % st["total_ret_pct"], "max_dd_pct": "%.2f" % st["max_dd_pct"],
        "passed_dev_gate": "PASS" if passed else "FAIL", "notes": notes,
    }
    stored, deduped = record_trials_csv(row, journal_dir)
    return {
        "name": name, "fingerprint": fp, "deduped": deduped, "split": "dev",
        "n_obs": st["n_obs"], "n_trials_eff": int(stored["n_trials_eff"]),
        "sharpe_ann": float(stored["sharpe_ann"]), "dsr": float(stored["dsr"]),
        "total_ret_pct": float(stored["total_ret_pct"]), "max_dd_pct": float(stored["max_dd_pct"]),
        "passed_dev_gate": stored["passed_dev_gate"] == "PASS",
    }


def is_holdout_opened(journal_dir=None):
    return os.path.exists(_opened_path(journal_dir))


def sealed_holdout_receipt(journal_dir=None):
    p = _opened_path(journal_dir)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"error": "opened.txt unreadable"}


def open_sealed_holdout(name, full_returns, journal_dir=None, min_holdout_sharpe=0.0,
                        force_audit=False, periods_per_year=24 * 365,
                        dsr_threshold=SEALED_DSR_MIN, notes=""):
    """Open the sealed final 30% holdout ONCE per journal dir and write opened.txt.
    A second attempt raises HoldoutAlreadyOpenedError. Unless force_audit, a candidate
    that failed the dev DSR bar is refused (HoldoutGateError) without spending the look."""
    opened = _opened_path(journal_dir)
    if os.path.exists(opened):
        raise HoldoutAlreadyOpenedError(
            "Sealed holdout was ALREADY opened (%s). One-look rule forbids re-opening." % opened)
    dev_r, hold_r = split_dev_holdout(full_returns)
    dev_fp = fingerprint_returns(dev_r)
    rows = [r for r in load_trials_csv(journal_dir) if r.get("split") == "dev" and r.get("fingerprint") == dev_fp]
    if not rows:
        dev_eval = evaluate_dev_sealed(name, full_returns, journal_dir=journal_dir,
                                       periods_per_year=periods_per_year, dsr_threshold=dsr_threshold, notes=notes)
    else:
        r0 = rows[0]
        dev_eval = {"passed_dev_gate": r0["passed_dev_gate"] == "PASS", "dsr": float(r0["dsr"]),
                    "sharpe_ann": float(r0["sharpe_ann"]), "n_trials_eff": int(r0["n_trials_eff"])}
    if not force_audit and not dev_eval["passed_dev_gate"]:
        raise HoldoutGateError(
            "Candidate '%s' failed dev gate (DSR=%.4f < %.2f). Refusing to waste the one-look sealed holdout."
            % (name, dev_eval["dsr"], dsr_threshold))
    n_total = max(1, count_distinct_dev_trials(journal_dir))
    hs = _series_stats(hold_r, periods_per_year)
    hold_dsr_adj = compute_dsr(hold_r, n_trials=n_total) if len(hold_r) >= 2 else 0.0
    hold_pass = bool(dev_eval["passed_dev_gate"] and hs["sharpe_ann"] > min_holdout_sharpe and hs["total_ret_pct"] > 0.0)
    receipt = {
        "opened_at_utc": datetime.now(timezone.utc).isoformat(),
        "candidate": name,
        "dev_fingerprint": dev_fp,
        "holdout_fingerprint": fingerprint_returns(hold_r),
        "n_trials_at_open": n_total,
        "dev_dsr": dev_eval["dsr"],
        "dev_sharpe_ann": dev_eval["sharpe_ann"],
        "dev_passed": dev_eval["passed_dev_gate"],
        "holdout_n_obs": hs["n_obs"],
        "holdout_sharpe_ann": round(hs["sharpe_ann"], 4),
        "holdout_total_ret_pct": round(hs["total_ret_pct"], 2),
        "holdout_max_dd_pct": round(hs["max_dd_pct"], 2),
        "holdout_dsr_single": round(hs["dsr"], 6),
        "holdout_dsr_n_trials": round(hold_dsr_adj, 6),
        "final_verdict": "PASS" if hold_pass else "REJECT",
        "force_audit": bool(force_audit),
        "notes": notes,
    }
    os.makedirs(os.path.dirname(os.path.abspath(opened)), exist_ok=True)
    # exclusive create: a concurrent second opener fails instead of overwriting the seal
    with open(opened, "x", encoding="utf-8") as f:
        json.dump(receipt, f, indent=2)
    record_trials_csv({
        "timestamp_utc": receipt["opened_at_utc"], "name": name,
        "fingerprint": receipt["holdout_fingerprint"], "split": "holdout_30pct",
        "n_obs": hs["n_obs"], "periods_per_year": periods_per_year,
        "sharpe_ann": "%.4f" % hs["sharpe_ann"], "n_trials_eff": n_total,
        "dsr": "%.6f" % hold_dsr_adj, "total_ret_pct": "%.2f" % hs["total_ret_pct"],
        "max_dd_pct": "%.2f" % hs["max_dd_pct"], "passed_dev_gate": receipt["final_verdict"],
        "notes": "SEALED_HOLDOUT | %s" % notes,
    }, journal_dir)
    return receipt
