"""Timeless Desk: one Python service running the 8 agents.
Agents never call each other; every exchange of information between agents
goes through queue_messages in db.sqlite."""
import math
import os
import signal
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
os.chdir(BASE)

import db  # noqa: E402
import market
import macro_calendar  # noqa: E402
import prediction  # noqa: E402  (PREDICT agent, PAPER-only Polymarket 15m/1h crypto sleeve)
try:
    import intel  # noqa: E402  (GB-27 live market Intel engine)
except Exception:  # Intel must never stop the desk
    intel = None
try:
    import fundamentals  # noqa: E402  (GB-65 macro calendar + live news shock guard)
except Exception:  # Fundamentals must never stop the desk
    fundamentals = None

LOG = os.path.join(BASE, "logs", "desk.log")
os.makedirs(os.path.dirname(LOG), exist_ok=True)


def log(msg):
    with open(LOG, "a") as f:
        f.write("%s %s\n" % (db.ts(), msg))


def load_env():
    env = {}
    try:
        with open(os.path.join(BASE, ".env")) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    return env


ENV = load_env()
STOP = threading.Event()

# Strategy thresholds (NOT hard risk limits; the hard limits live only in risk.py)
HAWKES_BETA = 0.5             # per second decay
HAWKES_SPIKE_RATIO = 3.0      # intensity >= 3x its own trailing baseline
BOOK_STALE_SECONDS = 5
MIN_BOOK_DEPTH_USD = 5000.0   # liquidity within 0.5% of mid, both sides
MAX_ABS_FUNDING = 0.0005      # per hour
PERPS_SCAN_SECONDS = 20
MEME_SCAN_SECONDS = 60
SHADOW_REFRESH_SECONDS = 600
FLAG_TTL = 180
HOLD_HOURS = 1.0              # edge denominator: 1h evaluation horizon
MAJORITY = 5                  # of 8 agents
# BRAIN Perps active-voter majority (GB-13). ABSTAIN votes are non-directional and
# are excluded from the denominator. A side wins only with a minimum quorum of
# active (LONG + SHORT) votes AND a strict majority of those active votes.
MIN_ACTIVE_VOTES = 3


def perps_vote_tally(votes):
    """Tally BRAIN's Perps votes, ignoring ABSTAIN (and any non LONG/SHORT value).

    Returns dict: side ("LONG"/"SHORT" when passed, else None), long, short,
    active (= long + short), abstain, total, p (winner share of active votes),
    status ("PASS", "TIE", "NO_MAJORITY" or "QUORUM"), reason (decision text).
    """
    vals = list(votes.values()) if isinstance(votes, dict) else list(votes or [])
    L = sum(1 for x in vals if x == "LONG")
    S = sum(1 for x in vals if x == "SHORT")
    total = len(vals)
    active = L + S
    abstain = total - active
    out = {"side": None, "long": L, "short": S, "active": active, "abstain": abstain,
           "total": total, "p": 0.0, "status": None, "reason": ""}
    if active < MIN_ACTIVE_VOTES:
        out["status"] = "QUORUM"
        out["reason"] = "insufficient quorum (long %d, short %d of %d active; need >=%d; %d abstain)" % (
            L, S, active, MIN_ACTIVE_VOTES, abstain)
        return out
    if L > active / 2.0:
        out.update(side="LONG", p=L / float(active), status="PASS")
    elif S > active / 2.0:
        out.update(side="SHORT", p=S / float(active), status="PASS")
    elif L == S:
        out["status"] = "TIE"
        out["reason"] = "no majority, tie (long %d, short %d of %d active; %d abstain)" % (L, S, active, abstain)
    else:
        out["status"] = "NO_MAJORITY"
        out["reason"] = "no majority (long %d, short %d of %d active; %d abstain)" % (L, S, active, abstain)
    return out


def intel_summary(ci, vote):
    """GB-27: short live Intel reading for BRAIN decision logs."""
    if not isinstance(ci, dict) or ci.get("pressure") is None:
        return "intel=n/a"
    try:
        p = float(ci["pressure"])
        age = ci.get("age_sec")
        txt = "intel=%+.2f %s" % (p, ci.get("lean") or "")
        if not ci.get("fresh", True):
            txt += " stale"
        txt += "->%s" % vote
        if isinstance(age, (int, float)):
            txt += " (%ds old)" % int(age)
        return txt
    except Exception:
        return "intel=n/a"


MEME_PAPER_FEE = 0.0025       # conservative simulated DEX swap fee per side (paper only)
MEME_MIN_AGE_FOR_BASELINE = 3600
# Funding-rate awareness (strategy rule, not a hard risk limit). Hyperliquid funding is
# hourly; positive = longs pay shorts. A perp entry that would PAY more than this
# against its direction is skipped (0.0001/h = 0.01%/h ~= 88%/yr).
FUNDING_AGAINST_MAX = 0.0001
# Maker-first discipline (PAPER simulation): perp entries rest passively at the near
# touch (LONG joins the best bid, SHORT joins the best ask) and pay the Hyperliquid
# maker fee when filled; exits / stops / kill closes stay taker.
PERP_MAKER_FEE = 0.00015       # 0.015%
MAX_ENTRY_SPREAD = 0.0015     # skip perp entries when the live spread is wider than 0.15%
# Funding-flip exit (ALARM): a sign change alone is not enough. Hyperliquid funding often
# wiggles through zero by a few millionths (+0.000004 -> -0.000006), which is noise.
# The exit only fires when funding turned MEANINGFULLY against the position:
#   LONG : funding >= +FUNDING_FLIP_MIN (longs paying)  AND (entry funding <= 0  OR funding rose by >= FUNDING_FLIP_MIN)
#   SHORT: funding <= -FUNDING_FLIP_MIN (shorts paying) AND (entry funding >= 0  OR funding fell by >= FUNDING_FLIP_MIN)
FUNDING_FLIP_MIN = 0.00005    # 0.005%/hr
# Dedicated price-feed refresher: one lightweight allMids POST every ~1.8 s keeps a
# thread-safe mid cache and refreshes open PERPS last_price / alarm_seen_at, so slower
# work elsewhere (l2Book / metaAndAssetCtxs calls, HIP-4 scans, readiness sync) can
# never make ALARM believe it is blind while Hyperliquid is actually reachable.
PRICE_FEED_SECONDS = 1.8
# BTC regime filter + volatility-scaled Perp sizing (strategy rules; hard limits live only in risk.py)
BTC_REGIME_BLOCK_PCT = 1.2         # block alt SHORT if BTC 1h >= +1.2%, block alt LONG if BTC 1h <= -1.2%
BTC_REGIME_4H_BLOCK_PCT = 2.5      # block alt SHORT if BTC 4h >= +2.5%, block alt LONG if BTC 4h <= -2.5%
BTC_REGIME_TIGHTEN_PCT = 2.0       # tighten open counter-trend alt stop when BTC 1h moves >= 2.0% against it
COUNTER_TREND_TIGHT_STOP_PCT = 0.025  # max -2.5% from entry (or breakeven if already in profit)
# GB-17: D2 Perps exits (60-day backtest winner). PERPS sleeve only; risk.py untouched.
D2_BE_AFTER = 0.03       # move Perps stop to breakeven once peak gain >= +3%
D2_TP1 = 0.04            # partial take-profit #1: bank 50% at +4%
D2_TP1_FRACTION = 0.50   # fraction of the ORIGINAL position closed at TP1
D2_TP2 = 0.08            # full take-profit #2: close the rest at +8%
VOL_TARGET_ATR_PCT = 0.012         # 1.2% hourly ATR baseline -> 1.0x size
VOL_SCALE_MIN = 0.35               # clamp floor for high-beta alts (TAO, WIF, etc.)
VOL_SCALE_MAX = 1.00               # never exceed 1.0x of risk.py ceiling
# Market-mode transient API-hiccup cache: survive 1-2 failed candle fetches (up to 180 s)
# without falsely flipping CALM -> NO_BUYS, while real drops still flip immediately.
MARKET_MODE_CACHE_TTL = 180.0
MARKET_MODE_MAX_MISSES = 3


def funding_against(side, funding):
    """True when opening 'side' would pay excessive funding. funding None -> False."""
    if funding is None:
        return False
    if side == "LONG":
        return funding > FUNDING_AGAINST_MAX
    if side == "SHORT":
        return funding < -FUNDING_AGAINST_MAX
    return False


def funding_flip_adverse(side, entry_funding, funding):
    """True only when funding flipped MEANINGFULLY against an open perp position.

    Microscopic sign flips around zero (e.g. +0.000004 -> -0.000006) return False."""
    if entry_funding is None or funding is None:
        return False
    try:
        e0, f = float(entry_funding), float(funding)
    except Exception:
        return False
    if side == "LONG":
        if f < FUNDING_FLIP_MIN:          # longs are not paying meaningfully
            return False
        return e0 <= 0 or (f - e0) >= FUNDING_FLIP_MIN
    if side == "SHORT":
        if f > -FUNDING_FLIP_MIN:         # shorts are not paying meaningfully
            return False
        return e0 >= 0 or (e0 - f) >= FUNDING_FLIP_MIN
    return False


def btc_regime_blocks_entry(coin, side, btc_1h_pct, btc_4h_pct=None):
    """Return (blocked, reason) for non-BTC perp entries running against a strong BTC move."""
    if not coin or str(coin).upper() == "BTC":
        return False, None
    if btc_1h_pct is not None:
        if side == "SHORT" and btc_1h_pct >= BTC_REGIME_BLOCK_PCT:
            return True, "BTC regime filter: BTC 1h %+.2f%% >= +%.1f%% (blocking %s SHORT)" % (
                btc_1h_pct, BTC_REGIME_BLOCK_PCT, coin)
        if side == "LONG" and btc_1h_pct <= -BTC_REGIME_BLOCK_PCT:
            return True, "BTC regime filter: BTC 1h %+.2f%% <= -%.1f%% (blocking %s LONG)" % (
                btc_1h_pct, BTC_REGIME_BLOCK_PCT, coin)
    if btc_4h_pct is not None:
        if side == "SHORT" and btc_4h_pct >= BTC_REGIME_4H_BLOCK_PCT:
            return True, "BTC regime filter: BTC 4h %+.2f%% >= +%.1f%% (blocking %s SHORT)" % (
                btc_4h_pct, BTC_REGIME_4H_BLOCK_PCT, coin)
        if side == "LONG" and btc_4h_pct <= -BTC_REGIME_4H_BLOCK_PCT:
            return True, "BTC regime filter: BTC 4h %+.2f%% <= -%.1f%% (blocking %s LONG)" % (
                btc_4h_pct, BTC_REGIME_4H_BLOCK_PCT, coin)
    return False, None


def counter_trend_tight_stop(coin, side, entry_price, current_stop, current_price, btc_1h_pct):
    """Return a tighter stop_price for an open counter-trend altcoin position when BTC surges/dumps >= 2%,
    or None if no tightening is needed. Never loosens an existing stop."""
    if not coin or str(coin).upper() == "BTC" or btc_1h_pct is None or not entry_price or not current_stop:
        return None
    if side == "SHORT" and btc_1h_pct >= BTC_REGIME_TIGHTEN_PCT:
        if current_price is not None and current_price < entry_price:
            target = float(entry_price)  # lock breakeven
        else:
            target = float(entry_price) * (1.0 + COUNTER_TREND_TIGHT_STOP_PCT)
        return target if target < float(current_stop) else None
    if side == "LONG" and btc_1h_pct <= -BTC_REGIME_TIGHTEN_PCT:
        if current_price is not None and current_price > entry_price:
            target = float(entry_price)  # lock breakeven
        else:
            target = float(entry_price) * (1.0 - COUNTER_TREND_TIGHT_STOP_PCT)
        return target if target > float(current_stop) else None
    return None


def vol_scale_factor(atr_pct):
    """Inverse-volatility sizing multiplier in [VOL_SCALE_MIN, VOL_SCALE_MAX] (strictly <= 1.0)."""
    if atr_pct is None or atr_pct <= 0:
        return VOL_SCALE_MAX
    raw = VOL_TARGET_ATR_PCT / float(atr_pct)
    return max(VOL_SCALE_MIN, min(VOL_SCALE_MAX, raw))


def resolve_market_mode(b1, s1, now, cache):
    """Compute (mode, eff_b1, eff_s1, used_cache, warn_msg) with transient API-hiccup caching.
    Genuine drops (BTC <= -3% or SOL <= -5%) trigger NO_BUYS immediately on the first read.
    Up to 2 transient None fetches within MARKET_MODE_CACHE_TTL (180 s) reuse the last good reading."""
    if b1 is not None and s1 is not None:
        cache["b1"] = float(b1)
        cache["s1"] = float(s1)
        cache["ts"] = float(now)
        cache["misses"] = 0
        eff_b1, eff_s1 = float(b1), float(s1)
        used_cache, warn = False, None
    else:
        cache["misses"] = int(cache.get("misses", 0)) + 1
        last_b1 = cache.get("b1")
        last_s1 = cache.get("s1")
        last_ts = cache.get("ts")
        age = (float(now) - float(last_ts)) if last_ts is not None else 1e9
        if (last_b1 is not None and last_s1 is not None
                and cache["misses"] < MARKET_MODE_MAX_MISSES
                and age <= MARKET_MODE_CACHE_TTL):
            eff_b1, eff_s1 = float(last_b1), float(last_s1)
            used_cache = True
            warn = "transient 1h candle miss #%d (using %.0fs-old cache: BTC %+.2f%%, SOL %+.2f%%)" % (
                cache["misses"], age, eff_b1, eff_s1)
        else:
            return "NO_BUYS", b1, s1, False, None

    if eff_b1 <= -3.0 or eff_s1 <= -5.0:
        mode = "NO_BUYS"
    elif eff_b1 <= -2.0 or eff_s1 <= -3.0:
        mode = "CAREFUL"
    else:
        mode = "CALM"
    return mode, eff_b1, eff_s1, used_cache, warn


def funding_txt(funding):
    return "unknown" if funding is None else "%+.5f%%/hr" % (funding * 100.0)


CHOP_7D_MIN_PCT = 6.0
WEEKLY_LOSS_LIMIT_PCT = -0.06
MAX_PERP_HOLD_HOURS = 24.0
# GB-71: a PERPS position held >= PERPS_RED_STALE_HOLD_HOURS whose net unrealized PnL (including the
# entry fee already booked in realized_usd, and any banked partial exits) is <= 0 is closed by ALARM
# with "ALARM: stale red hold (12h)". Profitable Perps keep the 24h max hold and the D2 exits.
# Override with env PERPS_RED_STALE_HOLD_HOURS (hours); 0 or negative disables the rule.
try:
    PERPS_RED_STALE_HOLD_HOURS = float(ENV.get("PERPS_RED_STALE_HOLD_HOURS") or os.environ.get("PERPS_RED_STALE_HOLD_HOURS") or 12.0)
except (TypeError, ValueError):
    PERPS_RED_STALE_HOLD_HOURS = 12.0


def stale_red_hold_due(pos, px, now=None, hours=None):
    """GB-71: True when an open PERPS position is >= hours old AND its net unrealized PnL at px is <= 0."""
    hours = PERPS_RED_STALE_HOLD_HOURS if hours is None else hours
    if hours is None or hours <= 0 or not pos["opened_at"] or not px or not pos["entry_price"]:
        return False
    od = db._parse_ts(pos["opened_at"])
    if od is None:
        return False
    if ((now or db.now_local()) - od).total_seconds() < hours * 3600.0:
        return False
    sgn = 1 if pos["side"] == "LONG" else -1
    frac = pos["remaining_frac"] if pos["remaining_frac"] is not None else 1.0
    net = (pos["realized_usd"] or 0.0) + sgn * (float(px) / float(pos["entry_price"]) - 1.0) * float(pos["size_usd"]) * frac
    return net <= 0.0
AUTO_DEMOTE_DRAWDOWN_PCT = -0.12


def check_weekly_and_demotion(conn, now=None, drawdown_limit=AUTO_DEMOTE_DRAWDOWN_PCT):
    """Check rolling 7-day weekly loss limit (-6%) and LIVE peak-to-trough auto-demotion (-12%).
    Returns dict describing any action taken (or {'action': None})."""
    st = db.state(conn)
    if st is None or st["kill_switch"]:
        return {"action": None}
    rm = db.get_runtime_mode(conn)
    mode = rm["mode"]

    # 1. Rolling 7-day weekly loss limit (-6%)
    wk = db.weekly_realized_pnl_pct(conn, now=now)
    if wk["pnl_pct"] <= WEEKLY_LOSS_LIMIT_PCT:
        if mode == "LIVE":
            db.set_runtime_mode(conn, "PAPER", 0.0, "auto_demote_weekly")
            msg = "AUTO-DEMOTE to PAPER: 7-day realized loss %.2f%% ($%+.2f) <= %.0f%% limit" % (
                wk["pnl_pct"] * 100.0, wk["pnl_usd"], WEEKLY_LOSS_LIMIT_PCT * 100.0)
            db.event(conn, "AUTO_DEMOTE", msg)
            db.publish(conn, "MONITOR", "chief.alert", "DESK", {"text": msg})
            return {"action": "AUTO_DEMOTE_WEEKLY", "weekly": wk}
        if not db.is_entries_paused(conn, "PAPER"):
            db.set_scoped_entries_paused(conn, "PAPER", True, by="weekly_limit")
            msg = "WEEKLY LOSS LIMIT: 7-day PAPER loss %.2f%% ($%+.2f) <= %.0f%% -> entries paused (/resume to continue)" % (
                wk["pnl_pct"] * 100.0, wk["pnl_usd"], WEEKLY_LOSS_LIMIT_PCT * 100.0)
            db.event(conn, "WEEKLY_LIMIT", msg)
            db.publish(conn, "MONITOR", "chief.alert", "DESK", {"text": msg})
            return {"action": "PAUSE_WEEKLY_PAPER", "weekly": wk}

    if mode == "LIVE" and not db.is_entries_paused(conn, "PAPER"):
        # The parallel PAPER ledger has the same weekly loss limit, measured on its own results.
        pwk = db.weekly_realized_pnl_pct(conn, now=now, mode="PAPER")
        if pwk["pnl_pct"] <= WEEKLY_LOSS_LIMIT_PCT:
            db.set_scoped_entries_paused(conn, "PAPER", True, by="weekly_limit")
            msg = "WEEKLY LOSS LIMIT: 7-day PAPER loss %.2f%% ($%+.2f) <= %.0f%% -> entries paused (/resume to continue)" % (
                pwk["pnl_pct"] * 100.0, pwk["pnl_usd"], WEEKLY_LOSS_LIMIT_PCT * 100.0)
            db.event(conn, "WEEKLY_LIMIT", msg)
            db.publish(conn, "MONITOR", "chief.alert", "DESK", {"text": msg})

    # 2. LIVE Auto-Demotion on 2x backtest drawdown (default -12% from live peak equity)
    if mode == "LIVE":
        keys = st.keys()
        live_eq = st["live_equity_usd"] if "live_equity_usd" in keys else None
        if live_eq is not None and float(live_eq) > 0:
            live_eq = float(live_eq)
            peak = st["live_peak_equity"] if ("live_peak_equity" in keys and st["live_peak_equity"]) else live_eq
            peak = max(float(peak), live_eq)
            if "live_peak_equity" in keys and (st["live_peak_equity"] is None or peak > float(st["live_peak_equity"])):
                conn.execute("UPDATE desk_state SET live_peak_equity=? WHERE id=1", (peak,))
            dd = (live_eq - peak) / peak if peak > 0 else 0.0
            if dd <= drawdown_limit:
                db.set_runtime_mode(conn, "PAPER", 0.0, "auto_demote_drawdown")
                msg = "AUTO-DEMOTE to PAPER: LIVE drawdown %.2f%% ($%.2f vs peak $%.2f) <= %.0f%% limit" % (
                    dd * 100.0, live_eq, peak, drawdown_limit * 100.0)
                db.event(conn, "AUTO_DEMOTE", msg)
                db.publish(conn, "MONITOR", "chief.alert", "DESK", {"text": msg})
                return {"action": "AUTO_DEMOTE_DRAWDOWN", "drawdown": dd, "peak": peak, "equity": live_eq}

    return {"action": None}


def live_allowed(conn=None):
    if conn is not None:
        rm = db.get_runtime_mode(conn)
        return rm["mode"] == "LIVE" and rm["live_max_usd"] > 0
    st_mode = (ENV.get("MODE") or "PAPER").strip().upper()
    try:
        mx = float(ENV.get("LIVE_MAX_USD") or 0)
    except Exception:
        mx = 0.0
    return st_mode == "LIVE" and mx > 0


class Agent(threading.Thread):
    interval = 1.0

    def __init__(self):
        super().__init__(name=self.NAME, daemon=True)
        self.conn = None

    def setup(self):
        pass

    def step(self):
        pass

    def run(self):
        self.conn = db.connect()
        try:
            self.setup()
        except Exception as e:
            log("%s setup error: %s" % (self.NAME, type(e).__name__))
        while not STOP.is_set():
            t0 = time.time()
            try:
                self.step()
                db.heartbeat(self.conn, self.NAME, "OK", getattr(self, "detail", None))
            except Exception as e:
                log("%s error: %s\n%s" % (self.NAME, type(e).__name__, traceback.format_exc()))
                try:
                    db.heartbeat(self.conn, self.NAME, "ERROR", type(e).__name__)
                except Exception:
                    pass
            STOP.wait(max(0.05, self.interval - (time.time() - t0)))
        self.conn.close()


# ---------------------------------------------------------------- DESK monitor
class Monitor(threading.Thread):
    """Service-level monitor (not an agent): risk integrity, daily loss, market mode,
    day rollover, paper-night bookkeeping."""

    def __init__(self):
        super().__init__(name="MONITOR", daemon=True)
        self._mm_cache = {"b1": None, "s1": None, "ts": None, "misses": 0}
        self._mm_last_warn = 0.0

    def run(self):
        import killswitch
        conn = db.connect()
        last_market = 0
        last_readiness = 0
        risk_mod = None
        try:
            import risk as risk_mod
        except Exception as e:
            killswitch.trigger(conn, "risk.py failed to import: %s" % type(e).__name__)
        conn.execute("UPDATE desk_state SET started_at=? WHERE id=1", (db.ts(),))
        while not STOP.is_set():
            try:
                if risk_mod is not None:
                    try:
                        risk_mod.verify_risk_integrity()
                    except Exception as e:
                        if not db.state(conn)["kill_switch"]:
                            killswitch.trigger(conn, "risk.py integrity failure: %s" % e)
                killswitch.check_daily_loss(conn)
                check_weekly_and_demotion(conn)
                st = db.state(conn)
                today = db.now_local().strftime("%Y-%m-%d")
                if st["day_key"] != today:
                    conn.execute("UPDATE desk_state SET day_key=?, day_start_equity=equity_usd WHERE id=1", (today,))
                    db.event(conn, "DAY_ROLLOVER", today)
                self.paper_night(conn)
                if time.time() - last_market > 60:
                    last_market = time.time()
                    self.market_mode(conn)
                if time.time() - last_readiness > 20:
                    last_readiness = time.time()
                    self.refresh_live_readiness(conn)
                    try:
                        self.retry_live_cancels(conn)
                    except Exception as ex:
                        log("live cancel retry error: %s" % type(ex).__name__)
            except Exception as e:
                log("monitor error: %s" % type(e).__name__)
                try:
                    if not db.state(conn)["kill_switch"]:
                        killswitch.trigger(conn, "monitor/risk crash: %s" % type(e).__name__)
                except Exception:
                    pass
            STOP.wait(1.0)
        conn.close()

    def retry_live_cancels(self, conn):
        """GB-96: keep cancelling leftover entry orders that Hyperliquid did not cancel in time."""
        pending = db.pending_live_cancels(conn)
        if not pending:
            return
        import live_exec
        for row in pending:
            oid, coin = int(row["oid"]), row["coin"]
            try:
                info = live_exec.perp_order_fill(oid)
                if info["status"] == "open":
                    live_exec.cancel_perp_order(coin, oid, conn=conn)
                    info = live_exec.perp_order_fill(oid)
                if info["status"] == "open":
                    continue
                conn.execute("DELETE FROM live_pending_cancels WHERE oid=?", (oid,))
                db.event(conn, "LIVE_PERP_CANCEL", "%s oid=%s resolved: %s, filled %.8g" % (
                    coin, oid, info["status"], info["filled"]))
                if info["filled"] > 0:
                    acct = live_exec.fetch_live_account()
                    actual = sum(float(x.get("abs_szi") or 0) for x in (acct.get("perp_positions") or [])
                                 if x.get("coin") == coin)
                    recorded = sum(float(r["qty"] or 0) * float(r["remaining_frac"] if r["remaining_frac"] is not None else 1)
                                   for r in conn.execute("SELECT qty, remaining_frac FROM positions WHERE status='OPEN'"
                                                         " AND mode='LIVE' AND sleeve='PERPS' AND symbol=?", (coin,)))
                    if not acct.get("ok") or abs(actual - recorded) > 1e-8:
                        msg = ("[LIVE] Hyperliquid %s order %s filled after a delayed cancellation; "
                               "exchange quantity %.8g, recorded %.8g. Check the position." % (coin, oid, actual, recorded))
                        db.event(conn, "LIVE_PERP_UNCONFIRMED", msg)
                        db.publish(conn, "MONITOR", "chief.alert", "DESK", {"text": msg})
            except Exception as ex:
                log("live cancel retry %s oid=%s: %s" % (coin, oid, type(ex).__name__))

    def reconcile_live_perps(self, conn, acct):
        """GB-98: 1:1 reconciliation between Hyperliquid live perp positions and SQLite OPEN LIVE PERPS."""
        if not isinstance(acct, dict) or not acct.get("ok"):
            return
        import datetime as _dt
        import risk
        import live_exec
        ex_list = acct.get("perp_positions") or []
        ex_by_coin = {str(x.get("coin")): x for x in ex_list if x.get("coin")}
        db_open = conn.execute(
            "SELECT * FROM positions WHERE status='OPEN' AND sleeve='PERPS' AND UPPER(COALESCE(mode,'PAPER'))='LIVE'"
        ).fetchall()
        db_by_coin = {}
        now_ts = time.time()
        mids = {}
        try:
            mids = market.hl_mids() or {}
        except Exception:
            mids = {}
        for pos in db_open:
            coin = str(pos["symbol"])
            db_by_coin[coin] = pos
            xp = ex_by_coin.get(coin)
            if xp is not None:
                # Sync live mark price, actual margin, and any manual partial size change
                ex_qty = float(xp.get("abs_szi") or 0.0)
                ex_val = float(xp.get("position_value") or 0.0)
                lev_obj = xp.get("leverage") or {}
                ex_lev = max(1.0, float(lev_obj.get("value") or 1.0)) if isinstance(lev_obj, dict) else 1.0
                ex_margin = ex_val / ex_lev if ex_lev > 0 else ex_val
                px = float(mids.get(coin) or 0.0)
                if px <= 0 and ex_qty > 0:
                    px = ex_val / ex_qty
                orig_qty = float(pos["qty"] or 0.0)
                cur_frac = float(pos["remaining_frac"]) if pos["remaining_frac"] is not None else 1.0
                cur_qty = orig_qty * cur_frac
                if orig_qty > 0 and ex_qty > 0 and abs(ex_qty - cur_qty) / max(orig_qty, ex_qty) > 0.02:
                    new_frac = max(0.0, min(1.0, ex_qty / orig_qty))
                    conn.execute("UPDATE positions SET remaining_frac=?, margin_usd=?, last_price=?, alarm_seen_at=? WHERE id=?",
                                 (new_frac, round(ex_margin, 6), px or pos["last_price"], now_ts, pos["id"]))
                else:
                    conn.execute("UPDATE positions SET margin_usd=?, last_price=?, alarm_seen_at=? WHERE id=?",
                                 (round(ex_margin, 6), px or pos["last_price"], now_ts, pos["id"]))
            else:
                # Missing on Hyperliquid -> check grace window (15s after open) then close using real userFills
                try:
                    op_dt = _dt.datetime.strptime(str(pos["opened_at"])[:19], "%Y-%m-%d %H:%M:%S")
                    op_dt = op_dt.replace(tzinfo=db.now_local().tzinfo)
                    if (now_ts - op_dt.timestamp()) < 15.0:
                        continue
                except Exception:
                    pass
                fills = []
                try:
                    fills = live_exec.fetch_recent_fills(limit=60)
                except Exception:
                    fills = []
                exit_px = float(mids.get(coin) or pos["last_price"] or pos["entry_price"] or 0.0)
                closed_pnl = None
                fee_sum = 0.0
                qty_sum = 0.0
                notional_sum = 0.0
                for f in fills:
                    if str(f.get("coin") or "") != coin:
                        continue
                    cp = float(f.get("closedPnl") or 0.0)
                    if cp != 0.0 or "Close" in str(f.get("dir") or ""):
                        sz = abs(float(f.get("sz") or 0.0))
                        px = float(f.get("px") or 0.0)
                        qty_sum += sz
                        notional_sum += sz * px
                        closed_pnl = (closed_pnl or 0.0) + cp
                        fee_sum += abs(float(f.get("fee") or 0.0))
                        if qty_sum >= float(pos["qty"] or 0.0) * 0.95:
                            break
                if qty_sum > 0:
                    exit_px = notional_sum / qty_sum
                sgn = 1 if pos["side"] == "LONG" else -1
                frac_rem = float(pos["remaining_frac"]) if pos["remaining_frac"] is not None else 1.0
                part = float(pos["size_usd"] or 0.0) * frac_rem
                if closed_pnl is not None:
                    realized = float(pos["realized_usd"] or 0.0) + closed_pnl - fee_sum
                else:
                    gross = sgn * (exit_px / float(pos["entry_price"]) - 1.0) * part if pos["entry_price"] else 0.0
                    realized = float(pos["realized_usd"] or 0.0) + gross - fee_sum
                reason = "MANUAL_CLOSE (Hyperliquid web UI) -> flat @ %.6g" % exit_px
                conn.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd, mode, note)"
                             " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                             (db.ts(), pos["id"], "PERPS", coin, "SELL" if sgn > 0 else "BUY", "EXIT",
                              exit_px, part, fee_sum, "LIVE", reason))
                conn.execute("UPDATE positions SET status='CLOSED', closed_at=?, pnl_usd=?, realized_usd=?, remaining_frac=0,"
                             " exit_reason=?, last_price=? WHERE id=?",
                             (db.ts(), realized, realized, reason, exit_px, pos["id"]))
                db.event(conn, "LIVE_PERP_SYNC", "Detected manual close #%d %s -> @ %.6g, pnl $%.4f" % (
                    pos["id"], coin, exit_px, realized))
        # Detect manual opens on Hyperliquid web UI not yet in DB
        st = db.state(conn)
        stop_pct = risk.stop_pct_for_mode(st["market_mode"] if st else "CALM")
        for coin, xp in ex_by_coin.items():
            if coin in db_by_coin:
                continue
            qty = float(xp.get("abs_szi") or 0.0)
            entry_px = float(xp.get("entry_px") or 0.0)
            if qty <= 0 or entry_px <= 0:
                continue
            side = str(xp.get("side") or "LONG").upper()
            val = float(xp.get("position_value") or (qty * entry_px))
            lev_obj = xp.get("leverage") or {}
            ex_lev = max(1.0, float(lev_obj.get("value") or 1.0)) if isinstance(lev_obj, dict) else 1.0
            margin = val / ex_lev if ex_lev > 0 else val
            stop_px = entry_px * (1 + stop_pct) if side == "LONG" else entry_px * (1 - stop_pct)
            px = float(mids.get(coin) or entry_px)
            now_s = db.ts()
            cur = conn.execute(
                "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
                " qty, margin_usd, stop_placed_at, filled_at, mode, last_price, remaining_frac, realized_usd, fees_usd)"
                " VALUES (?,?,?,?,?,?,?,'OPEN',?,?,?,?,?,?,1.0,0.0,0.0)",
                (now_s, "PERPS", coin, side, entry_px, stop_px, round(val, 6), qty, round(margin, 6),
                 now_s, now_s, "LIVE", px))
            pid = cur.lastrowid
            conn.execute(
                "INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd, mode, note)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (now_s, pid, "PERPS", coin, side, "MANUAL_SYNC", entry_px, round(val, 6), 0.0, "LIVE",
                 "Imported manual open from Hyperliquid web UI"))
            db.event(conn, "LIVE_PERP_SYNC", "Imported manual open #%d %s %s $%.2f @ %.6g" % (pid, side, coin, val, entry_px))

    def refresh_live_readiness(self, conn):
        """Refresh read-only Hyperliquid live account & readiness snapshot in SQLite
        so dashboard.py and chief.py can display it without ever touching .env."""
        try:
            import live_exec
            snap = live_exec.check_live_readiness(conn)
            db.save_live_readiness(conn, snap)
            try:
                self.reconcile_live_perps(conn, snap.get("account_summary"))
            except Exception as ex:
                log("live perps reconcile error: %s" % type(ex).__name__)
        except Exception as e:
            log("live_readiness refresh error: %s" % type(e).__name__)

    def market_mode(self, conn):
        mids = market.hl_all_mids()
        btc = float(mids["BTC"]) if mids and "BTC" in mids else None
        sol = float(mids["SOL"]) if mids and "SOL" in mids else None
        b1 = market.change_1h_pct("BTC", btc) if btc else None
        s1 = market.change_1h_pct("SOL", sol) if sol else None
        now = time.time()
        mode, eff_b1, eff_s1, used_cache, warn = resolve_market_mode(b1, s1, now, self._mm_cache)
        if warn and (now - self._mm_last_warn) >= 60.0:
            self._mm_last_warn = now
            log("market_mode: " + warn)
        prev = db.state(conn)["market_mode"]
        conn.execute("UPDATE desk_state SET market_mode=?, btc_px=?, sol_px=?, btc_1h_pct=?, sol_1h_pct=?,"
                     " market_updated_at=?, updated_at=? WHERE id=1",
                     (mode, btc, sol, eff_b1, eff_s1, db.ts(), db.ts()))
        db.publish(conn, "MONITOR", "market.mode", "DESK",
                   {"mode": mode, "btc": btc, "sol": sol, "btc_1h_pct": eff_b1, "sol_1h_pct": eff_s1,
                    "cached": used_cache})
        if prev != mode:
            db.event(conn, "MARKET_MODE", "%s -> %s (BTC 1h %s, SOL 1h %s)" % (prev, mode, eff_b1, eff_s1))

    def paper_night(self, conn):
        now = db.now_local()
        # a "night" runs 20:00 -> 08:00 local; label by the evening date
        if now.hour >= 20:
            night = now.strftime("%Y-%m-%d")
            in_night = True
        elif now.hour < 8:
            night = (now - timedelta(days=1)).strftime("%Y-%m-%d")
            in_night = True
        else:
            night, in_night = None, False
        st = db.state(conn)
        if in_night:
            conn.execute("INSERT OR IGNORE INTO paper_nights (night, started_at, start_equity, notes)"
                         " VALUES (?,?,?,?)", (night, db.ts(), st["equity_usd"], "PAPER"))
        # close finished nights
        for r in conn.execute("SELECT * FROM paper_nights WHERE ended_at IS NULL").fetchall():
            if r["night"] != night:
                trades = conn.execute("SELECT COUNT(*) n FROM trades WHERE created_at >= ?", (r["started_at"],)).fetchone()["n"]
                kills = conn.execute("SELECT COUNT(*) n FROM events WHERE kind='KILL' AND created_at >= ?",
                                     (r["started_at"],)).fetchone()["n"]
                crashes = conn.execute("SELECT COUNT(*) n FROM events WHERE kind='RESTART_AFTER_CRASH' AND created_at >= ?",
                                       (r["started_at"],)).fetchone()["n"]
                clean = 1 if (kills == 0 and crashes == 0) else 0
                conn.execute("UPDATE paper_nights SET ended_at=?, end_equity=?, trades=?, crashes=?, kill_events=?,"
                             " clean=? WHERE night=?", (db.ts(), st["equity_usd"], trades, crashes, kills, clean, r["night"]))


# ---------------------------------------------------------------- HOUND
class Hound(Agent):
    NAME = "HOUND"
    interval = 5.0

    def setup(self):
        self.last_perps = 0
        self.last_memes = 0
        self.hawkes_base = {}
        self.flagged_pools = {}

    def step(self):
        if time.time() - self.last_perps >= PERPS_SCAN_SECONDS:
            self.last_perps = time.time()
            self.scan_perps()
        if time.time() - self.last_memes >= MEME_SCAN_SECONDS:
            self.last_memes = time.time()
            self.scan_memes()

    def scan_perps(self):
        market.hl_open_interest()
        flagged = []
        for coin in market.PERP_COINS:
            tr = market.hl_recent_trades(coin)
            if not tr:
                continue
            now_ms = time.time() * 1000
            ev = []
            for t in tr:
                try:
                    ev.append(((now_ms - float(t["time"])) / 1000.0, t.get("side"), float(t["sz"]) * float(t["px"])))
                except Exception:
                    continue
            if len(ev) < 5:
                continue
            inten = sum(math.exp(-HAWKES_BETA * max(0.0, a)) for a, _, _ in ev)
            base = self.hawkes_base.get(coin)
            self.hawkes_base[coin] = inten if base is None else 0.8 * base + 0.2 * inten
            if base is None or base <= 0:
                continue
            ratio = inten / base
            buy = sum(n for a, s, n in ev if s == "B" and a <= 60)
            sell = sum(n for a, s, n in ev if s == "A" and a <= 60)
            direction = "LONG" if buy > sell else "SHORT"
            db.publish(self.conn, "HOUND", "hound.scan", "PERPS",
                       {"symbol": coin, "hawkes_intensity": round(inten, 3), "baseline": round(base, 3),
                        "ratio": round(ratio, 3), "buy_usd_60s": round(buy, 2), "sell_usd_60s": round(sell, 2),
                        "direction": direction})
            if ratio >= HAWKES_SPIKE_RATIO:
                flagged.append(coin)
                db.publish(self.conn, "HOUND", "hound.flag", "PERPS",
                           {"symbol": coin, "ratio": round(ratio, 3), "direction": direction,
                            "buy_usd_60s": round(buy, 2), "sell_usd_60s": round(sell, 2)})
        self.detail = "perps flags: %s" % (",".join(flagged) or "none")

    def scan_memes(self):
        pools = market.gt_new_pools(2)
        if pools is None:
            self.detail = "meme source unavailable"
            return
        n_flag = 0
        for p in pools:
            try:
                a = p["attributes"]
                mint = p["relationships"]["base_token"]["data"]["id"].split("_", 1)[1]
                pool = a["address"]
                v5 = float(a["volume_usd"]["m5"])
                v1 = float(a["volume_usd"]["h1"])
                created = datetime.fromisoformat(a["pool_created_at"].replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            age = time.time() - created
            avg5_of_1h = v1 / 12.0
            sym = (a.get("name") or "?").split(" / ")[0]
            if age < 300:
                continue  # no full 5-min window yet
            if avg5_of_1h > 0 and v5 >= 3.0 * avg5_of_1h and time.time() - self.flagged_pools.get(pool, 0) > 900:
                self.flagged_pools[pool] = time.time()
                n_flag += 1
                db.publish(self.conn, "HOUND", "hound.flag", "MEMES", {
                    "symbol": sym, "mint": mint, "pool": pool, "vol_m5": v5, "vol_h1": v1,
                    "avg5_of_1h": round(avg5_of_1h, 4), "ratio": round(v5 / avg5_of_1h, 3),
                    "pool_age_s": int(age), "reserve_usd": a.get("reserve_in_usd"),
                    "price_usd": a.get("base_token_price_usd"),
                    "chg_m5": (a.get("price_change_percentage") or {}).get("m5"),
                    "tx_m5": (a.get("transactions") or {}).get("m5")})
        self.detail = (getattr(self, "detail", "") or "") + " | meme pools=%d flags=%d" % (len(pools), n_flag)


# ---------------------------------------------------------------- VAULT
class Vault(Agent):
    NAME = "VAULT"
    interval = 2.0

    def step(self):
        for m in db.consume(self.conn, "VAULT", ["hound.flag"]):
            p = m["payload"]
            if m["sleeve"] == "PERPS":
                self.check_perps(p)
            elif m["sleeve"] == "MEMES":
                self.check_memes(p)

    def lessons_block(self, sleeve, symbol, ctx):
        mode = db.get_runtime_mode(self.conn)["mode"]
        for l in self.conn.execute("SELECT * FROM lessons WHERE sleeve=?", (sleeve,)).fetchall():
            if db.lesson_mode(l) != mode:
                continue
            rule = l["check_rule"] or ""
            try:
                kind, _, val = rule.partition(":")
                if sleeve == "PERPS" and kind in ("symbol", "perps_cooldown"):
                    # GB-12: permanent PERPS symbol bans are retired; cooldowns are directional
                    # and time-limited, and are checked by BRAIN once the final side is known.
                    continue
                if kind == "symbol" and val == symbol:
                    return "lesson #%d blocks %s" % (l["id"], symbol)
                if kind == "spread_gt" and ctx.get("spread") is not None and ctx["spread"] > float(val):
                    return "lesson #%d blocks spread %.4f > %s" % (l["id"], ctx["spread"], val)
                if kind == "mint" and val == ctx.get("mint"):
                    return "lesson #%d blocks mint" % l["id"]
            except Exception:
                return "lesson #%d unreadable -> block" % l["id"]
        return None

    def check_perps(self, p):
        import risk
        coin = p["symbol"]
        reasons = []
        book = market.hl_book(coin)
        ctxs = market.hl_meta_ctxs()
        spread = depth = funding = None
        if book is None:
            reasons.append("book unknown")
        else:
            age = time.time() - float(book.get("time", 0)) / 1000.0
            if age > BOOK_STALE_SECONDS:
                reasons.append("stale book %.1fs" % age)
            bids, asks = book["levels"][0], book["levels"][1]
            if not bids or not asks:
                reasons.append("empty book")
            else:
                bb, ba = float(bids[0]["px"]), float(asks[0]["px"])
                mid = (bb + ba) / 2
                spread = (ba - bb) / mid
                if spread > risk.MAX_SLIPPAGE_PCT:
                    reasons.append("spread %.3f%% > 2%%" % (spread * 100))
                bd = sum(float(x["px"]) * float(x["sz"]) for x in bids if float(x["px"]) >= mid * 0.995)
                ad = sum(float(x["px"]) * float(x["sz"]) for x in asks if float(x["px"]) <= mid * 1.005)
                depth = min(bd, ad)
                if depth < MIN_BOOK_DEPTH_USD:
                    reasons.append("thin liquidity $%.0f" % depth)
        if ctxs is None or coin not in ctxs:
            reasons.append("funding unknown")
        else:
            try:
                funding = float(ctxs[coin]["funding"])
                if abs(funding) > MAX_ABS_FUNDING:
                    reasons.append("extreme funding %.5f" % funding)
            except Exception:
                reasons.append("funding unknown")
        # Per-ledger lessons are enforced by BRAIN/FLASH for each ledger independently.
        lb = None
        if lb:
            reasons.append(lb)
        verdict = "REJECTED" if reasons else "PASS"
        db.publish(self.conn, "VAULT", "vault.verdict", "PERPS", {
            "symbol": coin, "verdict": verdict, "direction": p.get("direction"),
            "spread": spread, "depth_usd": depth, "funding": funding,
            "reasons": reasons or ["liquidity, spread, funding, book age OK"]})
        self.detail = "%s %s" % (coin, verdict)

    def check_memes(self, p):
        mint, sym = p["mint"], p["symbol"]
        checks = {}
        rc = market.rugcheck(mint)
        mi = market.sol_mint_info(mint)
        # 1 mint revoked, 2 freeze revoked (Solana RPC, cross-checked with rugcheck when present)
        if mi is None:
            checks["1_mint_revoked"] = "unknown"
            checks["2_freeze_revoked"] = "unknown"
        else:
            checks["1_mint_revoked"] = mi["mintAuthority"] in (None, "")
            checks["2_freeze_revoked"] = mi["freezeAuthority"] in (None, "")
        # 3 LP locked 30+ days
        lp = "unknown"
        if rc:
            lockers = rc.get("lockers") or {}
            if lockers:
                unlocks = []
                for lk in lockers.values():
                    u = lk.get("unlockDate") if isinstance(lk, dict) else None
                    if u:
                        try:
                            unlocks.append(datetime.fromisoformat(str(u).replace("Z", "+00:00")).timestamp())
                        except Exception:
                            pass
                if unlocks:
                    lp = min(unlocks) >= time.time() + 30 * 86400
            elif rc.get("lockerScanStatus") == "none":
                lp = False  # scanned: no locker found
        checks["3_lp_locked_30d"] = lp
        # 4 test sell works + 5 sell tax < 5% (Jupiter sell quote, no transaction sent)
        sell_ok, tax = "unknown", "unknown"
        if mi and mi.get("decimals") is not None:
            amt = 10 ** int(mi["decimals"]) * 1000
            q = market.jup_quote(mint, market.WSOL, amt)
            if q is not None:
                if q.get("error"):
                    sell_ok = False
                elif q.get("outAmount"):
                    sell_ok = True
                    try:
                        imp = abs(float(q.get("priceImpactPct") or 0)) * 100
                        tf = None
                        if rc and isinstance(rc.get("transferFee"), dict) and rc["transferFee"].get("pct") is not None:
                            tf = float(rc["transferFee"]["pct"])
                        tax = (tf + imp) if tf is not None else "unknown"
                    except Exception:
                        tax = "unknown"
        checks["4_test_sell_works"] = sell_ok
        checks["5_sell_tax_lt_5"] = (tax < 5.0) if isinstance(tax, float) else "unknown"
        # 6 top10 < 25%, 7 dev < 5%, 8 no bundled buys
        top10 = dev = bundled = "unknown"
        if rc:
            try:
                known = rc.get("knownAccounts") or {}
                holders = rc.get("topHolders") or []
                if holders:
                    non_pool = [h for h in holders
                                if (known.get(h.get("owner")) or known.get(h.get("address")) or {}).get("type")
                                not in ("AMM", "LOCKER")]
                    top10 = sum(float(h["pct"]) for h in non_pool[:10])
                creator = rc.get("creator")
                if creator and holders:
                    dev = sum(float(h["pct"]) for h in holders if h.get("owner") == creator)
                elif rc.get("creatorBalance") is not None and rc.get("token", {}).get("supply"):
                    dev = 100.0 * float(rc["creatorBalance"]) / float(rc["token"]["supply"])
                g = rc.get("graphInsidersDetected")
                if g is not None:
                    bundled = int(g) > 0
            except Exception:
                pass
        checks["6_top10_lt_25"] = (top10 < 25.0) if isinstance(top10, float) else "unknown"
        checks["7_dev_lt_5"] = (dev < 5.0) if isinstance(dev, float) else "unknown"
        checks["8_no_bundled_buys"] = (not bundled) if isinstance(bundled, bool) else "unknown"
        # 9 no copycat ticker: same symbol on another Solana token in DexScreener search
        copy = "unknown"
        try:
            import requests
            r = requests.get(market.DEX + "/latest/dex/search", params={"q": sym}, timeout=10)
            if r.status_code == 200:
                pairs = r.json().get("pairs") or []
                others = {pp["baseToken"]["address"] for pp in pairs if pp.get("chainId") == "solana"
                          and (pp.get("baseToken", {}).get("symbol") or "").lower() == sym.lower()}
                others.discard(mint)
                copy = len(others) > 0
        except Exception:
            pass
        checks["9_no_copycat_ticker"] = (not copy) if isinstance(copy, bool) else "unknown"
        # 10 not flagged rugged / liquidity known
        rug = "unknown"
        if rc and rc.get("rugged") is not None:
            rug = not bool(rc.get("rugged"))
        checks["10_not_rugged"] = rug
        failed = [k for k, v in checks.items() if v is not True]
        lb = self.lessons_block("MEMES", sym, {"mint": mint})
        if lb:
            failed.append(lb)
        verdict = "REJECTED" if failed else "PASS"
        db.publish(self.conn, "VAULT", "vault.verdict", "MEMES", {
            "symbol": sym, "mint": mint, "pool": p.get("pool"), "verdict": verdict, "checks": checks,
            "failed": failed, "flag": p,
            "mint_sig": None if mi is None else "%s|%s|%s" % (mi["mintAuthority"], mi["freezeAuthority"], mi["supply"])})
        self.detail = "%s %s" % (sym, verdict)


# ---------------------------------------------------------------- SHADOW
class Shadow(Agent):
    NAME = "SHADOW"
    interval = 5.0

    def setup(self):
        self.top = None
        self.bias = {}
        self.last_refresh = 0
        self.meme_seen = {}

    def refresh_perps(self):
        top = market.hl_top_wallets(50)
        if not top:
            return
        self.top = [a for a, _ in top]
        counts = {c: {"LONG": 0, "SHORT": 0} for c in market.PERP_COINS}
        ok = 0
        for w in self.top:
            pos = market.hl_positions(w)
            if pos is None:
                continue
            ok += 1
            for ap in pos:
                try:
                    c = ap["position"]["coin"]
                    szi = float(ap["position"]["szi"])
                    if c in counts and szi != 0:
                        counts[c]["LONG" if szi > 0 else "SHORT"] += 1
                except Exception:
                    continue
            time.sleep(0.05)
        if ok:
            self.bias = counts
            self.wallets_read = ok

    def step(self):
        if time.time() - self.last_refresh > SHADOW_REFRESH_SECONDS:
            self.last_refresh = time.time()
            self.refresh_perps()
            self.detail = "top wallets=%s read=%s" % (len(self.top) if self.top else "unknown",
                                                     getattr(self, "wallets_read", "unknown"))
        for m in db.consume(self.conn, "SHADOW", ["hound.flag"]):
            p = m["payload"]
            if m["sleeve"] == "PERPS":
                c = self.bias.get(p["symbol"])
                if not c:
                    db.publish(self.conn, "SHADOW", "shadow.view", "PERPS",
                               {"symbol": p["symbol"], "vote": "ABSTAIN", "why": "whale positions unknown"})
                else:
                    v = "LONG" if c["LONG"] > c["SHORT"] else "SHORT" if c["SHORT"] > c["LONG"] else "ABSTAIN"
                    db.publish(self.conn, "SHADOW", "shadow.view", "PERPS",
                               {"symbol": p["symbol"], "vote": v, "long_whales": c["LONG"], "short_whales": c["SHORT"],
                                "why": "top-50 30d-PnL wallets: %d long / %d short" % (c["LONG"], c["SHORT"])})
            else:
                self.meme(p)

    def meme(self, p):
        out = {"symbol": p["symbol"], "mint": p["mint"], "whales_score": "unknown", "bonus": 0.0}
        if self.top is None:
            self.top = None
        trades = market.gt_pool_trades(p["pool"])
        if trades is None:
            out["why"] = "pool trades unknown"
        else:
            buyers = set()
            cutoff = time.time() - 600
            for t in trades:
                a = t.get("attributes") or {}
                try:
                    ts_ = datetime.fromisoformat(a["block_timestamp"].replace("Z", "+00:00")).timestamp()
                except Exception:
                    continue
                if a.get("kind") == "buy" and ts_ >= cutoff:
                    buyers.add(a.get("tx_from_address"))
            out["distinct_buyers_10m"] = len(buyers)
            # Top-50 Solana meme wallets by 30d PnL: no public source wired -> unknown.
            out["why"] = "top meme wallets by 30d PnL unknown; %d distinct buyers in 10m" % len(buyers)
        db.publish(self.conn, "SHADOW", "shadow.view", "MEMES", out)


# ---------------------------------------------------------------- ECHO
class Echo(Agent):
    NAME = "ECHO"
    interval = 3.0

    def step(self):
        for m in db.consume(self.conn, "ECHO", ["hound.flag", "hound.scan"]):
            p = m["payload"]
            if m["sleeve"] == "PERPS":
                r = p.get("ratio")
                score = "unknown" if r is None else max(0.0, min(1.0, (float(r) - 1.0) / 3.0))
                db.publish(self.conn, "ECHO", "echo.score", "PERPS",
                           {"symbol": p["symbol"], "echo": score, "direction": p.get("direction")})
            elif m["topic"] == "hound.flag":
                tx = p.get("tx_m5") or {}
                try:
                    b, s = float(tx.get("buys", 0)), float(tx.get("sells", 0))
                    score = b / (b + s) if (b + s) > 0 else "unknown"
                except Exception:
                    score = "unknown"
                db.publish(self.conn, "ECHO", "echo.score", "MEMES",
                           {"symbol": p["symbol"], "mint": p["mint"], "echo": score})


# ---------------------------------------------------------------- GB-64: Polymarket 1H odds vs Perps
# Perps-only cross-sleeve check. Polymarket 1H odds inform Perps entries; Polymarket trading is never
# touched by this. Reads the PREDICT agent's snapshot table `prediction_markets` (market_id '<COIN>-1h',
# yes_price = Up mid, no_price = 1 - Up mid). Fails OPEN (never vetoes) when data is missing/stale.
POLY_1H_DIRECT_COINS = ("BTC", "ETH", "SOL", "XRP")
POLY_1H_MAX_AGE_SECONDS = 180.0
try:
    PERPS_POLY_1H_VETO_PROB = float(ENV.get("PERPS_POLY_1H_VETO_PROB") or os.environ.get("PERPS_POLY_1H_VETO_PROB") or 0.70)
except Exception:
    PERPS_POLY_1H_VETO_PROB = 0.70


def _gb64_end_ts(end_date, slug):
    """Epoch seconds of a Polymarket window end. prediction_markets.end_date is 'YYYY-MM-DD HH:MM UTC'."""
    from datetime import timezone as _tz
    if end_date:
        s = str(end_date).strip().replace(" UTC", "").replace("Z", "")
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=_tz.utc).timestamp()
            except Exception:
                pass
    try:  # slug '<coin>-updown-1h-<start_ts>'
        parts = str(slug or "").split("-")
        if len(parts) >= 4 and parts[-2] == "1h":
            return float(parts[-1]) + 3600.0
    except Exception:
        pass
    return None


def poly_1h_odds(conn, sym, now=None):
    """GB-64: live Polymarket 1H Up/Down odds for a Perps symbol.
    BTC/ETH/SOL/XRP use their own 1H market; any other Perps coin uses BTC 1H as the market leader
    (is_proxy=True). Returns a dict; available=False (with a reason) when missing, stale (>180s) or expired."""
    now = time.time() if now is None else float(now)
    coin = str(sym or "").upper().strip()
    direct = coin in POLY_1H_DIRECT_COINS
    ref = coin if direct else "BTC"
    out = {"available": False, "reason": None, "symbol": coin, "ref_coin": ref, "is_proxy": not direct,
           "up_prob": None, "down_prob": None, "age_s": None, "end_ts": None, "slug": None}
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prediction_markets'").fetchone() is None:
            out["reason"] = "missing"
            return out
        cur = conn.execute("SELECT * FROM prediction_markets WHERE UPPER(market_id)=? ORDER BY scanned_epoch DESC LIMIT 1",
                           (ref + "-1H",))
        row = cur.fetchone()
        if row is None:
            out["reason"] = "missing"
            return out
        cols = [d[0] for d in cur.description]
        r = dict(zip(cols, tuple(row)))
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
        if age > POLY_1H_MAX_AGE_SECONDS or age < -60:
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


def poly_1h_side_probs(odds, side):
    """(opposing_prob, aligned_prob) for a Perps side. LONG is opposed by DOWN; SHORT by UP."""
    if not odds or odds.get("up_prob") is None:
        return None, None
    if str(side or "").upper() == "SHORT":
        return odds["up_prob"], odds["down_prob"]
    return odds["down_prob"], odds["up_prob"]


def perps_poly_1h_veto(conn, coin, side, now=None, threshold=None):
    """GB-64: (veto, reason, odds). Veto only when fresh 1H odds oppose the Perps side by MORE than
    the threshold (default 0.70). Any error -> no veto (fail-open)."""
    thr = PERPS_POLY_1H_VETO_PROB if threshold is None else float(threshold)
    try:
        odds = poly_1h_odds(conn, coin, now)
        if not odds.get("available"):
            return False, None, odds
        opp, _ali = poly_1h_side_probs(odds, side)
        if opp is None or not (opp > thr + 1e-9):
            return False, None, odds
        side_u = str(side or "").upper()
        opp_dir = "UP" if side_u == "SHORT" else "DOWN"
        reason = "Poly 1H veto: %s 1H %s %.0f%% (>%.0f%%%s) opposes %s %s" % (
            odds["ref_coin"], opp_dir, opp * 100.0, thr * 100.0, ", proxy" if odds["is_proxy"] else "",
            str(coin).upper(), side_u)
        return True, reason, odds
    except Exception as e:
        return False, None, {"available": False, "reason": "error: %s" % type(e).__name__}


# ---------------------------------------------------------------- BRAIN (vote/gate + decisions)
class Brain(Agent):
    """Decision engine of the service: gathers the agents' queue messages, applies the
    8-agent vote / meme gate, logs one decision line per trade or skip, and asks FLASH
    (via the queue) to execute."""
    NAME = "BRAIN"
    interval = 2.0

    def setup(self):
        self.pending = {}

    def step(self):
        for m in db.consume(self.conn, "BRAIN", ["hound.flag", "vault.verdict"]):
            p = m["payload"]
            if m["topic"] == "hound.flag" and m["sleeve"] == "PERPS":
                self.pending[("PERPS", p["symbol"])] = {"t": time.time(), "flag": p}
            if m["topic"] == "vault.verdict":
                key = (m["sleeve"], p.get("mint") if m["sleeve"] == "MEMES" else p["symbol"])
                d = self.pending.setdefault(key, {"t": time.time(), "flag": p.get("flag")})
                d["vault"] = p
        for key, d in list(self.pending.items()):
            sleeve = key[0]
            if "vault" not in d:
                if time.time() - d["t"] > 90:
                    db.decide(self.conn, sleeve, str(key[1]), "SKIP", "VAULT verdict missing within 90s -> skip")
                    del self.pending[key]
                continue
            if time.time() - d["t"] < 8:
                continue  # let SHADOW/ECHO publish
            if sleeve == "PERPS":
                self.perps(key[1], d)
            else:
                self.memes(d)
            del self.pending[key]

    def guards(self, sleeve, symbol, mode_override=None):
        import risk
        st = db.state(self.conn)
        if st["kill_switch"]:
            return "kill switch ON (%s)" % (st["kill_reason"] or "")
        entry_mode = mode_override or db.get_runtime_mode(self.conn)["mode"]
        if db.is_entries_paused(self.conn, entry_mode):
            return "%s entries paused (/stop)" % entry_mode
        m_blk, m_ev = macro_calendar.in_macro_blackout()
        if m_blk:
            return "macro blackout (+/-15m): %s" % (m_ev or "macro event")
        if st["market_mode"] == "NO_BUYS" and sleeve == "MEMES":
            return "market mode NO_BUYS: nothing opens"
        pause_until = db.live_loss_state(self.conn)["pause_until"] if entry_mode == "LIVE" else st["pause_until"]
        if pause_until:
            try:
                pu = datetime.strptime(pause_until[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
                if db.now_local() < pu:
                    return "paused after %d losses in a row until %s" % (risk.CONSECUTIVE_LOSSES_PAUSE, pause_until)
            except Exception:
                pass
        n = self.conn.execute("SELECT COUNT(*) n FROM positions WHERE status='OPEN' AND sleeve!='PREDICTION'"
                              " AND UPPER(COALESCE(mode,'PAPER'))=?", (entry_mode,)).fetchone()["n"]
        # GB-47: count entries already in flight (queued flash.request not yet handled by FLASH,
        # resting limit orders, approved L1 entries) so a burst can never reserve more than the cap.
        flight = self.inflight_entries()
        if n >= risk.MAX_OPEN_POSITIONS:
            return "max open positions (%d) reached" % risk.MAX_OPEN_POSITIONS
        if n + len(flight) >= risk.MAX_OPEN_POSITIONS:
            return "max open positions (%d) reached (%d open + %d queued/in-flight)" % (
                risk.MAX_OPEN_POSITIONS, n, len(flight))
        if self.conn.execute("SELECT 1 FROM positions WHERE status='OPEN' AND symbol=? AND sleeve!='PREDICTION'"
                             " AND UPPER(COALESCE(mode,'PAPER'))=?", (symbol, entry_mode)).fetchone():
            return "already in position"
        if symbol in flight:
            return "already in position (%s entry already queued/in-flight)" % symbol
        return None

    def inflight_entries(self):
        """GB-47: symbols of non-PREDICTION entries that are committed but not yet an OPEN position.
        Returns a list (one entry per slot reserved): unconsumed BRAIN flash.request messages,
        FLASH limit orders still resting (status OPEN), and APPROVED L1 entries awaiting execution."""
        import json
        out = []
        row = self.conn.execute("SELECT last_id FROM queue_cursors WHERE consumer='FLASH'").fetchone()
        if row is None:
            # FLASH has no cursor yet: it will start from messages of the last 5 minutes (db.consume)
            last = self.conn.execute("SELECT COALESCE(MAX(id),0) AS m FROM queue_messages WHERE created_epoch < ?",
                                     (time.time() - 300,)).fetchone()["m"]
        else:
            last = row["last_id"]
        for r in self.conn.execute("SELECT payload_json FROM queue_messages WHERE id > ? AND topic='flash.request'"
                                   " AND sender='BRAIN' AND sleeve!='PREDICTION'", (last,)).fetchall():
            try:
                out.append(json.loads(r["payload_json"]).get("symbol"))
            except Exception:
                out.append(None)
        for r in self.conn.execute("SELECT symbol FROM orders WHERE status='OPEN' AND sleeve!='PREDICTION'").fetchall():
            out.append(r["symbol"])
        try:
            for r in self.conn.execute("SELECT symbol FROM pending_approvals WHERE status='APPROVED' AND sleeve!='PREDICTION'").fetchall():
                out.append(r["symbol"])
        except Exception:
            pass
        return out

    def perps(self, coin, d):
        import risk
        v = d["vault"]
        flag = d["flag"] or {}
        if v["verdict"] != "PASS":
            db.decide(self.conn, "PERPS", coin, "SKIP", "VAULT REJECTED: " + "; ".join(v["reasons"]))
            return
        sh = db.latest(self.conn, "shadow.view", "PERPS", coin, max_age=SHADOW_REFRESH_SECONDS + 60) or {}
        ec = db.latest(self.conn, "echo.score", "PERPS", coin, max_age=FLAG_TTL) or {}
        direction = flag.get("direction")
        votes = {}
        votes["HOUND"] = direction or "ABSTAIN"
        votes["VAULT"] = direction or "ABSTAIN"
        b, s = flag.get("buy_usd_60s"), flag.get("sell_usd_60s")
        votes["FLASH"] = ("LONG" if b > s else "SHORT") if b is not None and s is not None and b != s else "ABSTAIN"
        votes["SHADOW"] = sh.get("vote", "ABSTAIN")
        mm = db.state(self.conn)["market_mode"]
        votes["ALARM"] = "ABSTAIN" if mm == "CALM" else "SHORT"
        votes["CASHOUT"] = "ABSTAIN"
        echo = ec.get("echo")
        votes["ECHO"] = ec.get("direction") if isinstance(echo, (int, float)) and echo >= 0.5 else "ABSTAIN"
        votes["CHIEF"] = "ABSTAIN"
        # GB-27: INTEL is an active voter only when fresh (<=120s) and directional;
        # otherwise it ABSTAINs and does not dilute the active-voter majority.
        ci = None
        if intel is not None:
            try:
                ci = intel.get_coin_intel(coin)
            except Exception:
                ci = None
        votes["INTEL"] = intel.intel_vote(ci) if intel is not None else "ABSTAIN"
        intel_txt = intel_summary(ci, votes["INTEL"])
        tally = perps_vote_tally(votes)
        L, S = tally["long"], tally["short"]
        vt = " ".join("%s=%s" % kv for kv in votes.items()) + " | " + intel_txt
        if tally["side"] is None:
            db.decide(self.conn, "PERPS", coin, "SKIP", "%s [%s]" % (tally["reason"], vt))
            return
        side, p = tally["side"], tally["p"]
        # ECHO can add at most 15% of the score, never trigger alone
        if isinstance(echo, (int, float)) and ec.get("direction") == side:
            p = min(1.0, p + risk.ECHO_MAX_WEIGHT * float(echo) * (1 - p))
        st = db.state(self.conn)
        if st["market_mode"] == "NO_BUYS" and side == "LONG":
            db.decide(self.conn, "PERPS", coin, "SKIP", "market mode NO_BUYS: no new longs")
            return
        cd = db.perps_cooldown_block(self.conn, coin, side)
        parallel = db.get_runtime_mode(self.conn)["mode"] == "LIVE"
        paper_block = None
        if parallel:
            # GB-98c: the same signal is offered to PAPER with its own ledger limits.
            paper_block = (db.perps_cooldown_block(self.conn, coin, side, mode="PAPER")
                           or _perp_lesson_block(self.conn, coin, v, "PAPER")
                           or self.guards("PERPS", coin, mode_override="PAPER"))
        live_lesson = _perp_lesson_block(self.conn, coin, v, db.get_runtime_mode(self.conn)["mode"])
        cd = cd or live_lesson
        if cd:
            db.decide(self.conn, "PERPS", coin, "SKIP", "%sSKIP: %s [%s]" % ("[LIVE] " if parallel else "", cd, vt))
            if not parallel or paper_block:
                return
        else:
            g = self.guards("PERPS", coin)
            if g:
                db.decide(self.conn, "PERPS", coin, "SKIP", ("[LIVE] " if parallel else "") + g + " [%s]" % vt)
                if not parallel or paper_block:
                    return
        funding = v.get("funding")
        if funding is None:
            funding = market.hl_funding(coin)
        try:
            funding = None if funding is None else float(funding)
        except Exception:
            funding = None
        if funding_against(side, funding):
            db.decide(self.conn, "PERPS", coin, "SKIP", "SKIP: funding against %s (%s, limit %.4f%%/hr) [%s]"
                      % (side, funding_txt(funding), FUNDING_AGAINST_MAX * 100.0, vt))
            return
        btc_tr = market.btc_trend_pct()
        blocked, block_why = btc_regime_blocks_entry(coin, side, st["btc_1h_pct"], btc_tr.get("r4_pct"))
        if blocked:
            db.decide(self.conn, "PERPS", coin, "SKIP", "SKIP: %s [%s]" % (block_why, vt))
            return
        donch = market.donchian_signal_1h(coin)
        if donch in ("LONG", "SHORT") and donch != side:
            db.decide(self.conn, "PERPS", coin, "SKIP",
                      "SKIP: 24h Donchian breakout is %s (blocking counter-trend %s) [%s]" % (donch, side, vt))
            return
        r7 = market.range_7d_pct(coin)
        if r7 is not None and r7 < CHOP_7D_MIN_PCT:
            db.decide(self.conn, "PERPS", coin, "SKIP",
                      "SKIP: 7d chop range %.2f%% < %.1f%% [%s]" % (r7, CHOP_7D_MIN_PCT, vt))
            return
        if side == "LONG":
            oi_st = market.oi_flow_state(coin)
            if oi_st.get("block_long"):
                db.decide(self.conn, "PERPS", coin, "SKIP",
                          "SKIP: OI rising %+.2f%% while price falling %+.2f%% (blocking LONG) [%s]"
                          % (oi_st["oi_chg_pct"], oi_st["px_chg_pct"], vt))
                return
        eq = st["equity_usd"]
        max_margin = eq * risk.max_fraction_for_mode(st["market_mode"])
        atr_pct = market.atr_pct_1h(coin)
        vscale = vol_scale_factor(atr_pct)
        margin = min(max_margin, max_margin * vscale)
        tp = margin * risk.TAKE_PROFIT_TIERS[0]
        sl = margin * abs(risk.stop_pct_for_mode(st["market_mode"]))
        fee = margin * (PERP_MAKER_FEE + 0.00045)  # maker entry + taker exit
        edge = (p * tp - (1 - p) * sl - fee) / (margin * HOLD_HOURS)
        if edge < 0:
            db.decide(self.conn, "PERPS", coin, "SKIP", "%s majority p=%.3f but edge %.4f < 0 [%s]" % (side, p, edge, vt))
            return
        # GB-64: Polymarket 1H cross-sleeve veto (Perps-only). Skip a new Perps entry when the fresh
        # Polymarket 1H odds (own coin, or BTC 1H as proxy for alts) oppose it by more than 70%.
        # Missing / stale / expired odds or any error -> fail open (entry proceeds).
        try:
            _pv, _pwhy, _podds = perps_poly_1h_veto(self.conn, coin, side)
        except Exception:
            _pv, _pwhy = False, None
        if _pv:
            db.decide(self.conn, "PERPS", coin, "SKIP", "%s [%s]" % (_pwhy, vt))
            return
        # GB-65: Fundamentals entry guard (Macro blackout + live News shock).
        # Pauses NEW Perps entries only; existing positions/stops untouched. Fails open on error.
        if fundamentals is not None:
            try:
                _fg = fundamentals.check_entry_guard(coin)
            except Exception:
                _fg = {"blocked": False}
            if _fg and _fg.get("blocked"):
                db.decide(self.conn, "PERPS", coin, "SKIP", "Fundamentals %s guard: %s [%s]" % (
                    _fg.get("kind") or "EVENT", _fg.get("reason") or "active", vt))
                return
        atr_txt = "n/a" if atr_pct is None else "%.2f%%" % (atr_pct * 100.0)
        reason = "%s majority %d/%d active (%d abstain) p=%.3f, edge %.4f/h > 0, VAULT PASS, mode %s, vol_scale %.2fx (ATR %s), donch %s, funding %s [%s]" % (
            side, max(L, S), tally["active"], tally["abstain"], p, edge, st["market_mode"], vscale, atr_txt, donch, funding_txt(funding), vt)
        db.publish(self.conn, "BRAIN", "flash.request", "PERPS",
                   {"symbol": coin, "side": side, "margin_usd": margin, "reason": reason, "funding": funding})

    def memes(self, d):
        import risk
        v = d["vault"]
        f = v.get("flag") or d.get("flag") or {}
        sym, mint = v["symbol"], v["mint"]
        if v["verdict"] != "PASS":
            db.decide(self.conn, "MEMES", sym, "SKIP",
                      "VAULT REJECTED %s: failed/unknown %s" % (mint, ", ".join(v["failed"])))
            return
        sh = db.latest(self.conn, "shadow.view", "MEMES", sym, max_age=FLAG_TTL) or {}
        ec = db.latest(self.conn, "echo.score", "MEMES", sym, max_age=FLAG_TTL) or {}
        try:
            gap = min(1.0, float(f.get("ratio", 0)) / 6.0)
        except Exception:
            gap = 0.0
        try:
            liq = min(1.0, float(f.get("reserve_usd")) / 50000.0)
        except Exception:
            liq = 0.0
        age = f.get("pool_age_s")
        speed = 0.0 if not age else max(0.0, min(1.0, 1.0 - (age - 300) / 3600.0))
        whales = sh.get("whales_score")
        whales = float(whales) if isinstance(whales, (int, float)) else 0.0
        if sh.get("bonus"):
            whales = min(1.0, whales + float(sh["bonus"]))
        echo = ec.get("echo")
        echo = float(echo) if isinstance(echo, (int, float)) else 0.0
        gate = 0.30 * gap + 0.20 * liq + 0.20 * speed + 0.15 * whales + 0.15 * echo
        if gate < risk.MEME_GATE_THRESHOLD:
            db.decide(self.conn, "MEMES", sym, "SKIP", "VAULT PASS but gate %.3f < %.2f (gap %.2f liq %.2f speed %.2f whales %.2f echo %.2f)"
                      % (gate, risk.MEME_GATE_THRESHOLD, gap, liq, speed, whales, echo))
            return
        g = self.guards("MEMES", sym)
        if g:
            db.decide(self.conn, "MEMES", sym, "SKIP", g)
            return
        st = db.state(self.conn)
        size = st["equity_usd"] * risk.max_fraction_for_mode(st["market_mode"])
        db.publish(self.conn, "BRAIN", "flash.request", "MEMES",
                   {"symbol": sym, "mint": mint, "side": "LONG", "margin_usd": size,
                    "mint_sig": v.get("mint_sig"), "reserve_usd": f.get("reserve_usd"),
                    "reason": "VAULT PASS and gate %.3f >= %.2f" % (gate, risk.MEME_GATE_THRESHOLD)})


def _perp_lesson_block(conn, coin, v, mode):
    """Same lesson rules for both ledgers; each ledger uses only its own lessons."""
    spread = (v or {}).get("spread")
    for l in conn.execute("SELECT * FROM lessons WHERE sleeve='PERPS'").fetchall():
        if db.lesson_mode(l) != mode:
            continue
        kind, _, val = (l["check_rule"] or "").partition(":")
        try:
            if kind == "spread_gt":
                if spread is None:
                    b = market.hl_book(coin)
                    if b and b["levels"][0] and b["levels"][1]:
                        bb = float(b["levels"][0][0]["px"])
                        ba = float(b["levels"][1][0]["px"])
                        spread = (ba - bb) / ((ba + bb) / 2.0)
                if spread is not None and spread > float(val):
                    return "lesson #%d spread %.4f > %s" % (l["id"], spread, val)
            elif kind == "mint":
                continue
        except Exception:
            return "lesson #%d unreadable -> block" % l["id"]
    return None


# ---------------------------------------------------------------- FLASH
class Flash(Agent):
    NAME = "FLASH"
    interval = 0.5

    def setup(self):
        self.fees = market.hl_fee_schedule()

    def step(self):
        st = db.state(self.conn)
        reqs = db.consume(self.conn, "FLASH", ["flash.request", "flash.exit"])
        if st["kill_switch"]:
            for m in reqs:
                if m["topic"] == "flash.request":
                    p = m["payload"]
                    db.decide(self.conn, m["sleeve"], p["symbol"], "SKIP", "kill switch ON: FLASH stopped")
            return
        db.expire_pending_approvals(self.conn)
        for ap in db.consume_approved_entries(self.conn, sleeve="PERPS"):
            pay = dict(ap.get("payload") or {})
            pay["_approved_id"] = ap["id"]
            self.open("PERPS", pay)
        for m in reqs:
            if m["topic"] == "flash.request":
                self.open(m["sleeve"], m["payload"])
            else:
                self.close(m["payload"])

    def taker(self):
        return self.fees["taker"] if self.fees else 0.00045

    def _alo_log(self, sleeve, order_id, sym, side, mode, limit, mid, outcome, quote_epoch,
                 size=None, position_id=None, drift_mult=None, note=None):
        """GB-84: measurement-only log of a Perps passive (Alo) entry attempt outcome."""
        if sleeve != "PERPS":
            return
        try:
            import quant_telemetry
            quant_telemetry.record_alo_attempt(
                self.conn, order_id, sym, side, mode, limit, mid, outcome, quote_epoch=quote_epoch,
                size_usd=size, position_id=position_id, drift_mult=drift_mult, note=note)
        except Exception:
            pass

    def _drift_sync(self, pos):
        """GB-84: update the persisted drift guard after a clean closed PERPS trade."""
        try:
            if pos is not None and pos["sleeve"] == "PERPS":
                import drift_guard
                _dm = "LIVE" if str((pos["mode"] if "mode" in pos.keys() else "PAPER") or "PAPER").strip().upper() == "LIVE" else "PAPER"
                drift_guard.sync(self.conn, mode=_dm)
        except Exception:
            pass

    def _cap_blocked(self, sleeve, sym, log_skip=True):
        """GB-47: True (and logs a SKIP) if opening a non-PREDICTION position would break
        risk.MAX_OPEN_POSITIONS or duplicate an already-open symbol."""
        import risk
        if sleeve == "PREDICTION":
            return False
        entry_mode = "PAPER" if getattr(self, "_paper_mirror", False) else db.get_runtime_mode(self.conn)["mode"]
        n = self.conn.execute("SELECT COUNT(*) n FROM positions WHERE status='OPEN' AND sleeve!='PREDICTION'"
                              " AND UPPER(COALESCE(mode,'PAPER'))=?", (entry_mode,)).fetchone()["n"]
        why = None
        if n >= risk.MAX_OPEN_POSITIONS:
            why = "FLASH: max open positions (%d) reached" % risk.MAX_OPEN_POSITIONS
        elif self.conn.execute("SELECT 1 FROM positions WHERE status='OPEN' AND symbol=? AND sleeve!='PREDICTION'"
                               " AND UPPER(COALESCE(mode,'PAPER'))=?", (sym, entry_mode)).fetchone():
            why = "FLASH: already in position (%s)" % sym
        if why and log_skip:
            db.decide(self.conn, sleeve, sym, "SKIP", why)
        return why if not log_skip else bool(why)

    def open(self, sleeve, p):
        if sleeve != "PERPS":
            return self._open_single(sleeve, p)
        runtime = db.get_runtime_mode(self.conn)["mode"]
        previous = getattr(db.decision_context, "mode", None)

        def run(ledger):
            db.decision_context.mode = ledger
            try:
                why = db.perps_cooldown_block(self.conn, p["symbol"], p["side"], mode=ledger)
                why = why or _perp_lesson_block(self.conn, p["symbol"], {}, ledger)
                if not why:
                    pause_until = (db.live_loss_state(self.conn)["pause_until"] if ledger == "LIVE"
                                   else db.state(self.conn)["pause_until"])
                    if pause_until:
                        try:
                            pu = datetime.strptime(pause_until[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
                            if db.now_local() < pu:
                                why = "paused after losses until %s" % pause_until
                        except (TypeError, ValueError):
                            pass
                if not why and ledger == "LIVE" and db.get_runtime_mode(self.conn)["mode"] != "LIVE":
                    why = "LIVE mode changed before entry"
                if not why and ledger == "PAPER" and not getattr(self, "_paper_mirror", False)                         and db.get_runtime_mode(self.conn)["mode"] == "LIVE":
                    why = "mode changed before entry"
                if why:
                    db.decide(self.conn, sleeve, p["symbol"], "SKIP", why)
                    return
                return self._open_single(sleeve, p)
            finally:
                db.decision_context.mode = previous

        if runtime != "LIVE":
            return run("PAPER")
        if p.get("_approved_id"):
            return run("LIVE")  # PAPER copy was evaluated when BRAIN first published the signal
        try:
            return run("LIVE")
        finally:
            self._paper_mirror = True
            try:
                run("PAPER")
            except Exception as e:
                db.event(self.conn, "PAPER_PERP_ERROR", "%s: %s" % (p.get("symbol"), type(e).__name__))
            finally:
                self._paper_mirror = False

    def _open_single(self, sleeve, p):
        import risk
        sym, side = p["symbol"], p["side"]
        st = db.state(self.conn)
        rm = db.get_runtime_mode(self.conn)
        mode = "PAPER" if getattr(self, "_paper_mirror", False) else rm["mode"]
        live_max_usd = rm["live_max_usd"]
        real_equity = None
        if st["kill_switch"]:
            db.decide(self.conn, sleeve, sym, "SKIP", "kill switch ON: FLASH stopped")
            return
        if db.is_entries_paused(self.conn, mode):
            db.decide(self.conn, sleeve, sym, "SKIP", "%s entries paused (/stop): FLASH skipped new entry" % mode)
            return
        # GB-47: hard position-cap gate (PAPER and LIVE), re-checked again right before every insert
        if self._cap_blocked(sleeve, sym):
            return
        if mode == "LIVE":
            if sleeve != "PERPS":
                db.decide(self.conn, sleeve, sym, "SKIP", "LIVE mode: MEME sleeve not enabled on Hyperliquid (PERPS only; Polymarket 15m/1h is PAPER only)")
                return
            import live_exec
            if db.pending_live_cancels(self.conn):
                db.decide(self.conn, sleeve, sym, "SKIP", "[LIVE] waiting for cancellation of an earlier Hyperliquid order")
                return
            rd = live_exec.check_live_readiness(self.conn, requested_budget_usd=live_max_usd)
            db.save_live_readiness(self.conn, rd)
            if not rd["ready"]:
                db.decide(self.conn, sleeve, sym, "SKIP", "LIVE readiness blocked: " + "; ".join(rd["blockers"]))
                return
            real_equity = float((rd.get("account_summary") or {}).get("total_equity_usd") or 0.0)
            eff_equity = min(real_equity, live_max_usd)
            live_lev = live_exec.live_perp_leverage()
            margin_cap = eff_equity * risk.max_fraction_for_mode(st["market_mode"])
            pilot_mult = float(rm.get("pilot_size_mult", 1.0))
            # On small budgets (<= $150), 0.25x pilot throttle crushes trades below Hyperliquid's $10 min notional
            # and results in ~$0.50 margin fills. Keep full risk.py margin cap on small budgets.
            eff_pilot = pilot_mult if (eff_equity > 150.0 or margin_cap * pilot_mult >= 10.5) else 1.0
            target_margin = min(float(p["margin_usd"]), margin_cap) * eff_pilot
            size = target_margin * live_lev
        else:
            size = min(float(p["margin_usd"]), st["equity_usd"] * risk.max_fraction_for_mode(st["market_mode"]))
        # GB-84: CUSUM_Mild concept-drift throttle - defensive PERPS sizing multiplier applied
        # ABOVE risk.py caps (0.25x..1.0x, never > 1.0x). Never touches hard stops, position
        # caps or the kill switch. Any error -> 1.0x.
        drift_mult = 1.0
        if sleeve == "PERPS":
            try:
                import drift_guard
                drift_mult = drift_guard.clamp_multiplier(drift_guard.sizing_multiplier(self.conn, mode="LIVE" if str(mode).upper() == "LIVE" else "PAPER"))
            except Exception:
                drift_mult = 1.0
            if drift_mult < 1.0:
                size = size * drift_mult
        now = db.ts()
        posted_ms = time.time() * 1000.0  # GB-84: default quote time (PERPS overwrites it when the quote is posted)
        if sleeve == "PERPS":
            book = market.hl_book(sym)
            if not book or not book["levels"][0] or not book["levels"][1]:
                db.decide(self.conn, sleeve, sym, "SKIP", "FLASH: book unknown, cannot price limit order")
                return
            bb, ba = float(book["levels"][0][0]["px"]), float(book["levels"][1][0]["px"])
            mid = (bb + ba) / 2
            spread = (ba - bb) / mid if mid > 0 else None
            if spread is None or spread > MAX_ENTRY_SPREAD:
                db.decide(self.conn, sleeve, sym, "SKIP", "FLASH: spread %s > %.2f%% -> skip perp entry (maker-first)"
                          % ("unknown" if spread is None else "%.3f%%" % (spread * 100), MAX_ENTRY_SPREAD * 100))
                return
            funding = p.get("funding")
            if funding is None:
                funding = market.hl_funding(sym)
            try:
                funding = None if funding is None else float(funding)
            except Exception:
                funding = None
            if funding_against(side, funding):
                db.decide(self.conn, sleeve, sym, "SKIP", "SKIP: funding against %s (%s, limit %.4f%%/hr)"
                          % (side, funding_txt(funding), FUNDING_AGAINST_MAX * 100.0))
                return
            # passive maker quote: rest at our own side of the book, never cross the spread
            limit = bb if side == "LONG" else ba
            slip = 0.0
            fee_rate = PERP_MAKER_FEE
            posted_ms = time.time() * 1000.0
        else:
            dx = market.dex_token(p["mint"])
            if not dx or not dx.get("priceUsd"):
                db.decide(self.conn, sleeve, sym, "SKIP", "FLASH: meme price unknown")
                return
            mid = float(dx["priceUsd"])
            limit = mid * (1 + risk.MAX_SLIPPAGE_PCT / 2)
            slip = risk.MAX_SLIPPAGE_PCT / 2
            fee_rate = MEME_PAPER_FEE
        if slip > risk.MAX_SLIPPAGE_PCT:
            db.decide(self.conn, sleeve, sym, "SKIP", "FLASH: slippage %.3f%% > 2%%" % (slip * 100))
            return
        if mode == "LIVE":
            import live_exec
            import math as _math
            meta = live_exec.get_perp_meta().get(sym)
            if not meta:
                db.decide(self.conn, sleeve, sym, "SKIP", "LIVE: unknown Hyperliquid perp %s" % sym)
                return
            live_lev = min(live_exec.live_perp_leverage(), int(meta.get("max_leverage") or 1))
            live_rows = self.conn.execute(
                "SELECT margin_usd, size_usd, remaining_frac FROM positions WHERE status='OPEN' AND sleeve='PERPS'"
                " AND UPPER(COALESCE(mode,'PAPER'))='LIVE'").fetchall()
            used_margin = sum(float(r["margin_usd"] or r["size_usd"] or 0) * float(r["remaining_frac"] if r["remaining_frac"] is not None else 1.0)
                              for r in live_rows)
            exchange_positions = (rd.get("account_summary") or {}).get("perp_positions") or []
            exchange_used_margin = sum(
                float(x.get("position_value") or 0) / max(1.0, float((x.get("leverage") or {}).get("value") or 1.0))
                for x in exchange_positions)
            if any(x.get("coin") == sym for x in exchange_positions):
                db.decide(self.conn, sleeve, sym, "SKIP", "LIVE: Hyperliquid already has an open %s position" % sym)
                return
            budget = min(float(live_max_usd), float(real_equity or 0.0))
            per_trade_margin_cap = budget * risk.max_fraction_for_mode(st["market_mode"])
            _user_cap = db.perp_position_cap(self.conn)
            if _user_cap is not None:
                per_trade_margin_cap = min(per_trade_margin_cap, _user_cap, float(live_max_usd))
            allowed_margin = max(0.0, min(per_trade_margin_cap, budget - max(used_margin, exchange_used_margin)))
            _acct = rd.get("account_summary") or {}
            if _acct.get("user_abstraction") == "unifiedAccount" and _acct.get("withdrawable_usd") is not None:
                # Leave 1% of the available collateral for fees.
                allowed_margin = min(allowed_margin, max(0.0, float(_acct["withdrawable_usd"])) * 0.99)
            allowed = allowed_margin * live_lev
            step = 10 ** (-int(meta["sz_decimals"]))
            px_live = float(live_exec.round_price(limit, sz_decimals=meta["sz_decimals"]))
            min_steps = _math.ceil((10.05 / px_live) / step - 1e-9)
            minimum = min_steps * step * px_live
            size = min(size, allowed)
            if size < minimum:
                if minimum <= allowed + 1e-9:
                    size = minimum + 1e-8
                    db.event(self.conn, "LIVE_MIN_SIZE",
                             "%s LIVE size raised to Hyperliquid minimum executable $%.2f" % (sym, size))
                else:
                    db.decide(self.conn, sleeve, sym, "SKIP",
                              "LIVE: Hyperliquid minimum $%.2f exceeds remaining risk/live cap $%.2f" % (minimum, allowed))
                    return
        if mode == "LIVE" and rm.get("live_level", "L1") == "L1" and not p.get("_approved_id"):
            stop_pct = risk.stop_pct_for_mode(st["market_mode"])
            stop = limit * (1 + stop_pct) if side == "LONG" else limit * (1 - stop_pct)
            aid = db.create_pending_approval(
                self.conn, sleeve, sym, side, limit, stop, size,
                reason=p.get("reason", ""), payload=p, ttl_seconds=300,
            )
            db.publish(self.conn, "FLASH", "chief.approval", sleeve, {
                "approval_id": aid, "sleeve": sleeve, "symbol": sym, "side": side,
                "entry_price": limit, "stop_price": stop, "size_usd": size, "reason": p.get("reason", ""),
            })
            db.decide(self.conn, sleeve, sym, "PENDING_L1",
                      "L1 semi-auto approval #%d requested ($%.2f @ %.8g)" % (aid, size, limit))
            return
        cur = self.conn.execute("INSERT INTO orders (created_at, sleeve, symbol, side, limit_price, size_usd, status, updated_at, execution_mode)"
                                " VALUES (?,?,?,?,?,?,'OPEN',?,?)", (now, sleeve, sym, side, limit, size, now, mode))
        oid = cur.lastrowid
        if mode == "LIVE":
            if self._cap_blocked(sleeve, sym):
                self.conn.execute("UPDATE orders SET status='CANCELLED', updated_at=? WHERE id=?", (db.ts(), oid))
                self._alo_log(sleeve, oid, sym, side, mode, limit, mid, "CANCELED", posted_ms / 1000.0,
                              size=size, drift_mult=drift_mult, note="position cap blocked before send")
                return
            import live_exec
            res = live_exec.place_perp_order(
                coin=sym, is_buy=(side == "LONG"), size_usd=size, limit_px=limit,
                post_only=True, reduce_only=False, dry_run=False, conn=self.conn,
                live_max_usd=live_max_usd, real_equity=real_equity, market_mode=st["market_mode"],
                leverage=live_lev,
            )
            db.event(self.conn, "LIVE_PERP_ORDER", "%s %s $%.2f @ %.8g -> ok=%s %s" % (
                side, sym, size, limit, res.get("ok"), str(res.get("error") or res.get("response"))[:240]))
            if not res.get("ok"):
                self.conn.execute("UPDATE orders SET status='CANCELLED', updated_at=? WHERE id=?", (db.ts(), oid))
                db.decide(self.conn, sleeve, sym, "SKIP", "LIVE perp order rejected: %s" % (res.get("error") or "exchange rejected"))
                self._alo_log(sleeve, oid, sym, side, mode, limit, mid, "REJECTED", posted_ms / 1000.0,
                              size=size, drift_mult=drift_mult, note=str(res.get("error") or "exchange rejected")[:160])
                return
            status = live_exec.order_status(res)
            fill_qty = 0.0
            actual_px = float(res.get("price") or limit)
            live_error = None
            if "filled" in status:
                filled_info = status["filled"] or {}
                fill_qty = float(filled_info.get("totalSz") or 0.0)
                actual_px = float(filled_info.get("avgPx") or actual_px)
            elif "resting" in status:
                # Match PAPER: wait briefly for the passive order, then cancel any remainder.
                ex_oid = (status["resting"] or {}).get("oid")
                deadline = time.time() + risk.LIMIT_ORDER_CANCEL_SECONDS
                info = None
                try:
                    while time.time() < deadline:
                        time.sleep(0.5)
                        info = live_exec.perp_order_fill(ex_oid)
                        if info["status"] != "open":
                            break
                        if db.is_entries_paused(self.conn, "LIVE") or db.state(self.conn)["kill_switch"]:
                            break
                except Exception as e:
                    db.event(self.conn, "LIVE_PERP_STATUS_ERROR", "%s oid=%s: %s" % (sym, ex_oid, type(e).__name__))
                try:
                    if info is None or info["status"] == "open":
                        live_exec.cancel_perp_order(sym, ex_oid, conn=self.conn)
                    info = live_exec.perp_order_fill(ex_oid)
                    fill_qty = float(info["filled"])
                    actual_px = float(info["price"] or actual_px)
                    # GB-96: retry cancellation before abandoning tracking of a resting real order.
                    for _cancel_try in range(3):
                        if info["status"] != "open":
                            break
                        time.sleep(0.5 * (_cancel_try + 1))
                        try:
                            live_exec.cancel_perp_order(sym, ex_oid, conn=self.conn)
                            info = live_exec.perp_order_fill(ex_oid)
                        except Exception as ex_cancel:
                            db.event(self.conn, "LIVE_PERP_STATUS_ERROR", "%s oid=%s cancel retry: %s" % (
                                sym, ex_oid, type(ex_cancel).__name__))
                    fill_qty = float(info["filled"])
                    actual_px = float(info["price"] or actual_px)
                    if info["status"] == "open":
                        db.event(self.conn, "LIVE_PERP_CANCEL_ERROR", "%s oid=%s still open on Hyperliquid" % (sym, ex_oid))
                        db.remember_live_cancel(self.conn, sym, ex_oid)
                except Exception as e:
                    # If the exchange state cannot be read, recover any actual position rather than losing it.
                    db.event(self.conn, "LIVE_PERP_STATUS_ERROR", "%s oid=%s: %s" % (sym, ex_oid, type(e).__name__))
                    db.remember_live_cancel(self.conn, sym, ex_oid)
                    acct = live_exec.fetch_live_account()
                    for xp in (acct.get("perp_positions") or []):
                        if xp.get("coin") == sym and xp.get("side") == side:
                            fill_qty = float(xp.get("abs_szi") or 0.0)
                            actual_px = float(xp.get("entry_px") or actual_px)
                    if not acct.get("ok"):
                        # Preserve tracking conservatively; never silently discard a possibly filled real order.
                        fill_qty = float(res.get("size") or 0.0)
                        db.event(self.conn, "LIVE_PERP_UNCONFIRMED",
                                 "%s oid=%s fill unknown; recorded for monitoring" % (sym, ex_oid))
                if fill_qty <= 0:
                    live_error = "LIVE limit order not filled in %ds -> cancelled" % risk.LIMIT_ORDER_CANCEL_SECONDS
            elif "error" in status:
                live_error = "LIVE perp order rejected: %s" % status["error"]
            else:
                live_error = "LIVE perp order returned no recognized fill status"
                acct = live_exec.fetch_live_account()
                for xp in (acct.get("perp_positions") or []):
                    if xp.get("coin") == sym and xp.get("side") == side:
                        fill_qty = float(xp.get("abs_szi") or 0.0)
                        actual_px = float(xp.get("entry_px") or actual_px)
                        live_error = None
            if fill_qty <= 0:
                self.conn.execute("UPDATE orders SET status='CANCELLED', updated_at=? WHERE id=?", (db.ts(), oid))
                db.decide(self.conn, sleeve, sym, "SKIP", live_error or "LIVE perp order not filled")
                self._alo_log(sleeve, oid, sym, side, mode, limit, mid,
                              "REJECTED" if "error" in status else "CANCELED", posted_ms / 1000.0,
                              size=size, drift_mult=drift_mult, note=(live_error or "not filled")[:160])
                return
            self.conn.execute("UPDATE orders SET status='FILLED', updated_at=? WHERE id=?", (db.ts(), oid))
            self._alo_log(sleeve, oid, sym, side, mode, limit, mid, "FILLED", posted_ms / 1000.0,
                          size=fill_qty * actual_px, drift_mult=drift_mult, note="confirmed Hyperliquid fill")
            filled_at = db.ts()
            fill_px = actual_px
            exec_size = fill_qty * actual_px
            stop_pct = risk.stop_pct_for_mode(st["market_mode"])
            stop = fill_px * (1 + stop_pct) if side == "LONG" else fill_px * (1 - stop_pct)
            fee = exec_size * fee_rate
            # GB-47: final cap re-check + insert as one atomic write (serialized against other writers)
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cap_block = self._cap_blocked(sleeve, sym, log_skip=False)
                c = None if cap_block else self.conn.execute(
                    "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, pnl_usd,"
                    " qty, mint, margin_usd, stop_placed_at, filled_at, tier_hit, peak_price, fees_usd, mode, alarm_seen_at,"
                    " entry_liq_usd, entry_mint_sig, last_price, remaining_frac, realized_usd)"
                    " VALUES (?,?,?,?,?,?,?,'OPEN',0,?,?,?,?,?,0,?,?,?,?,?,?,?,1.0,?)",
                    (filled_at, sleeve, sym, side, fill_px, stop, exec_size, exec_size / fill_px, p.get("mint"), exec_size,
                 filled_at, filled_at, fill_px, fee, "LIVE", time.time(), None, None, fill_px, -fee))
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
            if cap_block:
                db.decide(self.conn, sleeve, sym, "SKIP", cap_block)
                db.event(self.conn, "LIVE_CAP_BLOCK", "%s %s LIVE order filled but position cap/duplicate blocked recording it" % (side, sym))
                return
            pid = c.lastrowid
            self.conn.execute(
                "INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd,"
                " slippage_pct, mode, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (filled_at, pid, sleeve, sym, "BUY" if side == "LONG" else "SELL", "LIVE_LIMIT",
                 fill_px, exec_size, fee, 0.0, "LIVE", "Hyperliquid LIVE maker order (funding %s)" % funding_txt(funding)))
            db.decide(self.conn, sleeve, sym, "TRADE", "%s | LIVE %s limit @ %.8g, $%.2f, stop %.8g"
                      % (p.get("reason", ""), side, fill_px, exec_size, stop))
            db.publish(self.conn, "FLASH", "flash.fill", sleeve, {"position_id": pid, "symbol": sym, "side": side, "mode": "LIVE"})
            try:  # GB-79: measurement-only fill markout record (never affects the trade)
                import quant_telemetry
                quant_telemetry.record_fill_markout(self.conn, pid, sleeve=sleeve, symbol=sym, side=side, fill_price=fill_px)
            except Exception:
                pass
            return
        # simulated limit order: wait up to LIMIT_ORDER_CANCEL_SECONDS for the market to trade at/through the limit
        filled, fill_px = False, None
        deadline = time.time() + risk.LIMIT_ORDER_CANCEL_SECONDS
        while True:
            if db.state(self.conn)["kill_switch"] or db.is_entries_paused(self.conn, "PAPER"):
                break
            if sleeve == "PERPS":
                b2 = market.hl_book(sym)
                if b2 and b2["levels"][0] and b2["levels"][1]:
                    bb2 = float(b2["levels"][0][0]["px"])
                    ba2 = float(b2["levels"][1][0]["px"])
                    # passive fill: the opposite side must trade through our resting price
                    if side == "LONG" and ba2 <= limit:
                        filled, fill_px = True, limit
                    elif side == "SHORT" and bb2 >= limit:
                        filled, fill_px = True, limit
                    if not filled:
                        # or a live trade printed through our resting price after we posted it
                        for t in market.hl_recent_trades(sym) or []:
                            try:
                                if float(t["time"]) >= posted_ms and (
                                        (side == "LONG" and float(t["px"]) <= limit)
                                        or (side == "SHORT" and float(t["px"]) >= limit)):
                                    filled, fill_px = True, limit
                                    break
                            except Exception:
                                continue
            else:
                dx = market.dex_token(p["mint"])
                if dx and dx.get("priceUsd") and float(dx["priceUsd"]) <= limit:
                    filled, fill_px = True, float(dx["priceUsd"])
            if filled or time.time() >= deadline:
                break
            time.sleep(0.5)
        if not filled:
            self.conn.execute("UPDATE orders SET status='CANCELLED', updated_at=? WHERE id=?", (db.ts(), oid))
            db.decide(self.conn, sleeve, sym, "SKIP", "FLASH: limit order not filled in %ds -> cancelled"
                      % risk.LIMIT_ORDER_CANCEL_SECONDS)
            _ks = False
            try:
                _ks = bool(db.state(self.conn)["kill_switch"])
            except Exception:
                pass
            self._alo_log(sleeve, oid, sym, side, mode, limit, mid, "CANCELED" if _ks else "EXPIRED",
                          posted_ms / 1000.0, size=size, drift_mult=drift_mult,
                          note="kill switch during wait" if _ks else "not filled in %ds" % risk.LIMIT_ORDER_CANCEL_SECONDS)
            return
        self.conn.execute("UPDATE orders SET status='FILLED', updated_at=? WHERE id=?", (db.ts(), oid))
        filled_at = db.ts()
        stop_pct = risk.stop_pct_for_mode(st["market_mode"])
        stop = fill_px * (1 + stop_pct) if side == "LONG" else fill_px * (1 - stop_pct)
        fee = size * fee_rate
        # GB-47: final cap re-check + insert as one atomic write (after the limit-order wait / network calls)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cap_block = self._cap_blocked(sleeve, sym, log_skip=False)
            if cap_block:
                self.conn.execute("ROLLBACK")
                self.conn.execute("UPDATE orders SET status='CANCELLED', updated_at=? WHERE id=?", (db.ts(), oid))
                db.decide(self.conn, sleeve, sym, "SKIP", cap_block)
                self._alo_log(sleeve, oid, sym, side, mode, limit, mid, "CANCELED", posted_ms / 1000.0,
                              size=size, drift_mult=drift_mult, note="filled but position cap blocked recording")
                return
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        try:
            c = self.conn.execute(
                "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, pnl_usd,"
                " qty, mint, margin_usd, stop_placed_at, filled_at, tier_hit, peak_price, fees_usd, mode, alarm_seen_at,"
                " entry_liq_usd, entry_mint_sig, last_price, remaining_frac, realized_usd)"
                " VALUES (?,?,?,?,?,?,?,'OPEN',0,?,?,?,?,?,0,?,?,?,?,?,?,?,1.0,?)",
                (filled_at, sleeve, sym, side, fill_px, stop, size, size / fill_px, p.get("mint"), size,
                 db.ts(), filled_at, fill_px, fee, mode, time.time(),
                 float(p["reserve_usd"]) if p.get("reserve_usd") else None, p.get("mint_sig"), fill_px, -fee))
            pid = c.lastrowid
            row = self.conn.execute("SELECT stop_price, stop_placed_at, filled_at FROM positions WHERE id=?", (pid,)).fetchone()
            if row["stop_price"] is None or row["stop_placed_at"][:19] != row["filled_at"][:19]:
                raise RuntimeError("stop not placed in same second")
            self.conn.execute("COMMIT")
        except Exception as e:
            self.conn.execute("ROLLBACK")  # GB-47: undo only this uncommitted insert; never touch other open positions
            self.conn.execute("UPDATE orders SET status='CANCELLED', updated_at=? WHERE id=?", (db.ts(), oid))
            db.decide(self.conn, sleeve, sym, "SKIP", "no stop, no trade (%s)" % type(e).__name__)
            self._alo_log(sleeve, oid, sym, side, mode, limit, mid, "CANCELED", posted_ms / 1000.0,
                          size=size, drift_mult=drift_mult, note="no stop, no trade")
            return
        self.conn.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd,"
                          " slippage_pct, mode, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          (filled_at, pid, sleeve, sym, side, "LIMIT_FILL", fill_px, size, fee, slip, mode,
                           ("simulated PAPER maker fill (passive limit, maker fee %.3f%%, funding %s)"
                            % (fee_rate * 100, funding_txt(funding))) if sleeve == "PERPS" else "simulated PAPER fill"))
        self.conn.execute("UPDATE desk_state SET equity_usd=equity_usd-? WHERE id=1", (fee,))
        extra = (" | maker entry fee %.3f%%, funding %s" % (fee_rate * 100, funding_txt(funding))) if sleeve == "PERPS" else ""
        db.decide(self.conn, sleeve, sym, "TRADE", "%s | PAPER %s limit filled @ %.8g, stop %.8g placed same second (%s)%s"
                  % (p.get("reason", ""), side, fill_px, stop, filled_at, extra))
        db.publish(self.conn, "FLASH", "flash.fill", sleeve, {"position_id": pid, "symbol": sym, "side": side})
        self._alo_log(sleeve, oid, sym, side, mode, limit, mid, "FILLED", posted_ms / 1000.0,
                      size=size, position_id=pid, drift_mult=drift_mult)
        try:  # GB-79: measurement-only fill markout record (never affects the trade)
            import quant_telemetry
            quant_telemetry.record_fill_markout(self.conn, pid, sleeve=sleeve, symbol=sym, side=side, fill_price=fill_px)
        except Exception:
            pass

    def close(self, p):
        pid = p["position_id"]
        pos = self.conn.execute("SELECT * FROM positions WHERE id=? AND status='OPEN'", (pid,)).fetchone()
        if not pos or pos["sleeve"] == "PREDICTION":
            return
        self.exit_position(pos, p.get("fraction", 1.0), p.get("reason", "exit"))

    def price_now(self, pos):
        if pos["sleeve"] == "PERPS":
            b = market.hl_book(pos["symbol"])
            if b and b["levels"][0] and b["levels"][1]:
                return float(b["levels"][0][0]["px"]) if pos["side"] == "LONG" else float(b["levels"][1][0]["px"])
            return None
        dx = market.dex_token(pos["mint"] or pos["symbol"])
        return float(dx["priceUsd"]) if dx and dx.get("priceUsd") else None

    def exit_position(self, pos, fraction, reason):
        px = self.price_now(pos)
        if px is None:
            px = pos["last_price"] or pos["entry_price"]
        frac_rem = pos["remaining_frac"] if pos["remaining_frac"] is not None else 1.0
        frac = min(fraction, frac_rem)
        sgn = 1 if pos["side"] == "LONG" else -1
        part = pos["size_usd"] * frac
        gross = sgn * (px / pos["entry_price"] - 1.0) * part
        fee = part * (self.taker() if pos["sleeve"] == "PERPS" else MEME_PAPER_FEE)
        realized = (pos["realized_usd"] or 0) + gross - fee
        left = frac_rem - frac
        pos_mode = (pos["mode"] or "PAPER").upper()
        if pos_mode == "LIVE" and pos["sleeve"] == "PERPS":
            try:
                import live_exec
                lpx = px * (0.99 if sgn > 0 else 1.01)
                original_qty = float(pos["qty"] or (pos["size_usd"] / pos["entry_price"]))
                close_qty = original_qty * frac
                meta = live_exec.get_perp_meta().get(pos["symbol"]) or {}
                # A partial close below Hyperliquid's $10 minimum cannot be submitted.
                # Close the remainder instead so the take-profit still exits real exposure.
                if left > 1e-9 and close_qty * px < 10.0:
                    frac = frac_rem
                    left = 0.0
                    close_qty = original_qty * frac
                acct = live_exec.fetch_live_account()
                if not acct.get("ok"):
                    raise RuntimeError("Hyperliquid account unavailable")
                xp = next((x for x in (acct.get("perp_positions") or [])
                           if x.get("coin") == pos["symbol"]), None)
                if xp is None:
                    # Already closed on the exchange (for example by a manual flatten).
                    db.event(self.conn, "LIVE_PERP_EXIT", "%s already flat on Hyperliquid" % pos["symbol"])
                    frac = frac_rem
                    left = 0.0
                else:
                    if xp.get("side") != pos["side"]:
                        raise RuntimeError("Hyperliquid position side differs from recorded position")
                    close_qty = min(close_qty, float(xp["abs_szi"]))
                    ex = live_exec.place_perp_order(
                        coin=pos["symbol"], is_buy=(sgn < 0), size_usd=close_qty * lpx, limit_px=lpx,
                        post_only=False, reduce_only=True, dry_run=False, conn=self.conn,
                        close_qty=close_qty,
                    )
                    db.event(self.conn, "LIVE_PERP_EXIT", "%s $%.2f @ %.8g -> ok=%s %s" % (
                        pos["symbol"], close_qty * px, lpx, ex.get("ok"), str(ex.get("error") or ex.get("response"))[:240]))
                    status = live_exec.order_status(ex)
                    filled = float((status.get("filled") or {}).get("totalSz") or 0.0) if ex.get("ok") else 0.0
                    if filled <= 0:
                        raise RuntimeError(str(ex.get("error") or status.get("error") or "exit not filled"))
                    avg = float((status.get("filled") or {}).get("avgPx") or px)
                    px = avg
                    step = 10 ** (-int(meta.get("sz_decimals", 8)))
                    if filled + step * 0.5 < close_qty:
                        frac = min(frac_rem, filled / original_qty)
                        left = frac_rem - frac
                part = pos["size_usd"] * frac
                gross = sgn * (px / pos["entry_price"] - 1.0) * part
                fee = part * self.taker()
                realized = (pos["realized_usd"] or 0) + gross - fee
            except Exception as e:
                db.event(self.conn, "LIVE_PERP_EXIT_ERROR", "%s: %s %s" % (pos["symbol"], type(e).__name__, str(e)[:160]))
                # Allow CASHOUT to retry a failed partial take-profit.
                if str(reason).startswith("CASHOUT: D2 partial"):
                    self.conn.execute("UPDATE positions SET tier_hit=0 WHERE id=? AND status='OPEN'", (pos["id"],))
                return
        self.conn.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd,"
                          " slippage_pct, mode, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          (db.ts(), pos["id"], pos["sleeve"], pos["symbol"], "SELL" if sgn > 0 else "BUY", "EXIT",
                           px, part, fee, None, pos_mode, reason))
        if pos_mode != "LIVE":
            self.conn.execute("UPDATE desk_state SET equity_usd=equity_usd+? WHERE id=1", (gross - fee,))
        if left > 1e-9:
            self.conn.execute("UPDATE positions SET remaining_frac=?, realized_usd=?, last_price=? WHERE id=?",
                              (left, realized, px, pos["id"]))
            return
        self.conn.execute("UPDATE positions SET status='CLOSED', closed_at=?, pnl_usd=?, realized_usd=?, remaining_frac=0,"
                          " exit_reason=?, last_price=? WHERE id=?", (db.ts(), realized, realized, reason, px, pos["id"]))
        st = db.state(self.conn)
        if pos_mode == "LIVE":
            live_pause = db.apply_live_loss(self.conn, realized)
            if live_pause:
                db.event(self.conn, "LIVE_LOSS_PAUSE", "LIVE loss streak -> LIVE entries paused until %s" % live_pause)
        if realized < 0:
            import risk
            if pos_mode != "LIVE":
                cl = st["consecutive_losses"] + 1
                pause = None
                if cl >= risk.CONSECUTIVE_LOSSES_PAUSE:
                    pause = (db.now_local() + timedelta(minutes=risk.LOSS_PAUSE_MINUTES)).strftime("%Y-%m-%d %H:%M:%S UTC-6")
                    cl = 0
                self.conn.execute("UPDATE desk_state SET consecutive_losses=?, pause_until=COALESCE(?, pause_until) WHERE id=1",
                                  (cl, pause))
            if pos["sleeve"] == "PERPS":
                # GB-12: smart directional cooldown (scratches < 0.5% of size record nothing)
                db.record_perps_cooldown(self.conn, pos["symbol"], pos["side"], realized,
                                         pos["size_usd"], reason, mode=pos_mode)
            else:
                self.conn.execute("INSERT INTO lessons (created_at, sleeve, symbol, lesson, check_rule) VALUES (?,?,?,?,?)",
                                  (db.ts(), pos["sleeve"], pos["symbol"],
                                   ("[LIVE] " if pos_mode == "LIVE" else "") + "Loss %.2f USD on %s %s (%s): block re-entry on this symbol" % (realized, pos["side"], pos["symbol"], reason),
                                   ("mint:%s" % pos["mint"]) if pos["sleeve"] == "MEMES" and pos["mint"] else ("symbol:%s" % pos["symbol"])))
        elif pos_mode != "LIVE":
            self.conn.execute("UPDATE desk_state SET consecutive_losses=0 WHERE id=1")
        db.decide(self.conn, pos["sleeve"], pos["symbol"], "EXIT", "%s @ %.8g, pnl %.2f USD (%s)" % (reason, px, realized, pos_mode))
        self._drift_sync(pos)


# ---------------------------------------------------------------- PRICE FEED
_MIDS_LOCK = threading.Lock()
_MIDS = {"mids": {}, "ts": 0.0, "ok": 0, "fail": 0}


def mids_snapshot():
    """(copy of latest allMids dict, epoch of last successful fetch)."""
    with _MIDS_LOCK:
        return dict(_MIDS["mids"]), _MIDS["ts"]


def mids_age(now=None):
    """Seconds since the last successful allMids fetch, or None if never."""
    _, t = mids_snapshot()
    if not t:
        return None
    return (now or time.time()) - t


class PriceFeed(threading.Thread):
    """Lightweight daemon: POST /info {type: allMids} every PRICE_FEED_SECONDS.
    Updates the shared mid cache and, for every open PERPS position whose coin has a
    fresh mid, last_price and alarm_seen_at. Never places orders."""

    def __init__(self):
        super().__init__(name="PRICEFEED", daemon=True)

    def refresh_once(self, conn):
        mids = market.hl_all_mids()
        if not isinstance(mids, dict) or not mids:
            with _MIDS_LOCK:
                _MIDS["fail"] += 1
            return False
        now = time.time()
        with _MIDS_LOCK:
            _MIDS["mids"] = mids
            _MIDS["ts"] = now
            _MIDS["ok"] += 1
        rows = conn.execute("SELECT id, symbol FROM positions WHERE status='OPEN' AND sleeve='PERPS'").fetchall()
        for r in rows:
            v = mids.get(r["symbol"])
            try:
                px = float(v) if v is not None else None
            except Exception:
                px = None
            if px is None or not (px > 0):
                continue
            conn.execute("UPDATE positions SET last_price=?, alarm_seen_at=? WHERE id=? AND status='OPEN'",
                         (px, now, r["id"]))
        return True

    def run(self):
        conn = db.connect()
        while not STOP.is_set():
            t0 = time.time()
            try:
                self.refresh_once(conn)
            except Exception as e:
                log("price feed error: %s" % type(e).__name__)
            STOP.wait(max(0.05, PRICE_FEED_SECONDS - (time.time() - t0)))
        conn.close()


# ---------------------------------------------------------------- ALARM
class Alarm(Agent):
    NAME = "ALARM"
    interval = 1.0

    def setup(self):
        self.last_meme_check = {}

    def step(self):
        opens = self.conn.execute("SELECT * FROM positions WHERE status='OPEN' AND sleeve!='PREDICTION'").fetchall()
        for pos in opens:
            self.watch(pos)
        self.detail = "watching %d open" % len(opens)

    def exit(self, pos, why):
        db.publish(self.conn, "ALARM", "flash.exit", pos["sleeve"], {"position_id": pos["id"], "fraction": 1.0, "reason": "ALARM: " + why})

    def watch(self, pos):
        import risk
        now = time.time()
        if pos["sleeve"] == "PERPS":
            if pos["opened_at"]:
                od = db._parse_ts(pos["opened_at"])
                if od is not None and (db.now_local() - od).total_seconds() >= MAX_PERP_HOLD_HOURS * 3600.0:
                    self.exit(pos, "max hold time (24h)")
                    return
            b = market.hl_book(pos["symbol"])
            fresh = False
            if b and b["levels"][0] and b["levels"][1]:
                if now - float(b.get("time", 0)) / 1000.0 <= BOOK_STALE_SECONDS:
                    fresh = True
                bb, ba = float(b["levels"][0][0]["px"]), float(b["levels"][1][0]["px"])
                px = bb if pos["side"] == "LONG" else ba
                spread = (ba - bb) / ((ba + bb) / 2)
                self.conn.execute("UPDATE positions SET last_price=? WHERE id=?", (px, pos["id"]))
                if spread > risk.MAX_SLIPPAGE_PCT:
                    self.exit(pos, "spread blowout %.3f%%" % (spread * 100))
                    return
                stop_px = pos["stop_price"]
                st_now = db.state(self.conn)
                tight = counter_trend_tight_stop(
                    pos["symbol"], pos["side"], pos["entry_price"], stop_px, px, st_now["btc_1h_pct"]
                )
                if tight is not None:
                    self.conn.execute("UPDATE positions SET stop_price=? WHERE id=?", (tight, pos["id"]))
                    db.event(self.conn, "STOP_TIGHTEN",
                             "%s %s stop %.8g -> %.8g (BTC 1h %+.2f%% counter-trend)" % (
                                 pos["symbol"], pos["side"], stop_px, tight, st_now["btc_1h_pct"]))
                    stop_px = tight
                hit = px <= stop_px if pos["side"] == "LONG" else px >= stop_px
                if hit:
                    self.exit(pos, "stop hit at %.8g (stop %.8g)" % (px, stop_px))
                    return
            ctxs = market.hl_meta_ctxs()
            if ctxs and pos["symbol"] in ctxs:
                try:
                    f = float(ctxs[pos["symbol"]]["funding"])
                    if pos["entry_funding"] is None:
                        self.conn.execute("UPDATE positions SET entry_funding=? WHERE id=?", (f, pos["id"]))
                    elif funding_flip_adverse(pos["side"], pos["entry_funding"], f):
                        self.exit(pos, "funding flip against %s %.6f -> %.6f (adverse >= %.5f/hr)"
                                  % (pos["side"], pos["entry_funding"], f, FUNDING_FLIP_MIN))
                        return
                except Exception:
                    pass
        else:
            fresh = False
            if now - self.last_meme_check.get(pos["id"], 0) >= 10:
                self.last_meme_check[pos["id"]] = now
                dx = market.dex_token(pos["mint"])
                if dx and dx.get("priceUsd"):
                    fresh = True
                    self.conn.execute("UPDATE positions SET last_price=? WHERE id=?", (float(dx["priceUsd"]), pos["id"]))
                    liq = float((dx.get("liquidity") or {}).get("usd") or 0)
                    if pos["entry_liq_usd"] and liq < pos["entry_liq_usd"] * 0.98:
                        self.exit(pos, "LP liquidity -2%% or worse (%.0f -> %.0f)" % (pos["entry_liq_usd"], liq))
                        return
                mi = market.sol_mint_info(pos["mint"])
                if mi and pos["entry_mint_sig"]:
                    sig = "%s|%s|%s" % (mi["mintAuthority"], mi["freezeAuthority"], mi["supply"])
                    if sig != pos["entry_mint_sig"]:
                        self.exit(pos, "mint changed")
                        return
                rc = market.rugcheck(pos["mint"])
                if rc and rc.get("creator"):
                    for h in rc.get("topHolders") or []:
                        if h.get("owner") == rc["creator"] and float(h.get("pct") or 0) < 0.0001:
                            self.exit(pos, "dev moved tokens")
                            return
            else:
                fresh = True  # between meme polls, rely on last successful poll time
        if pos["sleeve"] == "PERPS" and not fresh:
            # The l2Book was missing / slow / carried an old book timestamp, but if the dedicated
            # allMids price feed is fresh, the desk is NOT blind: use the live mid for the stop check.
            mids, mts = mids_snapshot()
            if mts and time.time() - mts <= risk.ALARM_BLIND_EXIT_SECONDS:
                fresh = True
                try:
                    mid = float(mids.get(pos["symbol"])) if mids.get(pos["symbol"]) is not None else None
                except Exception:
                    mid = None
                if mid and mid > 0 and not (b and b.get("levels") and b["levels"][0] and b["levels"][1]):
                    self.conn.execute("UPDATE positions SET last_price=? WHERE id=?", (mid, pos["id"]))
                    hit = mid <= pos["stop_price"] if pos["side"] == "LONG" else mid >= pos["stop_price"]
                    if hit:
                        self.exit(pos, "stop hit at %.8g (stop %.8g, mid from price feed)" % (mid, pos["stop_price"]))
                        return
        if pos["sleeve"] == "PERPS" and PERPS_RED_STALE_HOLD_HOURS > 0:
            # GB-71: stale red hold exit (checked on the live price ALARM just saw)
            try:
                cur_px = None
                if fresh:
                    r_px = self.conn.execute("SELECT last_price FROM positions WHERE id=?", (pos["id"],)).fetchone()
                    cur_px = r_px["last_price"] if r_px is not None else None
                    if cur_px is None:
                        cur_px = pos["last_price"]
                if cur_px and stale_red_hold_due(pos, cur_px):
                    self.exit(pos, "stale red hold (%gh)" % PERPS_RED_STALE_HOLD_HOURS)
                    return
            except Exception as e:
                log("stale red hold check error: %s" % type(e).__name__)
        # measure blindness with the current clock (after the network calls), and re-read
        # alarm_seen_at because the price-feed thread may have refreshed it meanwhile
        t_now = time.time()
        row = self.conn.execute("SELECT alarm_seen_at FROM positions WHERE id=?", (pos["id"],)).fetchone()
        seen = (row["alarm_seen_at"] if row is not None else None) or pos["alarm_seen_at"] or t_now
        if fresh:
            self.conn.execute("UPDATE positions SET alarm_seen_at=? WHERE id=?", (t_now, pos["id"]))
        elif t_now - seen > risk.ALARM_BLIND_EXIT_SECONDS:
            self.exit(pos, "blind for %.1fs > %ds" % (t_now - seen, risk.ALARM_BLIND_EXIT_SECONDS))


def tighten_stop_to_breakeven(side, entry_price, current_stop):
    """Return entry_price if moving the stop there TIGHTENS it, else None (never loosens)."""
    if entry_price is None or current_stop is None:
        return None
    e, c = float(entry_price), float(current_stop)
    if side == "LONG":
        return e if c < e else None
    return e if c > e else None


def d2_manage_perp(cashout, pos):
    """GB-17 D2 exits for one OPEN PERPS position:
      * peak gain >= +3%: stop -> breakeven (entry), only tightening
      * gain >= +4% and nothing banked yet: close 50% (tier_hit -> 1), stop -> at least breakeven
      * gain >= +8% after the partial: close the remaining 50%
    The -5% hard stop, 24h max hold and counter-trend tight stop stay in ALARM."""
    conn = cashout.conn
    px = pos["last_price"]
    if not px or not pos["entry_price"]:
        return
    sgn = 1 if pos["side"] == "LONG" else -1
    entry = float(pos["entry_price"])
    gain = sgn * (px / entry - 1.0)
    peak = pos["peak_price"] or entry
    if (sgn > 0 and px > peak) or (sgn < 0 and px < peak):
        peak = px
        conn.execute("UPDATE positions SET peak_price=? WHERE id=?", (peak, pos["id"]))
    peak_gain = sgn * (peak / entry - 1.0)
    tier = pos["tier_hit"] or 0
    rem = pos["remaining_frac"] if pos["remaining_frac"] is not None else 1.0
    stop = pos["stop_price"]

    def lock_breakeven(why):
        nonlocal stop
        nb = tighten_stop_to_breakeven(pos["side"], entry, stop)
        if nb is not None:
            conn.execute("UPDATE positions SET stop_price=? WHERE id=?", (nb, pos["id"]))
            db.event(conn, "STOP_TIGHTEN", "%s %s stop %.8g -> %.8g (D2 breakeven, %s)" % (
                pos["symbol"], pos["side"], stop, nb, why))
            stop = nb

    if peak_gain >= D2_BE_AFTER - 1e-12:
        lock_breakeven("peak %+.2f%% >= +%.0f%%" % (peak_gain * 100.0, D2_BE_AFTER * 100.0))
    if tier == 0 and rem > 0.51 and gain >= D2_TP1 - 1e-12:
        conn.execute("UPDATE positions SET tier_hit=1 WHERE id=?", (pos["id"],))
        lock_breakeven("partial TP1 +%.0f%% banked" % (D2_TP1 * 100.0))
        db.publish(conn, "CASHOUT", "flash.exit", pos["sleeve"],
                   {"position_id": pos["id"], "fraction": D2_TP1_FRACTION,
                    "reason": "CASHOUT: D2 partial TP +%.0f%% hit (%+.2f%%) - banked 50%%, stop at breakeven"
                              % (D2_TP1 * 100.0, gain * 100.0)})
        tier = 1
    if tier >= 1 and gain >= D2_TP2 - 1e-12:
        db.publish(conn, "CASHOUT", "flash.exit", pos["sleeve"],
                   {"position_id": pos["id"], "fraction": 1.0,
                    "reason": "CASHOUT: D2 full TP +%.0f%% hit (%+.2f%%) - closed remaining position"
                              % (D2_TP2 * 100.0, gain * 100.0)})


# ---------------------------------------------------------------- CASHOUT
class Cashout(Agent):
    NAME = "CASHOUT"
    interval = 1.0

    def step(self):
        import risk
        for pos in self.conn.execute("SELECT * FROM positions WHERE status='OPEN' AND sleeve!='PREDICTION'").fetchall():
            if pos["sleeve"] == "PERPS":
                d2_manage_perp(self, pos)  # GB-17 D2 exits (MEMES keep the tier logic below)
                continue
            px = pos["last_price"]
            if not px:
                continue
            sgn = 1 if pos["side"] == "LONG" else -1
            gain = sgn * (px / pos["entry_price"] - 1.0)
            peak = pos["peak_price"] or pos["entry_price"]
            if (sgn > 0 and px > peak) or (sgn < 0 and px < peak):
                peak = px
                self.conn.execute("UPDATE positions SET peak_price=? WHERE id=?", (peak, pos["id"]))
            tier = pos["tier_hit"] or 0
            tiers = risk.TAKE_PROFIT_TIERS
            if tier < 3 and gain >= tiers[tier]:
                new_tier = tier + 1
                self.conn.execute("UPDATE positions SET tier_hit=? WHERE id=?", (new_tier, pos["id"]))
                if new_tier == 1:
                    self.conn.execute("UPDATE positions SET stop_price=entry_price WHERE id=?", (pos["id"],))
                if new_tier < 3:
                    db.publish(self.conn, "CASHOUT", "flash.exit", pos["sleeve"],
                               {"position_id": pos["id"], "fraction": 1.0 / 3.0,
                                "reason": "CASHOUT tier %d (+%.0f%%) banked" % (new_tier, tiers[tier] * 100)})
                else:
                    db.publish(self.conn, "CASHOUT", "flash.exit", pos["sleeve"],
                               {"position_id": pos["id"], "fraction": 1.0, "reason": "CASHOUT tier 3 (+120%) banked"})
                continue
            if tier >= 1:
                # trail: stop follows peak, never below entry
                if sgn > 0:
                    trail = max(pos["entry_price"], peak * (1 - 0.10))
                    new_stop = max(pos["stop_price"], trail)
                else:
                    trail = min(pos["entry_price"], peak * (1 + 0.10))
                    new_stop = min(pos["stop_price"], trail)
                if new_stop != pos["stop_price"]:
                    self.conn.execute("UPDATE positions SET stop_price=? WHERE id=?", (new_stop, pos["id"]))
                if (sgn > 0 and px <= pos["stop_price"]) or (sgn < 0 and px >= pos["stop_price"]):
                    db.publish(self.conn, "CASHOUT", "flash.exit", pos["sleeve"],
                               {"position_id": pos["id"], "fraction": 1.0, "reason": "CASHOUT trailing stop (never below entry)"})


def _hip3_shadow_loop():
    """GB-75: HIP-3 US-session trend SHADOW test (Mon 2026-12-28 / Tue 2026-12-29 CST).
    Shadow only: public read-only Hyperliquid data, writes only hip3_shadow_* tables.
    Runs in its own daemon thread with its own DB connection, so a slow or failing
    network call can never block or crash the trading agents."""
    try:
        import hip3_shadow
    except Exception as e:
        log("GB-75 hip3 shadow import failed: %s" % type(e).__name__)
        return
    while not STOP.is_set():
        try:
            hc = db.connect()
            try:
                hip3_shadow.tick(hc)
            finally:
                hc.close()
        except Exception as e:
            log("GB-75 hip3 shadow tick error: %s" % type(e).__name__)
        STOP.wait(60)


def main():
    import risk
    db.init_db()
    conn = db.connect()
    import poly_live_exec
    poly_live_exec.migrate_runtime_state(conn)  # GB-91: preserve existing Polymarket mode on first start
    _start_mode = db.get_runtime_mode(conn)
    _start_st = db.state(conn)
    _start_poly = (_start_st["poly_mode"] if _start_st is not None and "poly_mode" in _start_st.keys() else None) or "PAPER"
    db.event(conn, "START", "desk.py started pid=%d mode=%s poly_mode=%s" % (
        os.getpid(), _start_mode["mode"], _start_poly))
    conn.close()
    try:
        risk.verify_risk_integrity()
    except Exception as e:
        c = db.connect()
        import killswitch
        killswitch.trigger(c, "risk.py integrity failure at start: %s" % e)
        c.close()

    def _stop(*_):
        STOP.set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    from chief import Chief
    threads = [PriceFeed(), Monitor(), Hound(), Vault(), Shadow(), Echo(), Brain(), Flash(), Alarm(), Cashout(), Chief(STOP),
            prediction.Predict(STOP)]
    for t in threads:
        t.start()
    if intel is not None:  # GB-27: live Intel refresh loop -> intel_snapshot.json (daemon)
        try:
            intel.IntelLoop(STOP, log).start()
        except Exception as e:
            log("intel loop failed to start: %s" % type(e).__name__)
    if fundamentals is not None:  # GB-65: live RSS fundamentals cache refresher (daemon)
        try:
            fundamentals.FundamentalsLoop(STOP, log).start()
        except Exception as e:
            log("fundamentals loop failed to start: %s" % type(e).__name__)
    try:  # GB-79: quant telemetry (markouts + BTC hourly cache), measurement only, own DB connection
        import quant_telemetry
        quant_telemetry.set_logger(log)
        quant_telemetry.set_mids_getter(mids_snapshot)
        threading.Thread(target=quant_telemetry.background_loop, args=(STOP, db.connect),
                         name="QUANTTELEMETRY", daemon=True).start()
    except Exception as e:
        log("GB-79 quant telemetry thread failed to start: %s" % type(e).__name__)
    try:  # GB-75: HIP-3 shadow test loop (daemon, shadow only)
        threading.Thread(target=_hip3_shadow_loop, name="HIP3SHADOW", daemon=True).start()
    except Exception as e:
        log("GB-75 hip3 shadow thread failed to start: %s" % type(e).__name__)
    try:  # GB-84: drift guard state table + catch-up over clean closed PERPS trades
        import drift_guard
        _dc = db.connect()
        try:
            import poly_drift_guard
            for _gm in ("LIVE", "PAPER"):
                _ds = drift_guard.sync(_dc, mode=_gm)
                log("GB-84 drift guard [%s]: state=%s mult=%.2fx n=%s" % (_gm, _ds.get("state"), _ds.get("multiplier", 1.0), _ds.get("n_trades")))
                _pm, _ps = poly_drift_guard.sync_and_multiplier(_dc, mode=_gm)
                log("Polymarket drift guard [%s]: state=%s mult=%.2fx n=%s" % (_gm, _ps.get("state"), _pm, _ps.get("n_trades")))
        finally:
            _dc.close()
    except Exception as e:
        log("GB-84 drift guard init error: %s" % type(e).__name__)
    log("desk started pid=%d" % os.getpid())
    last_prune = 0.0
    while not STOP.is_set():
        time.sleep(1)
        # GB-26: prune old queue_messages once at start and then hourly
        if time.time() - last_prune >= 3600.0:
            last_prune = time.time()
            try:
                pc = db.connect()
                try:
                    pr = db.prune_queue_messages(pc)
                finally:
                    pc.close()
                if pr["deleted"]:
                    log("queue prune: deleted %d old queue_messages (%d -> %d)" % (pr["deleted"], pr["before"], pr["after"]))
            except Exception as e:
                log("queue prune error: %s" % type(e).__name__)
        dead = [t.name for t in threads if not t.is_alive()]
        if dead:
            log("thread(s) died: %s -> exiting for supervisor restart" % dead)
            sys.exit(2)
    log("desk stopping")


if __name__ == "__main__":
    main()
