"""PREDICT agent core (GB-19): PAPER-only Polymarket short-term crypto sleeve.

Replaces the Hyperliquid HIP-4 outcome sleeve. Scans live Polymarket
"Up or Down" crypto markets for BTC, ETH, SOL and XRP on the 15-minute,
1-hour and (GB-55) 4-hour windows only (5-minute windows, sports and
non-crypto markets are never traded).

Read-only public data only:
  * Polymarket Gamma  /events?slug=<coin>-updown-<15m|1h|4h>-<window start epoch>
  * Polymarket CLOB   /book?token_id=...
  * Hyperliquid       /info allMids + candleSnapshot 1m (Binance public klines fallback)
No keys, no wallet, never sends an order anywhere. PAPER_ONLY is hard-coded.

Fee model (matches Polymarket CLOB crypto fee schedule, takerOnly = true):
  * maker limit entry            -> 0 fee
  * maker limit take-profit exit -> 0 fee
  * settlement at $1 / $0        -> 0 fee
  * emergency stop-loss (market sell at the bid) -> taker fee
        fee_per_share = fee_rate * p * (1 - p)   (rate from Gamma feeSchedule)

Maker entry model (conservative PAPER fill):
  a resting BUY limit is posted at best_bid (or best_bid + tick when the spread
  is >= 2 ticks and the book passes the depth gate). It only counts as filled
  when a later book shows best_ask <= limit (the market traded down to us).
  Otherwise it expires after MAKER_ORDER_TTL_SECONDS. Unfilled orders cost nothing.

Fair probability: driftless log-normal model on the live Hyperliquid mid vs the
window open (1m candle open at the window start), plus a small capped momentum
tilt from the last 5 one-minute returns.
"""
import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

import db

try:
    import intel  # GB-27 live market Intel (cached snapshot, no network)
except Exception:
    intel = None
try:
    import fundamentals  # GB-65 macro calendar + live news shock guard
except Exception:
    fundamentals = None
import risk  # GB-69: CONSECUTIVE_LOSSES_PAUSE / LOSS_PAUSE_MINUTES (read only)
import prediction  # entry_block (kill switch / pause / macro blackout) + legacy HIP-4 close

SLEEVE = "PREDICTION"
AGENT = "PREDICT"
PAPER_ONLY = True  # open-source default: Polymarket safety lock. Set to False only to allow LIVE (also needs POLYMARKET_LIVE_ENABLED=1, a LIVE budget > 0 and the dashboard typed confirmation).
SOURCE = "Polymarket 15m/1h/4h crypto"

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
HL_INFO = "https://api.hyperliquid.xyz/info"
BINANCE = "https://api.binance.com/api/v3/klines"

COINS = ("BTC", "ETH", "SOL", "XRP")
TIMEFRAMES = {"15m": 900, "1h": 3600, "4h": 14400}   # GB-55: 4h added (BTC/ETH/SOL/XRP)
TF_ORDER = {"15m": 0, "1h": 1, "4h": 2}
SLUG_RE = re.compile(r"^(btc|eth|sol|xrp)-updown-(15m|1h|4h)-(\d{9,11})$")
POS_SYMBOL_RE = re.compile(r"^poly-(BTC|ETH|SOL|XRP)-(15M|1H|4H)-(UP|DOWN)$")
SPOT_LOOKBACK_SECONDS = 6 * 3600             # GB-55: 1m candles must reach back to a 4h window open (<= 4h ago)
HIP4_COIN_RE = re.compile(r"^#\d+$")

SCAN_SECONDS = 15.0
MANAGE_SECONDS = 5.0
SPOT_CACHE_SECONDS = 4.0
SUMMARY_DECISION_SECONDS = 60.0

MIN_T_LEFT = {"15m": 120.0, "1h": 480.0, "4h": 1920.0}   # skip < 2 min (15m) / < 8 min (1h) / < 32 min (4h, GB-55) left
MIN_ELAPSED = {"15m": 120.0}                  # GB-24: skip the first 2 min of every 15m window (1h / 4h: no opening buffer)
MAX_SPREAD_ABS = 0.04                         # ask - bid <= 4 cents
MAX_SPREAD_REL = 0.04                         # (ask - bid) / mid <= 4%
MIN_DEPTH_USD = 250.0                         # bid + ask notional within 5c of the touch
DEPTH_BAND = 0.05
TIGHT_SPREAD_TICKS = 2.0                      # improve by 1 tick only if spread >= 2 ticks
MID_MIN, MID_MAX = 0.10, 0.90
MAX_BOOK_AGE_SECONDS = 60.0
MAX_SPOT_AGE_SECONDS = 30.0
MIN_EDGE = 0.05                               # stressed net edge must be >= 5 cents / share
POLY_EDGE_BAR_15M = MIN_EDGE                  # set POLY_EDGE_BAR_4H back to 0.05 to restore the previous 4H bar
POLY_EDGE_BAR_1H = MIN_EDGE
POLY_EDGE_BAR_4H = 0.00


def poly_edge_bar(timeframe=None):
    tf = str(timeframe or "").strip().lower()
    if tf == "4h":
        return POLY_EDGE_BAR_4H
    if tf == "1h":
        return POLY_EDGE_BAR_1H
    if tf == "15m":
        return POLY_EDGE_BAR_15M
    return MIN_EDGE
EXIT_SLIPPAGE = 0.005                         # stressed cost for a stop exit (0.5 cent)
DEFAULT_FEE_RATE = 0.07                       # conservative fallback when Gamma has no schedule
MAKER_ORDER_TTL_SECONDS = 90.0
SIGMA_FLOOR_PER_SEC = 2e-5
VOL_CANDLES = 60
MOMENTUM_LOOKBACK = 5
MOMENTUM_MAX_TILT = 0.03

KELLY_FRACTION = 0.25
MAX_WEIGHT_PER_TRADE = 0.0075                 # GB-24: max 0.75% of equity per Polymarket bet (was 2%)
MAX_OPEN_POLY = 3
MAX_TOTAL_EXPOSURE = 0.06
MIN_TRADE_USD = 5.0
TAKE_PROFIT_GAIN = 0.25                       # maker TP when bid >= entry * 1.25 ...
TAKE_PROFIT_MIN_ABS = 0.04                    # ... and at least +4 cents
STOP_LOSS_PCT = -0.20                         # GB-35: emergency taker exit when bid <= entry * 0.80 (was -0.30)
# GB-37: Pure Hold-to-Expiry for Polymarket. While True, the routine early take-profit (TAKE_PROFIT_GAIN)
# and early stop-loss (STOP_LOSS_PCT) exits are OFF: open positions are held until the window expires and
# settle at $1.00 (win) / $0.00 (loss) with 0 exit fee. Kill switch, manual FLAT and expiry settlement are
# unaffected. Set back to False to restore the routine +25% TP / -20% SL exits.
HOLD_TO_EXPIRY = True
REENTRY_COOLDOWN_SECONDS = 900.0
# GB-24 tightening
ENTRY_PRICE_MIN = 0.73                        # GB-71: floor raised to 73c (band 73c-78c); GB-37 set 72c-78c (was 60c)
ENTRY_PRICE_MAX = 0.78
ENTRY_PRICE_MAX_15M = 0.77                    # GB-73: 15M entries capped at 77c (15M band 73c-77c); 1H/4H stay 73c-78c
TP_PRICE_CAP = 0.98                           # TP limit never above 98c so it stays fillable
LOSS_COOLDOWN_SECONDS = 3600.0                # after a losing Polymarket trade, block that coin (15m+1h+4h) for 60 min
SKIP_LOG_EVERY_SECONDS = 300.0                # log the same per-coin cooldown SKIP at most every 5 min
# GB-68: anti-stacking. At most this many OPEN positions + PENDING maker orders per (expiry end_ts, direction)
# across BTC/ETH/SOL/XRP (correlated coins), so only the highest-edge candidate is taken per window+direction.
# Opposite directions on the same expiry, or the same direction on a different expiry, stay allowed.
# Set POLY_MAX_PER_EXPIRY_DIRECTION=0 to disable the cap.
try:
    MAX_PER_EXPIRY_DIRECTION = int(os.environ.get("POLY_MAX_PER_EXPIRY_DIRECTION", "1"))
except (TypeError, ValueError):
    MAX_PER_EXPIRY_DIRECTION = 1
_skip_logged = {}
SETTLE_FALLBACK_AFTER_SECONDS = 600.0
SNAPSHOT_ROWS = 16

_S = requests.Session()
_S.headers.update({"User-Agent": "timeless-desk-predict-poly/1.0", "Accept": "application/json"})
_spot_cache = {}


# ------------------------------------------------------------------ helpers
def _f(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except Exception:
        return None


def _jsonlist(x):
    if isinstance(x, list):
        return x
    try:
        v = json.loads(x) if x else []
        return v if isinstance(v, list) else []
    except Exception:
        return []


def _get(url, params=None, timeout=8):
    try:
        r = _S.get(url, params=params, timeout=timeout)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def _post(url, body, timeout=8):
    try:
        r = _S.post(url, json=body, timeout=timeout)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def _eastern_utc_offset(now):
    """US Eastern UTC offset in seconds (-5h EST / -4h EDT), computed from the post-2007 DST rule
    (starts 2nd Sunday of March 02:00 local = 07:00 UTC, ends 1st Sunday of November 02:00 local = 06:00 UTC).
    No tzdata needed (Windows has no system tz database)."""
    u = datetime.fromtimestamp(float(now), timezone.utc)
    y = u.year
    mar1 = datetime(y, 3, 1, tzinfo=timezone.utc)
    first_sun_mar = 1 + (6 - mar1.weekday()) % 7
    dst_start = datetime(y, 3, first_sun_mar + 7, 7, tzinfo=timezone.utc)
    nov1 = datetime(y, 11, 1, tzinfo=timezone.utc)
    first_sun_nov = 1 + (6 - nov1.weekday()) % 7
    dst_end = datetime(y, 11, first_sun_nov, 6, tzinfo=timezone.utc)
    return -4 * 3600 if dst_start <= u < dst_end else -5 * 3600


def window_start(now, secs):
    if secs == 14400:
        # GB-55: Polymarket 4h windows are aligned to Eastern Time clock hours (00/04/08/12/16/20 ET),
        # e.g. 8PM-12AM ET, so in winter (EST) they start at 01/05/09/... UTC, not on the UTC 4h grid.
        # Walk back minute by minute (at most ~5h) to the latest ET 4h boundary at or before now;
        # this stays correct across the DST switch hours (a plain floor is off by 1h there).
        t = int(now) - int(now) % 60
        for _ in range(400):
            if (t + _eastern_utc_offset(t)) % secs == 0:
                return t
            t -= 60
        off = _eastern_utc_offset(now)
        local = float(now) + off
        return int(local - (local % secs) - off)
    return int(now - (now % secs))


def slug_for(coin, tf, start):
    return "%s-updown-%s-%d" % (coin.lower(), tf, int(start))


def parse_slug(slug):
    """Return (coin, tf, start) for an allowed 15m/1h/4h crypto up/down slug, else None."""
    m = SLUG_RE.match(str(slug or "").strip().lower())
    if not m:
        return None
    return m.group(1).upper(), m.group(2), int(m.group(3))


def market_allowed(slug, question=None):
    """True only for BTC/ETH/SOL/XRP 15m, 1h or 4h Up/Down markets."""
    p = parse_slug(slug)
    if not p:
        return False
    if question is not None and "up or down" not in str(question).lower():
        return False
    return True


def is_poly_symbol(sym):
    return bool(POS_SYMBOL_RE.match(str(sym or "")))


def pos_symbol(coin, tf, direction):
    return "poly-%s-%s-%s" % (coin.upper(), tf.upper(), direction.upper())


# ------------------------------------------------------------------ fees
def taker_fee_per_share(rate, p):
    """Polymarket dynamic taker fee per share: rate * p * (1 - p)."""
    if p is None:
        return 0.0
    p = max(0.0, min(1.0, float(p)))
    return max(0.0, float(rate or 0.0)) * p * (1.0 - p)


def maker_fee_per_share(rate, p):
    """Maker orders pay 0 on Polymarket (fee schedule takerOnly = true)."""
    return 0.0


def fee_for(kind, rate, p, shares):
    """kind: 'maker_entry' | 'maker_tp' | 'settle' -> 0 ; 'taker_stop' -> dynamic taker fee."""
    if kind in ("maker_entry", "maker_tp", "settle"):
        return 0.0
    if kind == "taker_stop":
        return max(0.0, shares) * taker_fee_per_share(rate, p)
    raise ValueError("unknown fee kind %r" % kind)


# ------------------------------------------------------------------ tables
def ensure_tables(conn):
    prediction.ensure_tables(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS prediction_poly_positions (
        position_id INTEGER PRIMARY KEY,
        slug TEXT, coin TEXT, timeframe TEXT, direction TEXT,
        token_id TEXT, condition_id TEXT,
        start_ts REAL, end_ts REAL, s_open REAL, s_entry REAL, p_est REAL,
        fee_rate REAL, tp_price REAL, created_at TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS prediction_poly_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT, created_epoch REAL,
        slug TEXT, coin TEXT, timeframe TEXT, direction TEXT, question TEXT,
        token_id TEXT, condition_id TEXT,
        start_ts REAL, end_ts REAL, s_open REAL, s_entry REAL,
        limit_px REAL, size_usd REAL, p_est REAL, edge REAL, stressed_edge REAL,
        fee_rate REAL, tick REAL, status TEXT, status_epoch REAL, note TEXT
    )""")
    _ensure_live_order_id_column(conn)
    try:  # fresh installs: local reports filter prediction_poly_orders by mode
        if "mode" not in [r[1] for r in conn.execute("PRAGMA table_info(prediction_poly_orders)").fetchall()]:
            conn.execute("ALTER TABLE prediction_poly_orders ADD COLUMN mode TEXT")
    except Exception:
        pass


def _ensure_live_order_id_column(conn):
    """GB-89: idempotent migration adding prediction_poly_orders.live_order_id (exchange order id)."""
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(prediction_poly_orders)").fetchall()]
        if "live_order_id" not in cols:
            try:
                conn.execute("ALTER TABLE prediction_poly_orders ADD COLUMN live_order_id TEXT")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    raise
    except Exception:
        pass  # never blocks startup; hooks tolerate a missing column


# ------------------------------------------------------------------ spot
def _hl_spot(coin, now):
    mids = _post(HL_INFO, {"type": "allMids"})
    px = _f(mids.get(coin)) if isinstance(mids, dict) else None
    c = _post(HL_INFO, {"type": "candleSnapshot",
                        "req": {"coin": coin, "interval": "1m", "startTime": int((now - SPOT_LOOKBACK_SECONDS) * 1000)}})
    if px is None or not isinstance(c, list) or len(c) < 10:
        return None
    candles = {}
    for k in c:
        t, o, cl = _f(k.get("t")), _f(k.get("o")), _f(k.get("c"))
        if t is not None and o and cl:
            candles[int(t // 1000)] = (o, cl)
    return {"px": px, "candles": candles, "source": "hyperliquid"}


def _binance_spot(coin, now):
    k = _get(BINANCE, {"symbol": coin + "USDT", "interval": "1m", "limit": SPOT_LOOKBACK_SECONDS // 60})
    if not isinstance(k, list) or len(k) < 10:
        return None
    candles = {}
    for row in k:
        t, o, cl = _f(row[0]), _f(row[1]), _f(row[4])
        if t is not None and o and cl:
            candles[int(t // 1000)] = (o, cl)
    px = _f(k[-1][4])
    return {"px": px, "candles": candles, "source": "binance"} if px else None


def spot(coin, now=None, max_age=SPOT_CACHE_SECONDS):
    now = now or time.time()
    c = _spot_cache.get(coin)
    if c and now - c["fetched"] <= max_age:
        return c
    d = _hl_spot(coin, now) or _binance_spot(coin, now)
    if d is None:
        return c
    d["fetched"] = time.time()
    d["sigma"] = realized_sigma(d["candles"])
    d["momentum"] = momentum(d["candles"])
    _spot_cache[coin] = d
    return d


def realized_sigma(candles):
    ts_ = sorted(candles)
    closes = [candles[t][1] for t in ts_[-(VOL_CANDLES + 1):]]
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0]
    if len(rets) < 5:
        return SIGMA_FLOOR_PER_SEC
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
    return max(math.sqrt(var) / math.sqrt(60.0), SIGMA_FLOOR_PER_SEC)


def momentum(candles):
    """Log return over the last MOMENTUM_LOOKBACK closed 1m candles."""
    ts_ = sorted(candles)
    if len(ts_) < MOMENTUM_LOOKBACK + 1:
        return 0.0
    a, b = candles[ts_[-(MOMENTUM_LOOKBACK + 1)]][1], candles[ts_[-1]][1]
    return math.log(b / a) if a > 0 and b > 0 else 0.0


def window_open(sp, start_ts):
    k = sp["candles"].get(int(start_ts)) if sp else None
    return k[0] if k else None


def close_at(sp, ts_):
    k = sp["candles"].get(int(ts_) - 60) if sp else None
    return k[1] if k else None


def fair_p_up(s_now, s_open, sigma, t_left, mom=0.0):
    if not s_now or not s_open or s_now <= 0 or s_open <= 0:
        return None
    if t_left is None or t_left <= 0:
        return 1.0 if s_now >= s_open else 0.0
    sig = max(sigma or 0.0, SIGMA_FLOOR_PER_SEC)
    denom = sig * math.sqrt(t_left)
    z = math.log(s_now / s_open) / (denom * math.sqrt(2.0))
    p = 0.5 * (1.0 + math.erf(z))
    if mom:
        tilt = max(-MOMENTUM_MAX_TILT, min(MOMENTUM_MAX_TILT, 0.5 * mom / max(denom, 1e-9) * 0.1))
        p = max(0.01, min(0.99, p + tilt))
    return p


# ------------------------------------------------------------------ markets
def fetch_event_market(slug):
    d = _get(GAMMA + "/events", {"slug": slug})
    if not isinstance(d, list) or not d:
        return None
    ms = d[0].get("markets") or []
    return ms[0] if ms else None


def fetch_clob_book(token_id):
    d = _get(CLOB + "/book", {"token_id": token_id})
    if not isinstance(d, dict):
        return None
    try:
        bids = sorted(((_f(x["price"]), _f(x["size"])) for x in d.get("bids") or []), key=lambda t: -t[0])
        asks = sorted(((_f(x["price"]), _f(x["size"])) for x in d.get("asks") or []), key=lambda t: t[0])
        bids = [b for b in bids if None not in b]
        asks = [a for a in asks if None not in a]
    except Exception:
        return None
    ts_ms = _f(d.get("timestamp"))
    return {"bids": bids, "asks": asks, "ts": ts_ms / 1000.0 if ts_ms else None,
            "tick": _f(d.get("tick_size")) or 0.01, "fetched": time.time()}


def discover(now=None):
    """Current 15m, 1h and 4h windows for BTC/ETH/SOL/XRP (deterministic slugs)."""
    now = now or time.time()
    want = [(coin, tf, secs, window_start(now, secs)) for coin in COINS for tf, secs in TIMEFRAMES.items()]
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(lambda w: fetch_event_market(slug_for(w[0], w[1], w[3])), want))
    out, missing = [], []
    for (coin, tf, secs, st), m in zip(want, res):
        slug = slug_for(coin, tf, st)
        if not m:
            missing.append(slug)
            continue
        mslug = m.get("slug") or slug
        if not market_allowed(mslug, m.get("question")):
            continue
        outs = [str(o) for o in _jsonlist(m.get("outcomes"))]
        toks = [str(t) for t in _jsonlist(m.get("clobTokenIds"))]
        if len(outs) != 2 or len(toks) != 2 or "Up" not in outs or "Down" not in outs:
            continue
        fs = m.get("feeSchedule") if isinstance(m.get("feeSchedule"), dict) else None
        rate = _f(fs.get("rate")) if fs else None
        if rate is None:
            rate = 0.0 if m.get("feesEnabled") is False else DEFAULT_FEE_RATE
        out.append({
            "coin": coin, "timeframe": tf, "slug": mslug,
            "question": m.get("question"), "condition_id": m.get("conditionId"),
            "start_ts": float(st), "end_ts": float(st + secs),
            "up_token": toks[outs.index("Up")], "down_token": toks[outs.index("Down")],
            "fee_rate": max(0.0, rate),
            "tick": _f(m.get("orderPriceMinTickSize")) or 0.01,
            "volume": _f(m.get("volumeNum")) or _f(m.get("volume")),
            "liquidity": _f(m.get("liquidityNum")) or _f(m.get("liquidity")),
            "active": bool(m.get("active")) and not m.get("closed"),
            "accepting": bool(m.get("acceptingOrders")),
        })
    return out, missing


# ------------------------------------------------------------------ gates
def time_gate(tf, t_left):
    if t_left is None:
        return "no end time"
    if t_left <= 0:
        return "window ended"
    if tf not in MIN_T_LEFT:
        return "timeframe %s not traded (only 15m / 1h / 4h)" % tf
    if t_left > TIMEFRAMES[tf]:
        return "window not started yet"
    elapsed = TIMEFRAMES[tf] - t_left
    if tf in MIN_ELAPSED and elapsed < MIN_ELAPSED[tf] - 1e-9:
        return "15m window buffer: first 2 min (%.0fs elapsed < %.0fs)" % (elapsed, MIN_ELAPSED[tf])
    if t_left < MIN_T_LEFT[tf] - 1e-9:
        return "too close to expiry (%.0fs left < %.0fs for %s)" % (t_left, MIN_T_LEFT[tf], tf)
    return None


def entry_price_max_for_timeframe(tf):
    """GB-73: 15M entries are capped at ENTRY_PRICE_MAX_15M (77c); 1H/4H keep ENTRY_PRICE_MAX (78c).
    Unknown/missing timeframe keeps the shared ENTRY_PRICE_MAX."""
    if str(tf or "").strip().lower() in ("15m", "15min"):
        return ENTRY_PRICE_MAX_15M
    return ENTRY_PRICE_MAX


def price_band_gate(entry, timeframe=None):
    """GB-24/GB-37/GB-73: only enter when the maker limit price is within ENTRY_PRICE_MIN and the
    timeframe's max (15M: 77c, 1H/4H: 78c), inclusive. timeframe=None keeps the shared 73c-78c band."""
    if entry is None:
        return "entry price missing"
    hi = entry_price_max_for_timeframe(timeframe) if timeframe is not None else ENTRY_PRICE_MAX
    if entry < ENTRY_PRICE_MIN - 1e-9 or entry > hi + 1e-9:
        tag = (" [%s]" % str(timeframe).upper()) if timeframe is not None and hi != ENTRY_PRICE_MAX else ""
        return "entry %.3f outside %.2f-%.2f price band (favorites only)%s" % (entry, ENTRY_PRICE_MIN, hi, tag)
    return None


def tp_price_for(entry):
    """Maker TP = max(entry * 1.25, entry + 4c), capped at TP_PRICE_CAP (0.98)."""
    return min(max(entry * (1.0 + TAKE_PROFIT_GAIN), entry + TAKE_PROFIT_MIN_ABS), TP_PRICE_CAP)


def bet_size(eq, weight, exposure=0.0):
    """Polymarket bet size: quarter-Kelly weight, hard-capped at 0.75% of equity and by the total exposure cap."""
    return min(eq * weight, eq * MAX_WEIGHT_PER_TRADE, max(0.0, eq * MAX_TOTAL_EXPOSURE - exposure))


_parallel_paper = threading.local()


class _paper_ledger_scope:
    """GB-98c: evaluate the independent PAPER ledger; never submits a live order."""
    def __enter__(self):
        self.prev = getattr(_parallel_paper, "on", False)
        _parallel_paper.on = True
        return self

    def __exit__(self, *exc):
        _parallel_paper.on = self.prev
        return False


def _poly_guard_mode(conn):
    """Mode whose Polymarket losses govern the next Polymarket entry."""
    if PAPER_ONLY or getattr(_parallel_paper, "on", False):
        return "PAPER"
    try:
        rt = db.get_poly_runtime(conn)
        return "LIVE" if rt is not None and rt["poly_mode"] == "LIVE" else "PAPER"
    except Exception:
        return "PAPER"


def _mode_of(row):
    try:
        return "LIVE" if str(row["mode"] or "PAPER").strip().upper() == "LIVE" else "PAPER"
    except (KeyError, IndexError):
        return "PAPER"


def coin_loss_cooldown(conn, coin, now=None, mode=None):
    """GB-24: seconds left of the 1h per-coin loss cooldown, or 0.
    Looks at the latest CLOSED losing Polymarket position on this coin (15m, 1h or 4h, UP or DOWN) in positions;
    closed_at is stored in local UTC-6 text, same as db.ts(). Survives restarts (no extra state)."""
    coin = str(coin or "").upper()
    mode = mode or _poly_guard_mode(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
    mode_sql = ""
    args = [SLEEVE, "poly-%s-%%" % coin]
    if "mode" in cols:
        mode_sql = " AND (CASE WHEN UPPER(TRIM(COALESCE(mode,'PAPER')))='LIVE' THEN 'LIVE' ELSE 'PAPER' END)=?"
        args.append(mode)
    row = conn.execute(
        "SELECT closed_at FROM positions WHERE sleeve=? AND status='CLOSED' AND symbol LIKE ? AND pnl_usd < 0"
        " AND closed_at IS NOT NULL" + mode_sql + " ORDER BY closed_at DESC, id DESC LIMIT 1",
        tuple(args)).fetchone()
    if not row or not row["closed_at"]:
        return 0.0
    try:
        ct = datetime.strptime(str(row["closed_at"])[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
    except Exception:
        return 0.0
    now_dt = now if now is not None else db.now_local()
    left = LOSS_COOLDOWN_SECONDS - (now_dt - ct).total_seconds()
    return left if left > 0 else 0.0


def _log_skip_throttled(conn, key, sym, reason):
    t = time.time()
    _tag = getattr(db.decision_context, "mode", None)
    if _tag:
        key = _tag + ":" + key
    if t - _skip_logged.get(key, 0.0) < SKIP_LOG_EVERY_SECONDS:
        return
    _skip_logged[key] = t
    db.decide(conn, SLEEVE, sym, "SKIP", reason)


def book_stats(book, now):
    if not book or not book["bids"] or not book["asks"]:
        return None, "order book missing or one-sided"
    if book.get("ts") is not None and now - book["ts"] > MAX_BOOK_AGE_SECONDS:
        return None, "stale order book (%.0fs)" % (now - book["ts"])
    bb, ba = book["bids"][0][0], book["asks"][0][0]
    if not (0 < bb < ba < 1):
        return None, "crossed/invalid book"
    bid_depth = sum(p * s for p, s in book["bids"] if p >= bb - DEPTH_BAND)
    ask_depth = sum(p * s for p, s in book["asks"] if p <= ba + DEPTH_BAND)
    mid = (bb + ba) / 2.0
    return {"best_bid": bb, "best_ask": ba, "mid": mid, "spread": ba - bb,
            "spread_rel": (ba - bb) / mid if mid > 0 else None,
            "depth_usd": bid_depth + ask_depth, "bid_depth_usd": bid_depth,
            "tick": book.get("tick") or 0.01}, "ok"


def quality_gate(st):
    """Spread / liquidity / odds gates. Returns reason or None."""
    if st["spread"] > MAX_SPREAD_ABS + 1e-9:
        return "spread %.3f > %.2f" % (st["spread"], MAX_SPREAD_ABS)
    if st["spread_rel"] is not None and st["spread_rel"] > MAX_SPREAD_REL + 1e-9:
        return "relative spread %.1f%% > %.0f%%" % (st["spread_rel"] * 100, MAX_SPREAD_REL * 100)
    if st["depth_usd"] < MIN_DEPTH_USD:
        return "book depth $%.0f < $%.0f" % (st["depth_usd"], MIN_DEPTH_USD)
    if not (MID_MIN <= st["mid"] <= MID_MAX):
        return "extreme odds mid %.3f" % st["mid"]
    return None


def maker_price(st, depth_ok=True):
    """Resting BUY limit: best_bid, or best_bid + tick when the spread is tight (>= 2 ticks)
    and depth passes. Never crosses the ask (stays maker)."""
    tick = st.get("tick") or 0.01
    px = st["best_bid"]
    if depth_ok and st["spread"] >= TIGHT_SPREAD_TICKS * tick - 1e-9:
        px = st["best_bid"] + tick
    px = min(px, st["best_ask"] - tick)
    return round(max(tick, px), 4)


def evaluate_edge(p_est, entry, spread, fee_rate, exit_bid):
    """Maker entry: entry fee = 0.
    net edge      = p_est - entry
    stressed edge = p_est - entry - (spread + exit slippage + taker stop-exit fee)"""
    exit_fee = taker_fee_per_share(fee_rate, exit_bid if exit_bid is not None else entry)
    cost = (spread or 0.0) + EXIT_SLIPPAGE + exit_fee
    net = p_est - entry
    return {"edge": net, "cost": cost, "stressed_edge": net - cost, "exit_fee": exit_fee}


def quarter_kelly_weight(p_est, entry, stressed_edge, timeframe=None):
    if p_est is None or entry is None or not (0 < entry < 1):
        return 0.0
    if stressed_edge is None or stressed_edge < poly_edge_bar(timeframe) or p_est - entry <= 0:
        return 0.0
    f = (p_est - entry) / (1.0 - entry)
    return float(max(0.0, min(KELLY_FRACTION * f, MAX_WEIGHT_PER_TRADE)))


def clob_gate(c, now=None):
    """GB-32: (block_reason or None, note) from the Polymarket CLOB pressure of the latest scan."""
    cp = _LAST_CLOB.get(_clob_key(c.get("coin"), c.get("timeframe")))
    now = now or time.time()
    if not cp or not cp.get("valid") or now - cp.get("ts", 0) > POLY_INTEL_STALE_SECONDS:
        c["clob_pressure"] = None
        return None, ""
    c["clob_pressure"] = cp["pressure"]
    why = clob_pressure_veto(c.get("outcome"), cp["pressure"], True)
    if why:
        return why, ""
    return None, "CLOB pressure %+.2f (%s)" % (cp["pressure"], clob_lean(cp["pressure"], True))


def intel_gate(coin, direction):
    """GB-27: (block_reason or None, note). Fails open when Intel is missing/stale."""
    if intel is None:
        return None, ""
    try:
        ci = intel.get_coin_intel(coin)
        return intel.poly_intel_check(direction, ci)
    except Exception:
        return None, ""


# ------------------------------------------------------------------ GB-32 Polymarket CLOB pressure + Polymarket Intel
BASE = os.path.dirname(os.path.abspath(__file__))
POLY_INTEL_PATH = os.environ.get("TIMELESS_POLY_INTEL_SNAPSHOT", os.path.join(BASE, "poly_intel_snapshot.json"))
CLOB_PRESSURE_BAND = 0.10          # USD depth counted within 10c of each touch
CLOB_VETO_THRESHOLD = 0.45         # veto UP if pressure <= -0.45 ; veto DOWN if pressure >= +0.45
CLOB_LEAN_THRESHOLD = 0.15         # |pressure| below this = FLAT
PERPS_LEAN_THRESHOLD = 0.25        # perps Intel vote threshold (same as intel.VOTE_THRESHOLD)
POLY_INTEL_STALE_SECONDS = 90.0
_LAST_CLOB = {}                    # (coin, tf) -> {"pressure", "valid", "ts"} from the latest scan


def _clob_key(coin, tf):
    """GB-55: normalized (COIN, tf) key for the per-market CLOB pressure cache (15m / 1h / 4h)."""
    if intel is not None and hasattr(intel, "poly_clob_key"):
        try:
            return intel.poly_clob_key(coin, tf)
        except Exception:
            pass
    t = str(tf or "").strip().lower()
    t = {"4hr": "4h", "4hour": "4h", "hourly": "1h", "60m": "1h", "15min": "15m"}.get(t, t)
    return str(coin or "").strip().upper(), t


def _book_side_usd(levels, best, band, is_bid):
    if not levels:
        return 0.0
    tot = 0.0
    for p, sz in levels:
        if p is None or sz is None:
            continue
        if (is_bid and p >= best - band - 1e-12) or ((not is_bid) and p <= best + band + 1e-12):
            tot += max(0.0, p) * max(0.0, sz)
    return tot


def clob_book_pressure(up_book, down_book, depth_band=CLOB_PRESSURE_BAND):
    """Polymarket CLOB orderbook pressure in [-1, +1] (+1 = strong UP buy pressure).

    UP bids (buying UP) and DOWN asks (selling DOWN) are bullish UP pressure;
    DOWN bids (buying DOWN) and UP asks (selling UP) are bearish DOWN pressure.
    pressure = (bull - bear) / (bull + bear). Each book must be two-sided, otherwise
    the result is pressure 0.0 with valid=False (the veto then fails open)."""
    out = {"up_bid_usd": None, "up_ask_usd": None, "down_bid_usd": None, "down_ask_usd": None,
           "bull_usd": 0.0, "bear_usd": 0.0, "pressure": 0.0, "valid": False, "up_ok": False, "down_ok": False}
    for name, bk in (("up", up_book), ("down", down_book)):
        if not isinstance(bk, dict):
            continue
        bids, asks = bk.get("bids") or [], bk.get("asks") or []
        if bids:
            out[name + "_bid_usd"] = round(_book_side_usd(bids, bids[0][0], depth_band, True), 2)
        if asks:
            out[name + "_ask_usd"] = round(_book_side_usd(asks, asks[0][0], depth_band, False), 2)
        out[name + "_ok"] = bool(bids) and bool(asks)
    if not (out["up_ok"] and out["down_ok"]):
        return out
    bull = (out["up_bid_usd"] or 0.0) + (out["down_ask_usd"] or 0.0)
    bear = (out["down_bid_usd"] or 0.0) + (out["up_ask_usd"] or 0.0)
    out["bull_usd"], out["bear_usd"] = round(bull, 2), round(bear, 2)
    if bull + bear <= 0:
        return out
    out["pressure"] = round(max(-1.0, min(1.0, (bull - bear) / (bull + bear))), 4)
    out["valid"] = True
    return out


def clob_lean(pressure, valid=True):
    if not valid or pressure is None:
        return "FLAT"
    if pressure >= CLOB_LEAN_THRESHOLD:
        return "BULLISH"
    if pressure <= -CLOB_LEAN_THRESHOLD:
        return "BEARISH"
    return "FLAT"


def clob_veto_side(pressure, valid=True):
    """Side that the CLOB pressure would block: 'UP', 'DOWN' or None."""
    if not valid or pressure is None:
        return None
    if pressure <= -CLOB_VETO_THRESHOLD + 1e-12:
        return "UP"
    if pressure >= CLOB_VETO_THRESHOLD - 1e-12:
        return "DOWN"
    return None


def clob_pressure_veto(direction, pressure, valid=True):
    """(block_reason or None). Fails open when pressure is missing/invalid."""
    side = "UP" if str(direction or "").strip().lower() == "up" else (
        "DOWN" if str(direction or "").strip().lower() == "down" else None)
    if side is None or clob_veto_side(pressure, valid) != side:
        return None
    return "CLOB pressure veto: %s vs book pressure %+.2f" % (side, pressure)


def _perps_fresh(ci, now):
    if not isinstance(ci, dict):
        return None
    ts = _f(ci.get("ts"))
    p = _f(ci.get("pressure"))
    if ts is None or p is None or now - ts > 120.0:
        return None
    return p


def alignment(best_side, clob_p, clob_valid, perps_p, perps_veto=False):
    """Perps Intel vs Polymarket CLOB alignment for the candidate side.
    VETOED: a veto (CLOB or Perps Intel) opposes the side. ALIGNED: both lean the side's way.
    DIVERGENT: the two sources lean opposite ways, or one clearly leans against the side.
    NEUTRAL: otherwise (flat / missing data)."""
    side = str(best_side or "").upper()
    sgn = 1.0 if side == "UP" else (-1.0 if side == "DOWN" else 0.0)
    c = clob_p if (clob_valid and clob_p is not None) else None
    if perps_veto or (sgn and c is not None and clob_veto_side(c, True) == side):
        return "VETOED"
    if not sgn:
        return "NEUTRAL"
    cl = 0 if c is None else (1 if c >= CLOB_LEAN_THRESHOLD else (-1 if c <= -CLOB_LEAN_THRESHOLD else 0))
    pl = 0 if perps_p is None else (1 if perps_p >= PERPS_LEAN_THRESHOLD else (-1 if perps_p <= -PERPS_LEAN_THRESHOLD else 0))
    if cl and pl and cl != pl:
        return "DIVERGENT"
    if (cl and cl != sgn) or (pl and pl != sgn):
        return "DIVERGENT"
    if cl == sgn and pl == sgn:
        return "ALIGNED"
    if (cl == sgn or pl == sgn) and c is not None and perps_p is not None:
        return "ALIGNED"
    return "NEUTRAL"


def _read_perps_snapshot():
    """Read intel_snapshot.json (written by the Intel loop). No network."""
    path = os.environ.get("TIMELESS_INTEL_SNAPSHOT")
    if not path:
        if os.environ.get("TIMELESS_DESK_DB"):
            return {}
        path = os.path.join(BASE, "intel_snapshot.json")
    try:
        with open(path, encoding="utf-8") as f:
            return (json.load(f) or {}).get("coins") or {}
    except Exception:
        return {}


def _loose_stats(book):
    """Best bid/ask/mid for display even when the strict book_stats gate rejects the book."""
    if not isinstance(book, dict):
        return None
    bids, asks = book.get("bids") or [], book.get("asks") or []
    bb = bids[0][0] if bids else None
    ba = asks[0][0] if asks else None
    mid = (bb + ba) / 2.0 if bb is not None and ba is not None else (bb if bb is not None else ba)
    return {"best_bid": bb, "best_ask": ba, "mid": mid,
            "spread": (ba - bb) if bb is not None and ba is not None else None}


def _poly_market_intel(m, up_book, down_book, sp, now):
    """Compact per-market Intel record from data the scan already fetched (no network)."""
    tf = m["timeframe"]
    t_left = m["end_ts"] - now
    up = _loose_stats(up_book)
    dn = _loose_stats(down_book)
    cp = clob_book_pressure(up_book, down_book)
    rec = {"coin": m["coin"], "tf": tf, "slug": m["slug"], "question": m.get("question"),
           "up_token": str(m["up_token"]) if m.get("up_token") else None,
           "down_token": str(m["down_token"]) if m.get("down_token") else None,
           "t_left_sec": round(max(0.0, t_left), 1), "window_end_ts": m["end_ts"],
           "window_start_ts": m["start_ts"],
           "up_bid": up and up["best_bid"], "up_ask": up and up["best_ask"], "up_mid": up and up["mid"],
           "down_bid": dn and dn["best_bid"], "down_ask": dn and dn["best_ask"], "down_mid": dn and dn["mid"],
           "spread_cents": None, "fair_p_up": None, "fair_p_down": None, "s_open": None, "s_now": None,
           "delta_pct": None, "best_side": None, "best_entry": None, "edge_pct": None, "stressed_edge_pct": None,
           "in_band": False, "sides": {},
           "volume_usd": m.get("volume"), "liquidity_usd": m.get("liquidity"),
           "active": bool(m.get("active")) and bool(m.get("accepting"))}
    spreads = [x["spread"] for x in (up, dn) if x and x["spread"] is not None]
    if spreads:
        rec["spread_cents"] = round(min(spreads) * 100.0, 2)
    p_up = None
    if sp is not None and now - sp.get("fetched", 0) <= MAX_SPOT_AGE_SECONDS:
        s_open = window_open(sp, m["start_ts"])
        s_now = sp.get("px")
        rec.update(s_open=s_open, s_now=s_now)
        if s_open and s_now:
            rec["delta_pct"] = round((s_now / s_open - 1.0) * 100.0, 4)
            p_up = fair_p_up(s_now, s_open, sp.get("sigma"), t_left, sp.get("momentum") or 0.0)
    if p_up is not None:
        rec["fair_p_up"], rec["fair_p_down"] = round(p_up, 4), round(1.0 - p_up, 4)
    best = None
    for side, bk, ls in (("UP", up_book, up), ("DOWN", down_book, dn)):
        st, why = book_stats(bk, now)
        sd = {"bid": ls and ls["best_bid"], "ask": ls and ls["best_ask"], "entry": None, "fair": None,
              "edge_pct": None, "stressed_edge_pct": None, "in_band": False, "quality_ok": False,
              "gate": why if st is None else None}
        if st is not None:
            q = quality_gate(st)
            sd["quality_ok"] = q is None
            if q:
                sd["gate"] = q
            mpx = maker_price(st)
            sd["entry"] = mpx
            sd["in_band"] = price_band_gate(mpx, tf) is None
            if p_up is not None:
                pe = p_up if side == "UP" else 1.0 - p_up
                ev = evaluate_edge(pe, mpx, st["spread"], m["fee_rate"], st["best_bid"])
                sd["fair"] = round(pe, 4)
                sd["edge_pct"] = round(ev["edge"] * 100.0, 2)
                sd["stressed_edge_pct"] = round(ev["stressed_edge"] * 100.0, 2)
                sd["weight"] = quarter_kelly_weight(pe, mpx, ev["stressed_edge"], tf)
                sd["_stressed"] = ev["stressed_edge"]
        rec["sides"][side] = sd
        # ORACLE only enters in-band sides (ENTRY_PRICE_MIN-ENTRY_PRICE_MAX), so the best side is the in-band side with the best stressed edge
        if sd.get("_stressed") is not None and sd["quality_ok"] and sd["in_band"] and \
                (best is None or sd["_stressed"] > best[1]):
            best = (side, sd["_stressed"])
    for sd in rec["sides"].values():
        sd.pop("_stressed", None)
    if best is None:
        # no in-band side: show the market favorite (higher mid), else by fair probability
        um, dm = rec["up_mid"], rec["down_mid"]
        if um is not None or dm is not None:
            u = um if um is not None else 1.0 - dm
            best = ("UP" if u >= 0.5 else "DOWN", None)
        elif p_up is not None:
            best = ("UP" if p_up >= 0.5 else "DOWN", None)
    if best:
        rec["best_side"] = best[0]
        sd = rec["sides"][best[0]]
        rec["best_entry"] = sd["entry"] if sd["entry"] is not None else sd["ask"]
        rec["edge_pct"] = sd["edge_pct"]
        rec["stressed_edge_pct"] = sd["stressed_edge_pct"]
        rec["in_band"] = bool(sd["in_band"])
    rec.update(up_bid_usd=cp["up_bid_usd"], up_ask_usd=cp["up_ask_usd"], down_bid_usd=cp["down_bid_usd"],
               down_ask_usd=cp["down_ask_usd"], clob_pressure=cp["pressure"] if cp["valid"] else None,
               clob_valid=cp["valid"], clob_lean=clob_lean(cp["pressure"], cp["valid"]),
               clob_veto_side=clob_veto_side(cp["pressure"], cp["valid"]))
    rec["_time_gate"] = time_gate(tf, t_left)
    rec["_p_up_ok"] = p_up is not None
    return rec


def _oracle_gate(conn, rec, row, block, now):
    """Mirror ORACLE's entry gates for display. Returns (status, reason)."""
    coin, tf, side = rec["coin"], rec["tf"], rec.get("best_side")
    if not rec.get("active"):
        return "WAITING", "market not accepting orders"
    tg = rec.get("_time_gate")
    if tg:
        if "buffer" in tg or "too close" in tg:
            return "WINDOW_GUARD", tg
        return "WAITING", tg
    try:
        cd = coin_loss_cooldown(conn, coin) if conn is not None else 0.0
    except Exception:
        cd = 0.0
    if cd > 0:
        return "COOLDOWN", "%s loss cooldown, %dm left" % (coin, max(1, math.ceil(cd / 60.0)))
    if side and rec.get("clob_veto_side") == side:
        return "VETOED", "CLOB pressure veto: %s vs book pressure %+.2f" % (side, rec.get("clob_pressure") or 0.0)
    if side and rec.get("_perps_veto"):
        return "VETOED", rec["_perps_veto"]
    if block:
        return "WAITING", block
    if not rec.get("_p_up_ok"):
        return "WAITING", "window open price / spot not available yet"
    status = (row or {}).get("status")
    if status == "EDGE":
        e = rec.get("best_entry")
        return "READY", "edge on %s @ %s: stressed %+.1f%%" % (side or "?", ("%.0fc" % (e * 100)) if e is not None else "n/a",
                                                             rec.get("stressed_edge_pct") or 0.0)
    if not rec.get("in_band"):
        e = rec.get("best_entry")
        return "OFF_BAND", ("%s entry %s outside %.0fc-%.0fc band"
                            % (side or "?", ("%.0fc" % (e * 100)) if e is not None else "n/a",
                               ENTRY_PRICE_MIN * 100, entry_price_max_for_timeframe(tf) * 100))
    reason = (row or {}).get("reason") or "no edge yet"
    return "WAITING", reason[:140]


def build_poly_intel(conn, res, block=None, now=None):
    """Build the Polymarket Intel snapshot dict from one scan result (no network)."""
    now = now or time.time()
    scan_now = res.get("scanned_epoch") or now
    ctx = res.get("_intel_ctx") or {}
    rows_by = {(r.get("coin"), r.get("timeframe")): r for r in res.get("rows") or []}
    perps = _read_perps_snapshot()
    out = []
    for rec in ctx.get("markets") or []:
        rec = dict(rec)
        ci = perps.get(rec["coin"])
        pp_ = _perps_fresh(ci, now)
        rec["perps_pressure"] = round(pp_, 4) if pp_ is not None else None
        rec["perps_lean"] = (ci or {}).get("lean") if pp_ is not None else None
        pv = None
        if rec.get("best_side"):
            try:
                pv, _n = intel_gate(rec["coin"], rec["best_side"])
            except Exception:
                pv = None
        rec["_perps_veto"] = pv
        rec["alignment"] = alignment(rec.get("best_side"), rec.get("clob_pressure"), rec.get("clob_valid"),
                                     pp_, bool(pv))
        st, why = _oracle_gate(conn, rec, rows_by.get((rec["coin"], rec["tf"])), block, now)
        rec["oracle_status"], rec["oracle_reason"] = st, why
        for k in ("_time_gate", "_p_up_ok", "_perps_veto"):
            rec.pop(k, None)
        out.append(rec)
    for slug in ctx.get("missing") or []:
        p = parse_slug(slug)
        if p:
            out.append({"coin": p[0], "tf": p[1], "slug": slug, "question": None,
                        "t_left_sec": round(max(0.0, p[2] + TIMEFRAMES[p[1]] - scan_now), 1),
                        "window_end_ts": float(p[2] + TIMEFRAMES[p[1]]), "oracle_status": "WAITING",
                        "oracle_reason": "market not listed on Polymarket yet", "alignment": "NEUTRAL",
                        "clob_lean": "FLAT", "sides": {}, "missing": True})
    order = {c: i for i, c in enumerate(COINS)}
    out.sort(key=lambda r: (TF_ORDER.get(r["tf"], 9), order.get(r["coin"], 9)))
    spreads = [r["spread_cents"] for r in out if r.get("spread_cents") is not None]
    depth = 0.0
    for r in out:
        for k in ("up_bid_usd", "up_ask_usd", "down_bid_usd", "down_ask_usd"):
            depth += r.get(k) or 0.0
    return {"ts": scan_now, "written_at": now,
            "iso": datetime.fromtimestamp(scan_now, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "markets_count": len(out), "live_count": sum(1 for r in out if not r.get("missing")),
            "ready_count": sum(1 for r in out if r.get("oracle_status") == "READY"),
            "aligned_count": sum(1 for r in out if r.get("alignment") == "ALIGNED"),
            "vetoed_count": sum(1 for r in out if r.get("alignment") == "VETOED" or r.get("oracle_status") == "VETOED"),
            "avg_spread_cents": round(sum(spreads) / len(spreads), 2) if spreads else None,
            "total_clob_depth_usd": round(depth, 2),
            "entry_block": block, "clob_veto_threshold": CLOB_VETO_THRESHOLD,
            "band": [ENTRY_PRICE_MIN, ENTRY_PRICE_MAX], "band_15m": [ENTRY_PRICE_MIN, ENTRY_PRICE_MAX_15M], "scan_latency_s": round(res.get("latency_s") or 0.0, 2),
            "markets": out}


def write_poly_intel(snap):
    tmp = POLY_INTEL_PATH + ".tmp%d" % os.getpid()
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, allow_nan=False, default=str)
        for i in range(5):
            try:
                os.replace(tmp, POLY_INTEL_PATH)
                return True
            except PermissionError:
                time.sleep(0.05)
    except Exception:
        pass
    try:
        os.remove(tmp)
    except Exception:
        pass
    return False


# ------------------------------------------------------------------ GB-62 silent Polymarket 4H shadow log
# SHADOW ONLY: records live 4H spreads / edges / CLOB + Intel vetoes into poly_4h_shadow_log for the
# 3-day review. It never places, cancels or fills orders, never writes decisions, and never changes
# MIN_EDGE (0.05) or any other live rule. Every entry point is wrapped so an error here can never
# interrupt or slow down the live PREDICT scan / PAPER trading.
SHADOW_4H_ENABLED = True
SHADOW_4H_THROTTLE_SECONDS = 60.0
SHADOW_4H_THRESHOLDS = (("would_enter_00", 0.00), ("would_enter_01", 0.01),
                        ("would_enter_03", 0.03), ("would_enter_05", 0.05))
_shadow_4h_last = {}        # (slug, side) -> epoch of last shadow write
_shadow_4h_crossed = set()  # (slug, side) that already logged their first stressed_edge >= 0.00


def ensure_4h_shadow_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS poly_4h_shadow_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        coin TEXT NOT NULL,
        market_slug TEXT NOT NULL,
        condition_id TEXT,
        token_id TEXT,
        side TEXT NOT NULL,
        end_ts REAL NOT NULL,
        time_left_s REAL NOT NULL,
        best_bid REAL, best_ask REAL, spread REAL, maker_price REAL,
        model_prob REAL, raw_edge REAL, stressed_edge REAL,
        clob_pressure REAL, clob_veto INTEGER NOT NULL DEFAULT 0, clob_veto_reason TEXT,
        intel_pressure REAL, intel_veto INTEGER NOT NULL DEFAULT 0, intel_veto_reason TEXT,
        cooldown_active INTEGER NOT NULL DEFAULT 0,
        would_enter_00 INTEGER NOT NULL DEFAULT 0,
        would_enter_01 INTEGER NOT NULL DEFAULT 0,
        would_enter_03 INTEGER NOT NULL DEFAULT 0,
        would_enter_05 INTEGER NOT NULL DEFAULT 0,
        spot_price REAL, open_price REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_poly_4h_shadow_slug_created"
                 " ON poly_4h_shadow_log (market_slug, created_at)")


def _shadow_4h_intel(coin, side):
    """(intel_pressure, veto, reason) using the same Intel check as live entries (fails open)."""
    if intel is None:
        return None, 0, None
    try:
        ci = intel.get_coin_intel(coin)
    except Exception:
        return None, 0, None
    p = _f(ci.get("pressure")) if isinstance(ci, dict) else None
    try:
        why, _n = intel.poly_intel_check(side, ci)
    except Exception:
        why = None
    return p, (1 if why else 0), why


def shadow_4h_log(conn, res, now=None):
    """GB-62: write shadow rows for 4H sides in the 73c-78c band with > 1920s left.
    Returns the number of rows written. Never raises."""
    written = 0
    try:
        if not SHADOW_4H_ENABLED or conn is None or not isinstance(res, dict):
            return 0
        src = res.get("_shadow_4h") or []
        if not src:
            return 0
        now = now or time.time()
        rows = []
        cd_cache = {}
        for m in src:
            try:
                if str(m.get("timeframe") or "").lower() != "4h":
                    continue
                rec = m.get("rec") or {}
                end_ts = _f(m.get("end_ts"))
                if end_ts is None:
                    continue
                t_left = end_ts - now
                if not (t_left > MIN_T_LEFT["4h"]):
                    continue
                slug = m.get("slug")
                coin = m.get("coin")
                for side in ("UP", "DOWN"):
                    sd = (rec.get("sides") or {}).get(side) or {}
                    mpx = _f(sd.get("entry"))
                    if mpx is None or price_band_gate(mpx, "4h") is not None:
                        continue
                    key = (slug, side)
                    fair = _f(sd.get("fair"))
                    raw = se = None
                    bb_, ba_ = _f(sd.get("bid")), _f(sd.get("ask"))
                    spr = round(ba_ - bb_, 6) if bb_ is not None and ba_ is not None else None
                    if fair is not None:
                        ev = evaluate_edge(fair, mpx, spr, m.get("fee_rate") or 0.0, bb_)
                        raw, se = ev["edge"], ev["stressed_edge"]
                    last = _shadow_4h_last.get(key)
                    due = last is None or now - last >= SHADOW_4H_THROTTLE_SECONDS
                    first_cross = se is not None and se >= 0.0 and key not in _shadow_4h_crossed
                    if not due and not first_cross:
                        continue
                    cp = rec.get("clob_pressure") if rec.get("clob_valid") else None
                    cv = clob_pressure_veto(side, cp, bool(rec.get("clob_valid")))
                    ip, iv, ir = _shadow_4h_intel(coin, side)
                    if coin not in cd_cache:
                        try:
                            cd_cache[coin] = coin_loss_cooldown(conn, coin) > 0
                        except Exception:
                            cd_cache[coin] = False
                    cd = 1 if cd_cache[coin] else 0
                    ok = se is not None and not cv and not iv and not cd
                    flags = [1 if (ok and se >= th - 1e-12) else 0 for _n, th in SHADOW_4H_THRESHOLDS]
                    rows.append((db.ts(), coin, slug, m.get("condition_id"),
                                 m.get("up_token") if side == "UP" else m.get("down_token"), side,
                                 end_ts, round(t_left, 1), bb_, ba_,
                                 spr, mpx, fair,
                                 round(raw, 6) if raw is not None else None,
                                 round(se, 6) if se is not None else None,
                                 cp, 1 if cv else 0, cv, ip, iv, ir, cd, *flags,
                                 _f(rec.get("s_now")), _f(rec.get("s_open")), key, first_cross))
            except Exception:
                continue
        if not rows:
            return 0
        ensure_4h_shadow_table(conn)
        for r in rows:
            key, first_cross = r[-2], r[-1]
            conn.execute(
                "INSERT INTO poly_4h_shadow_log (created_at, coin, market_slug, condition_id, token_id, side,"
                " end_ts, time_left_s, best_bid, best_ask, spread, maker_price, model_prob, raw_edge, stressed_edge,"
                " clob_pressure, clob_veto, clob_veto_reason, intel_pressure, intel_veto, intel_veto_reason,"
                " cooldown_active, would_enter_00, would_enter_01, would_enter_03, would_enter_05, spot_price,"
                " open_price) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", r[:-2])
            _shadow_4h_last[key] = now
            if first_cross:
                _shadow_4h_crossed.add(key)
            written += 1
        if len(_shadow_4h_last) > 2000:  # bound memory: drop keys idle for > 1 day
            for k in [k for k, t in _shadow_4h_last.items() if now - t > 86400.0]:
                _shadow_4h_last.pop(k, None)
                _shadow_4h_crossed.discard(k)
    except Exception:
        pass
    return written


# ------------------------------------------------------------------ scan
def scan(now=None):
    now = now or time.time()
    t0 = time.time()
    markets, missing = discover(now)
    spots = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for coin, sp in zip(COINS, ex.map(lambda c: spot(c, now), COINS)):
            spots[coin] = sp
    toks = []
    for m in markets:
        toks += [m["up_token"], m["down_token"]]
    with ThreadPoolExecutor(max_workers=8) as ex:
        books = dict(zip(toks, ex.map(fetch_clob_book, toks)))
    rows, candidates = [], []
    passed = priced = 0
    intel_recs = []
    shadow_4h = []  # GB-62: read-only copies of 4H market data for the silent shadow log
    for m in markets:
        try:  # GB-32: Polymarket Intel from the books already fetched (no extra API calls)
            irec = _poly_market_intel(m, books.get(m["up_token"]), books.get(m["down_token"]),
                                      spots.get(m["coin"]), now)
            intel_recs.append(irec)
            try:  # GB-62 shadow only (no orders, no live effect)
                if m.get("timeframe") == "4h":
                    shadow_4h.append({"coin": m["coin"], "timeframe": m["timeframe"], "slug": m["slug"],
                                      "condition_id": m.get("condition_id"), "up_token": m.get("up_token"),
                                      "down_token": m.get("down_token"), "end_ts": m["end_ts"],
                                      "fee_rate": m.get("fee_rate"), "rec": irec})
            except Exception:
                pass
            _LAST_CLOB[_clob_key(m["coin"], m["timeframe"])] = {"pressure": irec["clob_pressure"],
                                                      "valid": bool(irec["clob_valid"]), "ts": now}
        except Exception:
            pass
        t_left = m["end_ts"] - now
        sp = spots.get(m["coin"])
        base = {"coin": m["coin"], "timeframe": m["timeframe"], "slug": m["slug"], "question": m["question"],
                "condition_id": m["condition_id"], "start_ts": m["start_ts"], "end_ts": m["end_ts"],
                "seconds_left": t_left, "fee_rate": m["fee_rate"], "volume": m["volume"],
                "liquidity": m["liquidity"], "s_open": None, "s_now": None, "delta_pct": None,
                "p_up": None, "outcome": None, "token_id": None, "best_bid": None, "best_ask": None,
                "mid": None, "spread": None, "up_mid": None, "depth_usd": None, "maker_px": None,
                "p_est": None, "edge": None, "stressed_edge": None, "weight": 0.0}
        tg = time_gate(m["timeframe"], t_left)
        if not m["active"] or not m["accepting"]:
            base.update(status="FILTERED", reason="market not accepting orders")
            rows.append(base)
            continue
        if sp is None or now - sp["fetched"] > MAX_SPOT_AGE_SECONDS:
            base.update(status="FILTERED", reason="spot price unavailable/stale")
            rows.append(base)
            continue
        s_open = window_open(sp, m["start_ts"])
        s_now = sp["px"]
        base.update(s_open=s_open, s_now=s_now, spot_source=sp["source"])
        if s_open and s_now:
            base["delta_pct"] = (s_now / s_open - 1.0) * 100.0
            base["p_up"] = fair_p_up(s_now, s_open, sp.get("sigma"), t_left, sp.get("momentum") or 0.0)
        up_st, _ = book_stats(books.get(m["up_token"]), now)
        base["up_mid"] = up_st["mid"] if up_st else None
        if tg:
            base.update(status="FILTERED", reason=tg)
            rows.append(base)
            continue
        if base["p_up"] is None:
            base.update(status="FILTERED", reason="window open price not available yet")
            rows.append(base)
            continue
        best, reasons, any_quality = None, [], False
        for side, tok in (("Up", m["up_token"]), ("Down", m["down_token"])):
            st, why = book_stats(books.get(tok), now)
            if st is None:
                reasons.append("%s: %s" % (side, why))
                continue
            priced += 1
            q = quality_gate(st)
            if q:
                reasons.append("%s: %s" % (side, q))
                continue
            any_quality = True
            mpx = maker_price(st)
            bg = price_band_gate(mpx, m["timeframe"])
            if bg:
                reasons.append("%s: %s" % (side, bg))
                continue
            p_est = base["p_up"] if side == "Up" else 1.0 - base["p_up"]
            ev = evaluate_edge(p_est, mpx, st["spread"], m["fee_rate"], st["best_bid"])
            w = quarter_kelly_weight(p_est, mpx, ev["stressed_edge"], m["timeframe"])
            cand = dict(base, outcome=side, token_id=tok, **{k: st[k] for k in
                        ("best_bid", "best_ask", "mid", "spread", "depth_usd", "tick")})
            cand.update(maker_px=mpx, p_est=p_est, edge=ev["edge"], stressed_edge=ev["stressed_edge"], weight=w)
            if best is None or cand["stressed_edge"] > best["stressed_edge"]:
                best = cand
        if any_quality:
            passed += 1
        if best is None:
            base.update(status="FILTERED", reason="; ".join(reasons) or "no usable book")
        elif best["weight"] > 0:
            best.update(status="EDGE", reason="maker @ %.3f: stressed edge %+.3f >= %.2f, quarter-Kelly w %.4f"
                        % (best["maker_px"], best["stressed_edge"], poly_edge_bar(m["timeframe"]), best["weight"]))
            candidates.append(best)
            base = best
        else:
            best.update(status="NO_EDGE", reason="maker @ %.3f: edge %+.3f, stressed edge %+.3f < %.2f -> skip%s"
                        % (best["maker_px"], best["edge"], best["stressed_edge"], poly_edge_bar(m["timeframe"]),
                           ("; " + "; ".join(reasons)) if reasons else ""))
            base = best
        rows.append(base)
    candidates.sort(key=lambda c: -c["stressed_edge"])
    return {"rows": rows, "candidates": candidates, "fetched": len(markets), "missing": missing,
            "passed": passed, "priced": priced, "latency_s": time.time() - t0, "scanned_epoch": now,
            "_intel_ctx": {"markets": intel_recs, "missing": missing},
            "_shadow_4h": shadow_4h}


# ------------------------------------------------------------------ GB-38 guarded LIVE hook
def is_poly_live_armed(conn):
    """GB-38: True only when Polymarket LIVE execution is fully armed. Always False while
    PAPER_ONLY is True (the default safety lock) or if any poly_live_exec guard fails."""
    if PAPER_ONLY:
        return False
    try:
        import poly_live_exec
        return bool(poly_live_exec.is_armed(conn, check_geo=False))
    except Exception:
        return False


def poly_activity_mode(conn):
    """Mode label for scanner activity. Never raises."""
    if PAPER_ONLY:
        return "PAPER"
    try:
        import poly_live_exec
        rt = poly_live_exec.runtime_poly_state(conn)
        if rt is not None:
            return "LIVE" if rt["poly_mode"] == "LIVE" and not poly_live_exec.hard_lock_blockers() else "PAPER"
        return "LIVE" if poly_live_exec.is_armed(conn, check_geo=False) else "PAPER"
    except Exception:
        return "PAPER"


def _poly_live_entry_hook(conn, c, size, order_row_id=None):
    if getattr(_parallel_paper, "on", False):
        return None
    return _poly_live_entry_hook_inner(conn, c, size, order_row_id)


def _poly_live_entry_hook_inner(conn, c, size, order_row_id=None):
    """GB-38: mirror a PAPER maker entry as a real post-only CLOB order ONLY when armed.
    No-op (returns None, no network) while PAPER_ONLY is True.
    GB-89: persists the exchange order id into prediction_poly_orders.live_order_id."""
    if not is_poly_live_armed(conn):
        return None
    if db.is_entries_paused(conn, "LIVE"):
        return None
    try:
        import poly_live_exec
        r = poly_live_exec.place_maker_limit_buy(conn, c["token_id"], c["maker_px"], size, dry_run=False)
        if _is_crossed_post_only(r):
            db.event(conn, "POLY_LIVE_ORDER_BLOCKED", "Polymarket rejected initial post-only BUY: order crosses book")
            r = _retry_crossed_live_buy(conn, c, size, order_row_id, r)
        if not r.get("ok"):
            db.event(conn, "POLY_LIVE_ORDER_BLOCKED", str(r.get("error"))[:300])
        live_id = _extract_live_order_id(r)
        is_dry = isinstance(r, dict) and bool(r.get("dry_run"))
        if is_dry:
            live_id = None
        if live_id and order_row_id is not None:
            try:
                conn.execute("UPDATE prediction_poly_orders SET live_order_id=? WHERE id=?",
                             (str(live_id), int(order_row_id)))
            except Exception as e:
                db.event(conn, "POLY_LIVE_ORDER_ID_SAVE_ERROR", type(e).__name__)
        # GB-90: persist LIVE on the submitted order, including when no exchange id came back,
        # and record the size actually sent (live sizing may scale the order down).
        if (isinstance(r, dict) and not is_dry and order_row_id is not None
                and (live_id or r.get("ok"))):
            try:
                cols = [c[1] for c in conn.execute("PRAGMA table_info(prediction_poly_orders)").fetchall()]
                if "mode" not in cols:
                    conn.execute("ALTER TABLE prediction_poly_orders ADD COLUMN mode TEXT")
                conn.execute("UPDATE prediction_poly_orders SET mode='LIVE' WHERE id=?", (int(order_row_id),))
                payload = r.get("payload")
                if r.get("ok") and isinstance(payload, dict):
                    actual = _f(payload.get("size_usd"))
                    if actual is not None and actual > 0 and actual < float(size) - 1e-9:
                        conn.execute("UPDATE prediction_poly_orders SET size_usd=? WHERE id=?",
                                     (actual, int(order_row_id)))
            except Exception as e:
                db.event(conn, "POLY_LIVE_ORDER_MODE_SAVE_ERROR", type(e).__name__)
        # GB-91: if the user switched Polymarket to PAPER while this order was in flight,
        # cancel the newly accepted resting order immediately.
        if live_id:
            try:
                rt = poly_live_exec.runtime_poly_state(conn)
                st = db.state(conn)
                if ((rt is not None and rt["poly_mode"] != "LIVE") or (st is not None and st["kill_switch"])
                        or db.is_entries_paused(conn, "LIVE")):
                    poly_live_exec.cancel_resting_live_orders(conn, "Polymarket LIVE stopped during order submission")
            except Exception as e:
                db.event(conn, "POLY_LIVE_CANCEL_ERROR", type(e).__name__)
        if isinstance(r, dict):
            r["live_order_id"] = live_id
        if isinstance(r, dict) and not is_dry and order_row_id is not None and r.get("retry") == "FAK" and r.get("fill"):
            try:
                conn.execute("UPDATE prediction_poly_orders SET mode='LIVE' WHERE id=?", (int(order_row_id),))
                o = conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (int(order_row_id),)).fetchone()
                _book_fak_fill(conn, order_row_id, r["fill"])
            except Exception as e:
                # The fill remains persisted in retry_data; manage_orders books it without resending.
                db.event(conn, "POLY_LIVE_FILL_CHECK_ERROR", "FAK order #%d booking deferred: %s" % (
                    int(order_row_id), type(e).__name__))
        return r
    except Exception as e:
        db.event(conn, "POLY_LIVE_ORDER_ERROR", type(e).__name__)
        return None


def _is_crossed_post_only(r):
    if not isinstance(r, dict) or r.get("ok") or r.get("dry_run"):
        return False
    if _extract_live_order_id(r):
        return False
    texts = [r.get("error")]
    resp = r.get("response")
    if isinstance(resp, dict):
        texts.extend([resp.get("errorMsg"), resp.get("error")])
    text = " ".join(str(x) for x in texts if isinstance(x, (str, dict))).lower()
    return "invalid post-only order" in text and "order crosses book" in text


def _save_retry_data(conn, oid, data):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(prediction_poly_orders)")}
    if "retry_data" not in cols:
        conn.execute("ALTER TABLE prediction_poly_orders ADD COLUMN retry_data TEXT")
    conn.execute("UPDATE prediction_poly_orders SET retry_data=? WHERE id=?",
                 (json.dumps(data), int(oid)))


def _retry_data(o):
    if o is None or "retry_data" not in o.keys() or not o["retry_data"]:
        return None
    try:
        d = json.loads(o["retry_data"])
        return d if isinstance(d, dict) else None
    except (TypeError, ValueError):
        return None


def _fak_response_fill(resp, limit_px, fee_rate):
    """BUY response: maker gives collateral (makingAmount), takes outcome shares (takingAmount)."""
    if not isinstance(resp, dict):
        return None
    cost = _f(resp.get("makingAmount", resp.get("making_amount")))
    shares = _f(resp.get("takingAmount", resp.get("taking_amount")))
    if cost is None or shares is None or cost <= 0 or shares <= 0:
        return None
    px = cost / shares
    if not (0 < px <= float(limit_px) + 0.0001):
        return None
    fee = None
    fee_source = "market fee schedule"
    for k in ("fee", "feeAmount", "fee_usd"):
        v = _f(resp.get(k))
        if v is not None and v >= 0:
            fee = v
            fee_source = "exchange response"
            break
    if fee is None:
        fee = shares * taker_fee_per_share(fee_rate, px)
    return {"shares": shares, "price": px, "cost": cost, "fee": fee, "fee_source": fee_source}


def _retry_crossed_live_buy(conn, c, size, order_row_id, first):
    """GB-98e: exactly one retry, only after an explicit post-only crossed-book rejection."""
    import poly_live_exec
    sym = pos_symbol(c["coin"], c["timeframe"], c["outcome"])

    def skip(why):
        msg = "LIVE post-only BUY crossed book; retry skipped: %s" % why
        db.event(conn, "POLY_LIVE_RETRY", "%s %s" % (sym, msg))
        return {"ok": False, "dry_run": False, "error": msg, "retry": "skipped"}

    if getattr(_parallel_paper, "on", False):
        return skip("PAPER ledger")
    if order_row_id is not None:
        row = conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (int(order_row_id),)).fetchone()
        if row is None or _retry_data(row) is not None:
            return skip("one retry already used")
    now = time.time()
    end = _f(c.get("end_ts"))
    tg = time_gate(c["timeframe"], end - now if end is not None else None)
    if tg:
        return skip(tg)
    if db.is_entries_paused(conn, "LIVE"):
        return skip("LIVE entries paused")
    st_desk = db.state(conn)
    if st_desk is None or st_desk["kill_switch"]:
        return skip("kill switch ON or desk state unavailable")

    book = fetch_clob_book(c["token_id"])  # one fresh read
    st, why = book_stats(book, time.time())
    if st is None:
        return skip(why or "order book unavailable")
    original = float(c["maker_px"])
    ask, bid = float(st["best_ask"]), float(st["best_bid"])
    tf = c["timeframe"]
    rate = _f(c.get("fee_rate"))
    if rate is None:
        rate = DEFAULT_FEE_RATE
    p_est = float(c["p_est"])

    ev = evaluate_edge(p_est, ask, st["spread"], rate, bid)
    taker = taker_fee_per_share(rate, ask)
    taker_edge = ev["stressed_edge"] - taker
    reasons = []
    kind = None
    retry_px = None
    if ask <= original + 1e-9:
        band = price_band_gate(ask, tf)
        if band:
            reasons.append("FAK: " + band)
        elif taker_edge + 1e-12 < poly_edge_bar(tf):
            reasons.append("FAK @ %.4f stressed edge after taker fee %.4f is %+.4f < %.2f"
                           % (ask, taker, taker_edge, poly_edge_bar(tf)))
        else:
            # Keep the original limit as the ceiling only if every price up to it also passes.
            retry_px = ask
            lim_ev = evaluate_edge(p_est, original, st["spread"], rate, bid)
            lim_edge = lim_ev["stressed_edge"] - taker_fee_per_share(rate, original)
            if not price_band_gate(original, tf) and lim_edge + 1e-12 >= poly_edge_bar(tf):
                retry_px = original
            kind = "FAK"
    else:
        reasons.append("FAK: best ask %.4f > original limit %.4f" % (ask, original))

    if kind is None:
        tick = float(st.get("tick") or c.get("tick") or 0.01)
        maker = round(bid + tick, 4)
        mb = price_band_gate(maker, tf)
        me = evaluate_edge(p_est, maker, st["spread"], rate, bid)["stressed_edge"]
        if maker < ask - 1e-9 and not mb and me + 1e-12 >= poly_edge_bar(tf):
            kind = "POST_ONLY"
            retry_px = maker
        else:
            if maker >= ask - 1e-9:
                why2 = "crosses or meets best ask %.4f" % ask
            elif mb:
                why2 = mb
            else:
                why2 = "stressed edge %+.4f < %.2f" % (me, poly_edge_bar(tf))
            reasons.append("post-only @ %.4f: %s" % (maker, why2))
            return skip("; ".join(reasons))

    retry_size = float(size)
    first_payload = first.get("payload") if isinstance(first, dict) else None
    if isinstance(first_payload, dict):
        prev = _f(first_payload.get("size_usd"))
        if prev is not None and prev > 0:
            retry_size = min(retry_size, prev)

    data = {"kind": kind, "original": original, "retry_px": retry_px}
    if order_row_id is not None:
        _save_retry_data(conn, order_row_id, data)  # persist before sending: never send a second retry
    db.event(conn, "POLY_LIVE_RETRY", "%s post-only @ %.4f crossed book -> one %s retry @ %.4f (bid %.4f / ask %.4f)"
             % (sym, original, kind, retry_px, bid, ask))
    try:
        if kind == "FAK":
            r = poly_live_exec.place_maker_limit_buy(
                conn, c["token_id"], retry_px, retry_size, dry_run=False,
                order_type="FAK", post_only=False, taker_fee_rate=rate)
        else:
            r = poly_live_exec.place_maker_limit_buy(
                conn, c["token_id"], retry_px, retry_size, dry_run=False,
                order_type="GTC", post_only=True)
    except Exception as e:
        r = {"ok": False, "error": "retry submission error: %s" % type(e).__name__}
    r = dict(r or {})
    r["retry"] = kind
    resp = r.get("response") if isinstance(r.get("response"), dict) else {}
    oid = _extract_live_order_id(r)

    if kind == "FAK":
        fill = _fak_response_fill(resp, min(original, retry_px), rate)
        status = str(resp.get("status") or "").lower()
        if fill is not None:
            data["fill"] = fill
            r["ok"] = True
            r["fill"] = fill
        elif not r.get("ok"):
            pass
        elif not oid and status in ("unmatched", "canceled", "cancelled", "killed", ""):
            r["ok"] = False
            r["error"] = "FAK retry filled no shares"
        if order_row_id is not None:
            _save_retry_data(conn, order_row_id, data)

    if order_row_id is not None and (r.get("ok") or oid):
        updates = {"limit_px": retry_px,
                   "edge": p_est - retry_px,
                   "stressed_edge": (evaluate_edge(p_est, retry_px, st["spread"], rate, bid)["stressed_edge"]
                                     - (taker_fee_per_share(rate, retry_px) if kind == "FAK" else 0.0))}
        conn.execute("UPDATE prediction_poly_orders SET limit_px=?,edge=?,stressed_edge=?,note=? WHERE id=?",
                     (updates["limit_px"], updates["edge"], updates["stressed_edge"],
                      "LIVE one-time %s retry BUY" % kind, int(order_row_id)))
    if not r.get("ok") and not oid:
        err = r.get("error") or resp.get("errorMsg") or resp.get("error") or "rejected"
        r["error"] = "LIVE %s retry failed; no further retry: %s" % (kind, err)
    db.event(conn, "POLY_LIVE_RETRY_RESULT", "%s %s @ %.4f -> ok=%s%s" % (
        sym, kind, retry_px, bool(r.get("ok")),
        (" filled %.4f sh @ %.4f fee $%.4f" % (r["fill"]["shares"], r["fill"]["price"], r["fill"]["fee"]))
        if r.get("fill") else (" error=%s" % str(r.get("error"))[:200] if r.get("error") else "")))
    return r


def _book_fak_fill(conn, order_row_id, fill, now=None):
    now = time.time() if now is None else now
    conn.execute("UPDATE prediction_poly_orders SET size_usd=?,limit_px=? WHERE id=? AND status='PENDING'",
                 (float(fill["cost"]), float(fill["price"]), int(order_row_id)))
    fresh = conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (int(order_row_id),)).fetchone()
    if fresh is None or fresh["status"] != "PENDING":
        return None
    pid = _fill_order(conn, fresh, now, actual_fill=fill)
    db.event(conn, "POLY_LIVE_FILL", "order #%d -> position #%d, FAK %.4f shares @ %.4f, fee $%.4f (%s)" % (
        int(order_row_id), pid, float(fill["shares"]), float(fill["price"]), float(fill["fee"]),
        fill.get("fee_source") or "unknown"))
    return pid


def _extract_live_order_id(r):
    """GB-89: pull the exchange order id from a place_maker_limit_buy result."""
    if not isinstance(r, dict):
        return None
    for k in ("order_id", "orderID", "id"):
        v = r.get(k)
        if v:
            return str(v)
    resp = r.get("response")
    if isinstance(resp, dict):
        for k in ("orderID", "order_id", "id"):
            v = resp.get(k)
            if v:
                return str(v)
    return None


def _poly_live_cancel_hook(conn, o):
    """GB-38: cancel the matching real CLOB order when a resting order is cancelled, ONLY when armed.
    No-op while PAPER_ONLY is True."""
    # GB-89: cancels only need the Polymarket locks released (not the budget, not Perps mode),
    # and only fire for orders that actually have a stored exchange live_order_id.
    if PAPER_ONLY:
        return None
    try:
        import poly_live_exec
        oid = o["live_order_id"] if "live_order_id" in o.keys() else None
        if not oid:
            return None
        env_on = poly_live_exec._load_env().get("POLYMARKET_LIVE_ENABLED") == "1"
        if not env_on:
            return None
        return poly_live_exec.cancel_order(conn, oid, dry_run=False)
    except Exception as e:
        db.event(conn, "POLY_LIVE_CANCEL_ERROR", type(e).__name__)
    return None


# ------------------------------------------------------------------ GB-69: Polymarket -> 3-loss pause
# desk.py exit_position() updates desk_state.consecutive_losses / pause_until for PERPS/MEMES closes,
# but Polymarket closes go through prediction.close_paper() (PREDICT thread) or the dashboard's
# GB-63 manual PAPER settle, neither of which touches the streak. GB-69 mirrors desk.py's exact
# convention here, in prediction_poly.py only (risk.py is read, never modified):
#   pnl < 0  -> streak + 1; if streak >= risk.CONSECUTIVE_LOSSES_PAUSE: pause_until = now + LOSS_PAUSE_MINUTES,
#               streak reset to 0 (desk.py resets it), event LOSS_PAUSE
#   pnl >= 0 -> streak = 0 (pause_until left alone, exactly like desk.py)
# Closes are picked up from the positions table (any close path), in closed_at order, exactly once
# (tracked in poly_loss_streak_seen). Positions already closed before GB-69 was installed are marked
# as seen at install time and never replayed.
LOSS_STREAK_SEEN_TABLE = "poly_loss_streak_seen"


def ensure_loss_streak_table(conn):
    existed = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                           (LOSS_STREAK_SEEN_TABLE,)).fetchone() is not None
    conn.execute("CREATE TABLE IF NOT EXISTS %s (position_id INTEGER PRIMARY KEY, closed_at TEXT,"
                 " pnl_usd REAL, applied_at TEXT, note TEXT)" % LOSS_STREAK_SEEN_TABLE)
    if not existed:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("INSERT OR IGNORE INTO %s (position_id, closed_at, pnl_usd, applied_at, note)"
                         " SELECT id, closed_at, pnl_usd, ?, 'pre-GB-69 (not replayed)' FROM positions"
                         " WHERE status='CLOSED' AND sleeve=? AND symbol LIKE 'poly-%%'" % LOSS_STREAK_SEEN_TABLE,
                         (db.ts(), SLEEVE))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        db.event(conn, "POLY_LOSS_STREAK_INIT",
                 "GB-69: Polymarket closes now count toward the %d-loss pause; earlier closes marked as seen"
                 % risk.CONSECUTIVE_LOSSES_PAUSE)


def _apply_loss_streak(conn, realized):
    """Same arithmetic as desk.py exit_position(). Caller holds the write lock. Returns pause string or None."""
    st = db.state(conn)
    if realized < 0:
        cl = int(st["consecutive_losses"] or 0) + 1
        pause = None
        if cl >= risk.CONSECUTIVE_LOSSES_PAUSE:
            pause = (db.now_local() + timedelta(minutes=risk.LOSS_PAUSE_MINUTES)).strftime("%Y-%m-%d %H:%M:%S UTC-6")
            cl = 0
        conn.execute("UPDATE desk_state SET consecutive_losses=?, pause_until=COALESCE(?, pause_until) WHERE id=1",
                     (cl, pause))
        return pause
    conn.execute("UPDATE desk_state SET consecutive_losses=0 WHERE id=1")
    return None


def sync_loss_streak(conn):
    """GB-69: apply every newly CLOSED Polymarket position to the shared loss streak, once, in close order."""
    ensure_loss_streak_table(conn)
    applied = []
    rows = conn.execute(
        "SELECT p.id, p.symbol, p.pnl_usd, p.closed_at FROM positions p"
        " WHERE p.status='CLOSED' AND p.sleeve=? AND p.symbol LIKE 'poly-%%'"
        " AND p.id NOT IN (SELECT position_id FROM %s)"
        " ORDER BY p.closed_at, p.id" % LOSS_STREAK_SEEN_TABLE, (SLEEVE,)).fetchall()
    for r in rows:
        if not is_poly_symbol(r["symbol"]):
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute("INSERT OR IGNORE INTO %s (position_id, closed_at, pnl_usd, applied_at, note)"
                               " VALUES (?,?,?,?, 'counted')" % LOSS_STREAK_SEEN_TABLE,
                               (r["id"], r["closed_at"], r["pnl_usd"], db.ts()))
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                continue
            realized = float(r["pnl_usd"] or 0.0)
            mr = conn.execute("SELECT * FROM positions WHERE id=?", (r["id"],)).fetchone()
            live_close = mr is not None and _mode_of(mr) == "LIVE"
            pause = db.apply_live_loss(conn, realized) if live_close else _apply_loss_streak(conn, realized)
            if pause and live_close:
                db.event(conn, "LIVE_LOSS_PAUSE", "LIVE Polymarket #%d -> LIVE entries paused until %s" % (r["id"], pause))
            elif pause:
                db.event(conn, "LOSS_PAUSE",
                         "GB-69: %d losses in a row (last: Polymarket #%d %s, pnl %.2f USD) -> new entries paused"
                         " for %d min until %s" % (risk.CONSECUTIVE_LOSSES_PAUSE, r["id"], r["symbol"], realized,
                                                  risk.LOSS_PAUSE_MINUTES, pause))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        applied.append(r["id"])
    return applied


def loss_pause_block(conn, now=None):
    """GB-69: 'Loss streak pause active (X min left)' while desk_state.pause_until is in the future, else None."""
    st = db.state(conn)
    pu_s = st["pause_until"] if st else None
    if _poly_guard_mode(conn) == "LIVE":
        pu_s = db.live_loss_state(conn)["pause_until"]
    if not pu_s:
        return None
    try:
        pu = datetime.strptime(str(pu_s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
    except Exception:
        return None
    left = (pu - (now or db.now_local())).total_seconds()
    if left <= 0:
        return None
    return "Loss streak pause active (%d min left, until %s)" % (max(1, math.ceil(left / 60.0)), pu_s)


# ------------------------------------------------------------------ positions / orders
def open_poly(conn):
    return [p for p in conn.execute("SELECT * FROM positions WHERE status='OPEN' AND sleeve=?", (SLEEVE,)).fetchall()
            if is_poly_symbol(p["symbol"])]


def pending_orders(conn):
    return conn.execute("SELECT * FROM prediction_poly_orders WHERE status='PENDING' ORDER BY id").fetchall()


def close_legacy_hip4(conn):
    """Close any OPEN HIP-4 ('#<encoding>' coin) or older retired Polymarket PREDICTION rows
    at their last recorded price, so the switch starts clean."""
    closed = []
    for pos in conn.execute("SELECT * FROM positions WHERE status='OPEN' AND sleeve=?", (SLEEVE,)).fetchall():
        if is_poly_symbol(pos["symbol"]):
            continue
        px = pos["last_price"] or pos["entry_price"]
        prediction.close_paper(conn, pos, px,
                               "HIP-4 / old prediction sleeve retired (switched to Polymarket 15m/1h/4h): closed at last recorded price",
                               0.0)
        closed.append(pos["id"])
    return closed


def _expiry_dir_key(end_ts, direction):
    """GB-68: normalized (int end_ts, 'UP'|'DOWN') key, or None if unusable."""
    try:
        e = int(float(end_ts))
    except (TypeError, ValueError):
        return None
    d = str(direction or "").strip().upper()
    if d not in ("UP", "DOWN"):
        return None
    return (e, d)


def expiry_direction_counts(conn):
    """GB-68: {(int end_ts, direction): count} over OPEN Polymarket positions and PENDING maker orders."""
    counts = {}
    rows = []
    mode = _poly_guard_mode(conn)
    try:
        rows += [r for r in conn.execute(
            "SELECT m.end_ts AS end_ts, m.direction AS direction, p.mode AS mode FROM positions p"
            " JOIN prediction_poly_positions m ON m.position_id = p.id"
            " WHERE p.status='OPEN' AND p.sleeve=?", (SLEEVE,)).fetchall() if _mode_of(r) == mode]
    except Exception:
        pass
    try:
        rows += [r for r in conn.execute("SELECT * FROM prediction_poly_orders WHERE status='PENDING'").fetchall()
                 if _poly_fill_mode(r) == mode]
    except Exception:
        pass
    for r in rows:
        k = _expiry_dir_key(r["end_ts"], r["direction"])
        if k is not None:
            counts[k] = counts.get(k, 0) + 1
    return counts


def _fmt_window_end(end_ts):
    try:
        return datetime.fromtimestamp(float(end_ts), db.TZ).strftime("%Y-%m-%d %H:%M CST")
    except Exception:
        return str(end_ts)


def place_maker_orders(conn, res, block=None):
    """GB-98c: while Polymarket is LIVE, run the same candidates through an independent PAPER ledger."""
    if _poly_guard_mode(conn) != "LIVE":
        return _place_maker_orders(conn, res, block)
    prev = getattr(db.decision_context, "mode", None)
    try:
        db.decision_context.mode = "LIVE"
        placed, notes = _place_maker_orders(conn, res, block)
        db.decision_context.mode = "PAPER"
        try:
            with _paper_ledger_scope():
                paper_block = prediction.entry_block(conn)
                if block and not _ledger_specific_block(block):
                    paper_block = paper_block or block
                p2, n2 = _place_maker_orders(conn, res, paper_block)
                placed += p2
                notes = list(notes) + ["[PAPER] " + n for n in n2]
        except Exception as e:
            db.event(conn, "PAPER_POLY_ERROR", type(e).__name__)
        return placed, notes
    finally:
        db.decision_context.mode = prev


def _ledger_specific_block(block):
    b = str(block or "")
    return b.startswith("paused after losses until") or b in ("PAPER entries paused (/stop)",)


def _place_maker_orders(conn, res, block=None):
    placed = 0
    notes = []
    eq = db.state(conn)["equity_usd"] or 0.0
    # GB-68: evaluate best stressed edge first (scan() already sorts; re-sort defensively, stable on ties)
    cands = sorted(res["candidates"], key=lambda c: -(c.get("stressed_edge") or 0.0))
    exp_counts = expiry_direction_counts(conn) if MAX_PER_EXPIRY_DIRECTION > 0 else {}
    for c in cands:
        sym = pos_symbol(c["coin"], c["timeframe"], c["outcome"])
        ps = db.pause_state(conn)
        if ps["live_paused"] or ps["paper_paused"]:
            active_poly_mode = "LIVE" if (not getattr(_parallel_paper, "on", False) and is_poly_live_armed(conn)) else "PAPER"
            if active_poly_mode == "PAPER" and ps["paper_paused"]:
                _log_skip_throttled(conn, "pause:" + sym, sym, "Polymarket SKIP: PAPER entries paused")
                continue
            if active_poly_mode == "LIVE" and ps["live_paused"] and ps["paper_paused"]:
                _log_skip_throttled(conn, "pause:" + sym, sym, "Polymarket SKIP: entries paused")
                continue
        # GB-69: shared 3-loss pause (set by Perps/MEMES closes in desk.py or Polymarket closes here).
        lp = loss_pause_block(conn)
        if lp:
            _log_skip_throttled(conn, "losspause:" + sym, sym, "Polymarket SKIP: " + lp)
            continue
        if block:
            db.decide(conn, SLEEVE, sym, "SKIP", "Polymarket edge found but " + block)
            continue
        guard_mode = _poly_guard_mode(conn)
        opens = [p for p in open_poly(conn) if _mode_of(p) == guard_mode]
        pend = [o for o in pending_orders(conn) if _poly_fill_mode(o) == guard_mode]
        if len(opens) + len(pend) >= MAX_OPEN_POLY:
            notes.append("max open/pending %d reached" % MAX_OPEN_POLY)
            continue
        if any(p["entry_mint_sig"] == c["condition_id"] for p in opens) or \
                any(o["condition_id"] == c["condition_id"] for o in pend):
            continue
        exposure = sum((p["size_usd"] or 0) for p in opens) + sum((o["size_usd"] or 0) for o in pend)
        bg = price_band_gate(c.get("maker_px"), c.get("timeframe"))
        if bg:
            _log_skip_throttled(conn, "band:" + sym, sym, "Polymarket " + bg)
            continue
        cd = coin_loss_cooldown(conn, c["coin"])
        if cd > 0:
            _log_skip_throttled(conn, "cd:" + c["coin"], sym,
                                "Polymarket 1h loss cooldown on %s (%dm left)" % (c["coin"], max(1, math.ceil(cd / 60.0))))
            continue
        ib, inote = intel_gate(c["coin"], c["outcome"])
        if ib:
            _log_skip_throttled(conn, "intel:" + sym, sym, "Polymarket SKIP: " + ib)
            continue
        cpv, cnote = clob_gate(c)
        if cpv:
            _log_skip_throttled(conn, "clob:" + sym, sym, "Polymarket SKIP: " + cpv)
            continue
        # GB-65: Fundamentals entry guard (Macro blackout + live News shock).
        # Pauses NEW Polymarket entries only; open bets & Hold-to-Expiry settlement untouched.
        if fundamentals is not None:
            try:
                _fg = fundamentals.check_entry_guard(c["coin"])
            except Exception:
                _fg = {"blocked": False}
            if _fg and _fg.get("blocked"):
                _log_skip_throttled(conn, "fund:" + sym, sym,
                                    "Polymarket SKIP: Fundamentals %s guard: %s" % (
                                        _fg.get("kind") or "EVENT", _fg.get("reason") or "active"))
                continue
        size = bet_size(eq, c["weight"], exposure)
        # GB-85: Polymarket binary-outcome drift throttle. Defensive sizing multiplier only
        # (0.25 <= poly_mult <= 1.0); never touches risk.py, stops, cooldowns or the kill switch.
        # Falls back to 1.0x on any error. State transitions are logged by poly_drift_guard
        # itself (POLY_DRIFT_GUARD events).
        poly_mult = 1.0
        try:
            import poly_drift_guard
            poly_mult, _poly_dg_info = poly_drift_guard.sync_and_multiplier(conn, mode=guard_mode)
            poly_mult = poly_drift_guard.clamp_multiplier(poly_mult)
        except Exception:
            poly_mult = 1.0
        if not (0.25 <= poly_mult <= 1.0):
            poly_mult = 1.0
        unscaled_size = size  # GB-89: pre-drift size
        size = size * poly_mult
        # GB-89: drift-guard floor. At WARNING/SEVERE a scaled bet must not fall below the
        # executable minimum ($5 desk minimum and Polymarket's 5-share minimum), otherwise the
        # order is skipped and the guard can never log recovery wins. Never exceeds unscaled size
        # (which already respects the remaining exposure cap).
        if poly_mult < 1.0 and unscaled_size >= MIN_TRADE_USD and size < unscaled_size:
            try:
                _px = float(c.get("maker_px") or 0.0)
            except Exception:
                _px = 0.0
            min_exec_usd = max(MIN_TRADE_USD, round(5.05 * _px, 2)) if _px > 0 else MIN_TRADE_USD
            size = min(unscaled_size, max(size, min_exec_usd))
        if size < MIN_TRADE_USD:
            db.decide(conn, SLEEVE, sym, "SKIP", "size $%.2f < min $%.0f" % (size, MIN_TRADE_USD))
            continue
        recent = conn.execute("SELECT closed_at FROM positions WHERE sleeve=? AND symbol=? AND status='CLOSED'"
                              " AND (CASE WHEN UPPER(TRIM(COALESCE(mode,'PAPER')))='LIVE' THEN 'LIVE' ELSE 'PAPER' END)=?"
                              " ORDER BY id DESC LIMIT 1", (SLEEVE, sym, guard_mode)).fetchone()
        if recent and recent["closed_at"]:
            try:
                ct = datetime.strptime(recent["closed_at"][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
                if (db.now_local() - ct).total_seconds() < REENTRY_COOLDOWN_SECONDS:
                    continue
            except Exception:
                pass
        # GB-68: same-expiry / same-direction cap (checked last so a candidate blocked by another gate
        # never uses up the slot; orders placed earlier in this scan are counted too).
        ekey = _expiry_dir_key(c.get("end_ts"), c.get("outcome"))
        if MAX_PER_EXPIRY_DIRECTION > 0 and ekey is not None and exp_counts.get(ekey, 0) >= MAX_PER_EXPIRY_DIRECTION:
            n_have = exp_counts.get(ekey, 0)
            db.decide(conn, SLEEVE, sym, "SKIP",
                      "Polymarket same-expiry cap: already %d %s bet%s for window ending %s"
                      " (max %d per expiry+direction; stressed edge %+.3f)"
                      % (n_have, ekey[1], "" if n_have == 1 else "s", _fmt_window_end(c.get("end_ts")),
                         MAX_PER_EXPIRY_DIRECTION, c.get("stressed_edge") or 0.0))
            continue
        _ins_cur = conn.execute(
            "INSERT INTO prediction_poly_orders (created_at, created_epoch, slug, coin, timeframe, direction, question,"
            " token_id, condition_id, start_ts, end_ts, s_open, s_entry, limit_px, size_usd, p_est, edge, stressed_edge,"
            " fee_rate, tick, status, status_epoch, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING', ?, ?)",
            (db.ts(), time.time(), c["slug"], c["coin"], c["timeframe"], c["outcome"], c["question"], c["token_id"],
             c["condition_id"], c["start_ts"], c["end_ts"], c["s_open"], c["s_now"], c["maker_px"], size, c["p_est"],
             c["edge"], c["stressed_edge"], c["fee_rate"], c.get("tick"), time.time(), "resting maker BUY"))
        _decision_live = (not getattr(_parallel_paper, "on", False)
                          and getattr(db.decision_context, "mode", None) == "LIVE")
        _decision_text = (
                  "PAPER maker limit BUY posted @ %.3f (best bid %.3f / ask %.3f), $%.2f, 0%% maker fee | p_est %.3f,"
                  " edge %+.3f, stressed %+.3f | %s" % (c["maker_px"], c["best_bid"], c["best_ask"], size, c["p_est"],
                                                        c["edge"], c["stressed_edge"], (c["question"] or "")[:100])
                  + ((" | " + inote) if inote else "") + ((" | " + cnote) if cnote else ""))
        if not _decision_live:
            db.decide(conn, SLEEVE, sym, "ORDER", _decision_text)
        placed += 1
        if ekey is not None:
            exp_counts[ekey] = exp_counts.get(ekey, 0) + 1
        _live_res = _poly_live_entry_hook(conn, c, size, _ins_cur.lastrowid)  # GB-38: no-op while PAPER_ONLY
        if (not getattr(_parallel_paper, "on", False)
                and getattr(db.decision_context, "mode", None) == "LIVE"):
            # PAPER evaluates every candidate itself below; a failed LIVE order must not
            # become a PAPER order governed by LIVE ledger limits.
            _stored_live = conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?",
                                        (_ins_cur.lastrowid,)).fetchone()
            if _stored_live is not None and _stored_live["status"] == "PENDING" and _poly_fill_mode(_stored_live) != "LIVE":
                _ocols = {r[1] for r in conn.execute("PRAGMA table_info(prediction_poly_orders)")}
                if "mode" not in _ocols:
                    conn.execute("ALTER TABLE prediction_poly_orders ADD COLUMN mode TEXT")
                conn.execute("UPDATE prediction_poly_orders SET status='CANCELED', mode='LIVE', status_epoch=?, note=?"
                             " WHERE id=? AND status='PENDING'",
                             (time.time(), "[LIVE] not submitted to Polymarket; PAPER evaluated separately",
                              _ins_cur.lastrowid))
                placed -= 1
                db.decide(conn, SLEEVE, sym, "SKIP", "Polymarket live entry not submitted: "
                          + str((_live_res or {}).get("error") if isinstance(_live_res, dict) and _live_res.get("error")
                                else "LIVE unavailable or paused"))
        if db.is_entries_paused(conn, "PAPER"):
            _stored = conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (_ins_cur.lastrowid,)).fetchone()
            if _stored is not None and _stored["status"] == "PENDING" and _poly_fill_mode(_stored) == "PAPER":
                conn.execute("UPDATE prediction_poly_orders SET status='EXPIRED', status_epoch=?, note='PAPER entries paused'"
                             " WHERE id=? AND status='PENDING'", (time.time(), _ins_cur.lastrowid))
                placed -= 1
        if isinstance(_live_res, dict) and not _live_res.get("dry_run") and _live_res.get("ok"):
            _lp = _live_res.get("payload") or {}
            _actual_px = _f(_lp.get("price")) or c["maker_px"]
            if _live_res.get("retry") == "FAK":
                _fill = _live_res.get("fill")
                if _fill:
                    _outcome = ("[LIVE] Polymarket FAK retry BUY filled %.4f shares @ %.4f, $%.2f, fee $%.4f | %s"
                                % (_fill["shares"], _fill["price"], _fill["cost"], _fill["fee"],
                                   (c["question"] or "")[:100]))
                else:
                    _outcome = ("[LIVE] Polymarket FAK retry BUY submitted @ %.4f max, $%.2f; awaiting exchange fill | %s"
                                % (_actual_px, _f(_lp.get("size_usd")) or size, (c["question"] or "")[:100]))
            else:
                _outcome = ("[LIVE] Polymarket maker limit BUY%s posted @ %.3f, $%.2f | %s"
                            % (" retry" if _live_res.get("retry") else "", _actual_px,
                               _f(_lp.get("size_usd")) or size, (c["question"] or "")[:100]))
            db.decide(conn, SLEEVE, sym, "ORDER", _outcome)
        elif _decision_live:
            _row = conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (_ins_cur.lastrowid,)).fetchone()
            if (_row is not None and _row["status"] == "PENDING" and _poly_fill_mode(_row) == "LIVE"
                    and not (isinstance(_live_res, dict) and _live_res.get("dry_run"))):
                db.decide(conn, SLEEVE, sym, "ORDER",
                          "[LIVE] Polymarket BUY submitted @ %.3f; awaiting exchange confirmation | %s"
                          % (float(_row["limit_px"]), (c["question"] or "")[:100]))
    return placed, notes


def _poly_fill_mode(order):
    # GB-90: LIVE only for an order actually placed on Polymarket. The stored order decides,
    # so a live order remains LIVE even if the desk was switched back to PAPER before filling.
    keys = order.keys()
    live_id = order["live_order_id"] if "live_order_id" in keys else None
    mode = order["mode"] if "mode" in keys else None
    if (live_id is not None and str(live_id).strip()) or str(mode or "").strip().upper() == "LIVE":
        return "LIVE"
    return "PAPER"


def _fill_order(conn, o, now, actual_fill=None):
    entry = o["limit_px"]
    size = o["size_usd"]
    shares = size / entry
    fee = fee_for("maker_entry", o["fee_rate"], entry, shares)
    sym = pos_symbol(o["coin"], o["timeframe"], o["direction"])
    tp = tp_price_for(entry)
    stop = entry * (1.0 + STOP_LOSS_PCT)
    ts_ = db.ts()
    conn.execute("BEGIN IMMEDIATE")
    try:
        stored = conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (o["id"],)).fetchone()
        pos_mode = _poly_fill_mode(stored) if stored is not None else "PAPER"
        if pos_mode != "LIVE":
            pos_mode = _poly_fill_mode(o)
        if pos_mode == "LIVE" and stored is not None and stored["size_usd"] is not None:
            size = stored["size_usd"]
            shares = size / entry
            fee = fee_for("maker_entry", o["fee_rate"], entry, shares)
        cur = conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, pnl_usd,"
            " qty, mint, margin_usd, stop_placed_at, filled_at, tier_hit, peak_price, fees_usd, mode, alarm_seen_at,"
            " last_price, remaining_frac, realized_usd, entry_mint_sig)"
            " VALUES (?,?,?,'LONG',?,?,?,'OPEN',0,?,?,?,?,?,0,?,?,?,?,?,1.0,?,?)",
            (ts_, SLEEVE, sym, entry, stop, size, shares, o["token_id"], size, ts_, ts_, entry, fee, pos_mode,
             now, entry, 0.0, o["condition_id"]))
        pid = cur.lastrowid
        if actual_fill is not None:
            shares = float(actual_fill["shares"])
            size = float(actual_fill["cost"])
            entry = float(actual_fill["price"])
            fee = float(actual_fill["fee"])
            conn.execute("UPDATE positions SET entry_price=?,stop_price=?,size_usd=?,qty=?,margin_usd=?,"
                         "peak_price=?,last_price=?,fees_usd=?,pnl_usd=?,realized_usd=? WHERE id=?",
                         (entry, entry * (1.0 + STOP_LOSS_PCT), size, shares, size, entry, entry, fee, -fee, -fee, pid))
        note = ("%s PREDICTION maker buy %s | %s | Polymarket token %s | maker limit %.3f | shares %.2f | maker fee 0"
                % (pos_mode, o["direction"], (o["question"] or "")[:160], o["token_id"], entry, shares))
        if actual_fill is not None:
            note = ("%s PREDICTION taker FAK buy %s | %s | Polymarket token %s | shares %.4f @ %.4f | taker fee $%.4f (%s)"
                    % (pos_mode, o["direction"], (o["question"] or "")[:160], o["token_id"], shares, entry, fee,
                       actual_fill.get("fee_source") or "unknown"))
        conn.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd,"
                     " slippage_pct, mode, note) VALUES (?,?,?,?, 'BUY', 'LIMIT_FILL', ?,?,?,0, ?, ?)",
                     (ts_, pid, SLEEVE, sym, entry, size, fee, pos_mode, note))
        conn.execute("INSERT INTO prediction_poly_positions (position_id, slug, coin, timeframe, direction, token_id,"
                     " condition_id, start_ts, end_ts, s_open, s_entry, p_est, fee_rate, tp_price, created_at)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (pid, o["slug"], o["coin"], o["timeframe"], o["direction"], o["token_id"], o["condition_id"],
                      o["start_ts"], o["end_ts"], o["s_open"], o["s_entry"], o["p_est"], o["fee_rate"], tp, ts_))
        conn.execute("UPDATE prediction_poly_orders SET status='FILLED', status_epoch=?, note=? WHERE id=?",
                     (now, "filled -> position #%d" % pid, o["id"]))
        if fee and pos_mode != "LIVE":
            conn.execute("UPDATE desk_state SET equity_usd=equity_usd-? WHERE id=1", (fee,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    if actual_fill is not None:
        db.decide(conn, SLEEVE, sym, "TRADE", "%s taker FAK fill %s @ %.4f, %.4f shares, $%.2f, fee $%.4f | %s"
                  % (pos_mode, o["direction"], entry, shares, size, fee, (o["question"] or "")[:100]))
    else:
        db.decide(conn, SLEEVE, sym, "TRADE", "%s maker fill %s @ %.3f, $%.2f, fee $%.2f (0%% maker) | %s"
                  % (pos_mode, o["direction"], entry, size, fee, (o["question"] or "")[:100]))
    try:  # GB-79: measurement-only fill markout record (never affects the trade)
        import quant_telemetry
        quant_telemetry.record_fill_markout(conn, pid, sleeve="PREDICTION", symbol=sym, fill_price=entry,
                                            token_id=o["token_id"], coin=o["coin"], timeframe=o["timeframe"])
    except Exception:
        pass
    return pid


_POLY_FILL_ERR = {}


def _poly_fill_error(conn, o, detail):
    key = int(o["id"])
    now = time.time()
    if now - _POLY_FILL_ERR.get(key, 0.0) >= 300:
        _POLY_FILL_ERR[key] = now
        db.event(conn, "POLY_LIVE_FILL_CHECK_ERROR", "order #%d: %s" % (key, str(detail)[:220]))


def _manage_live_poly_order(conn, o, now, notes, stop_reason=None):
    """GB-96: LIVE Polymarket positions come only from actual CLOB fills."""
    retry = _retry_data(o)
    if retry and retry.get("kind") == "FAK":
        import poly_live_exec
        fill = retry.get("fill")
        if fill:
            pid = _book_fak_fill(conn, o["id"], fill, now)
            if pid:
                notes.append("filled LIVE FAK order #%d" % o["id"])
            return
        oid = o["live_order_id"] if "live_order_id" in o.keys() else None
        if not oid:
            _poly_fill_error(conn, o, "LIVE FAK order has no exchange id; manual review required")
            return
        rate = _f(o["fee_rate"])
        try:
            info = poly_live_exec.live_taker_fill(oid, o["condition_id"], DEFAULT_FEE_RATE if rate is None else rate)
        except Exception as ex:
            _poly_fill_error(conn, o, poly_live_exec._safe_error(ex) if not isinstance(ex, RuntimeError) else str(ex))
            return
        if info["filled"] > 0:
            fill = {"shares": info["filled"], "price": info["price"], "cost": info["cost"],
                    "fee": info["fee"], "fee_source": info["fee_source"]}
            retry["fill"] = fill
            _save_retry_data(conn, o["id"], retry)
            pid = _book_fak_fill(conn, o["id"], fill, now)
            if pid:
                notes.append("filled LIVE FAK order #%d" % o["id"])
        elif info["terminal"]:
            conn.execute("UPDATE prediction_poly_orders SET status='EXPIRED',status_epoch=?,note=? WHERE id=? AND status='PENDING'",
                         (now, "FAK retry filled no shares", o["id"]))
            db.decide(conn, SLEEVE, pos_symbol(o["coin"], o["timeframe"], o["direction"]), "CANCEL",
                      "[LIVE] Polymarket FAK retry filled no shares; no further retry")
        return
    import poly_live_exec
    keys = o.keys()
    oid = str(o["live_order_id"]) if "live_order_id" in keys and o["live_order_id"] else None
    sym = pos_symbol(o["coin"], o["timeframe"], o["direction"])
    if not oid:
        _poly_fill_error(conn, o, "LIVE order has no exchange id; manual review required")
        notes.append("LIVE order #%d has no exchange id" % o["id"])
        return

    def read(cancelled=False):
        if cancelled:
            return poly_live_exec.live_order_fill(oid, o["condition_id"], cancelled=True)
        return poly_live_exec.live_order_fill(oid, o["condition_id"])

    def record(info):
        shares = float(info["filled"])
        px = float(info.get("price") or o["limit_px"])
        if px <= 0:
            px = float(o["limit_px"])
        conn.execute("UPDATE prediction_poly_orders SET size_usd=?, limit_px=? WHERE id=? AND status='PENDING'",
                     (shares * px, px, o["id"]))
        fresh = conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (o["id"],)).fetchone()
        if fresh is not None and fresh["status"] == "PENDING":
            pid = _fill_order(conn, fresh, now)
            db.event(conn, "POLY_LIVE_FILL", "order #%d -> position #%d, %.4f shares @ %.4f" % (
                o["id"], pid, shares, px))
            notes.append("filled LIVE order #%d" % o["id"])

    def expire(reason):
        conn.execute("UPDATE prediction_poly_orders SET status='EXPIRED', status_epoch=?, note=?"
                     " WHERE id=? AND status='PENDING'", (now, str(reason)[:200], o["id"]))
        db.decide(conn, SLEEVE, sym, "CANCEL", "[LIVE] Polymarket order cancelled: %s" % reason)

    reason = stop_reason
    stored_note = str(o["note"] or "")
    for prefix_ in ("cancel requested: ", "cancel confirmed: "):
        if not reason and stored_note.startswith(prefix_):
            reason = stored_note[len(prefix_):]
    if not reason and db.is_entries_paused(conn, "LIVE"):
        reason = "LIVE entries paused"
    if not reason:
        band = price_band_gate(o["limit_px"], o["timeframe"])
        if band:
            reason = "price band: %s" % band
        elif coin_loss_cooldown(conn, o["coin"], mode="LIVE") > 0:
            reason = "Polymarket 1h loss cooldown on %s" % o["coin"]
    if not reason:
        cpv, _ = clob_gate({"coin": o["coin"], "timeframe": o["timeframe"], "outcome": o["direction"]})
        if cpv:
            reason = "CLOB pressure guard: %s" % cpv
    if not reason:
        ib, _ = intel_gate(o["coin"], o["direction"])
        if ib:
            reason = "Intel guard: %s" % ib
    if not reason and (now - o["created_epoch"] > MAKER_ORDER_TTL_SECONDS
                       or time_gate(o["timeframe"], o["end_ts"] - now) or prediction.entry_block(conn)):
        reason = "not filled in time or entries blocked"

    try:
        info = read(cancelled=stored_note.startswith("cancel confirmed: "))
    except Exception as ex:
        info = None
        _poly_fill_error(conn, o, poly_live_exec._safe_error(ex))

    if info is not None and info["terminal"]:
        if info["filled"] > 0:
            record(info)
        else:
            expire(reason or ("exchange status %s" % info["status"]))
        return

    if not reason:
        return  # still resting; never infer a real fill from the order book

    # Cancel first, then re-read: the order may have filled between the two calls.
    cancelled = False
    try:
        cr = poly_live_exec.cancel_order(conn, oid, dry_run=False, emergency=True)
        resp = cr.get("response") if isinstance(cr, dict) else None
        rejected = isinstance(resp, dict) and isinstance(resp.get("not_canceled"), dict) and oid in resp["not_canceled"]
        cancelled = bool(isinstance(cr, dict) and cr.get("ok") and not cr.get("noop") and not rejected)
    except Exception as ex:
        _poly_fill_error(conn, o, poly_live_exec._safe_error(ex))
    try:
        after = read(cancelled=cancelled)
    except Exception as ex:
        _poly_fill_error(conn, o, poly_live_exec._safe_error(ex))
        notes.append("LIVE order #%d awaiting exchange confirmation" % o["id"])
        if cancelled:
            conn.execute("UPDATE prediction_poly_orders SET note=? WHERE id=? AND status='PENDING'",
                         ("cancel confirmed: " + str(reason)[:160], o["id"]))
        return
    if after["terminal"]:
        if after["filled"] > 0:
            record(after)
        else:
            expire(reason)
    else:
        # Do not record a partial fill while the remainder may still fill.
        notes.append("LIVE order #%d cancellation pending" % o["id"])
        _poly_fill_error(conn, o, "cancellation not confirmed; exchange status %s" % after["status"])


def manage_orders(conn, now=None):
    now = now or time.time()
    notes = []
    stop_reason = None
    # GB-91: retry cancellation of resting real orders after Polymarket was switched to PAPER
    # or the kill switch was triggered. Only applies to migrated databases.
    if not PAPER_ONLY:
        try:
            import poly_live_exec
            rt = poly_live_exec.runtime_poly_state(conn)
            st = db.state(conn)
            killed = bool(st is not None and st["kill_switch"])
            if rt is not None and (rt["poly_mode"] != "LIVE" or killed):
                stop_reason = "kill switch ON" if killed else "Polymarket switched to PAPER"
        except Exception as e:
            db.event(conn, "POLY_LIVE_CANCEL_ERROR", type(e).__name__)
    for o in pending_orders(conn):
        tf = o["timeframe"]
        t_left = o["end_ts"] - now
        sym = pos_symbol(o["coin"], o["timeframe"], o["direction"])
        order_mode = _poly_fill_mode(o)
        if order_mode == "LIVE" and not PAPER_ONLY:
            _manage_live_poly_order(conn, o, now, notes, stop_reason=stop_reason)
            continue
        if db.is_entries_paused(conn, order_mode):
            if order_mode == "LIVE":
                # Cancel the real resting entry; retain it for retry if cancellation fails.
                try:
                    import poly_live_exec
                    oid = o["live_order_id"] if "live_order_id" in o.keys() else None
                    if oid:
                        cr = poly_live_exec.cancel_order(conn, str(oid), dry_run=False, emergency=True)
                        resp = cr.get("response") if isinstance(cr, dict) else None
                        rejected = isinstance(resp, dict) and isinstance(resp.get("not_canceled"), dict) and str(oid) in resp["not_canceled"]
                        if not (cr.get("ok") and not cr.get("noop") and not rejected):
                            notes.append("LIVE order #%d cancellation pending" % o["id"])
                            continue
                    else:
                        notes.append("LIVE order #%d has no exchange id; cancellation needs review" % o["id"])
                        continue
                except Exception as e:
                    db.event(conn, "POLY_LIVE_CANCEL_ERROR", type(e).__name__)
                    continue
            conn.execute("UPDATE prediction_poly_orders SET status='EXPIRED', status_epoch=?, note=?"
                         " WHERE id=? AND status='PENDING'", (now, "%s entries paused" % order_mode, o["id"]))
            db.decide(conn, SLEEVE, sym, "CANCEL", "%s entries paused: resting entry cancelled" % order_mode)
            continue
        guard = None
        if price_band_gate(o["limit_px"], tf):
            guard = "maker limit @ %.3f %s -> cancelled (no cost)" % (o["limit_px"], price_band_gate(o["limit_px"], tf))
        elif coin_loss_cooldown(conn, o["coin"], mode=order_mode) > 0:
            guard = "maker limit @ %.3f cancelled: Polymarket 1h loss cooldown on %s (no cost)" % (o["limit_px"], o["coin"])
        if not guard:
            cpv, _cn = clob_gate({"coin": o["coin"], "timeframe": o["timeframe"], "outcome": o["direction"]})
            if cpv:
                conn.execute("UPDATE prediction_poly_orders SET status='EXPIRED', status_epoch=?,"
                             " note='cancelled by GB-32 CLOB pressure guard' WHERE id=?", (now, o["id"]))
                db.decide(conn, SLEEVE, sym, "CANCEL",
                          "maker limit @ %.3f cancelled before fill: %s (no cost)" % (o["limit_px"], cpv))
                _poly_live_cancel_hook(conn, o)  # GB-38: no-op while PAPER_ONLY
                continue
        if not guard:
            ib, _inote = intel_gate(o["coin"], o["direction"])
            if ib:
                conn.execute("UPDATE prediction_poly_orders SET status='EXPIRED', status_epoch=?,"
                             " note='cancelled by GB-27 Intel guard' WHERE id=?", (now, o["id"]))
                db.decide(conn, SLEEVE, sym, "CANCEL",
                          "maker limit @ %.3f cancelled before fill: %s (no cost)" % (o["limit_px"], ib))
                _poly_live_cancel_hook(conn, o)  # GB-38: no-op while PAPER_ONLY
                continue
        if guard:
            conn.execute("UPDATE prediction_poly_orders SET status='EXPIRED', status_epoch=?, note='cancelled by GB-24 guard' WHERE id=?",
                         (now, o["id"]))
            db.decide(conn, SLEEVE, sym, "CANCEL", guard)
            _poly_live_cancel_hook(conn, o)  # GB-38: no-op while PAPER_ONLY
            continue
        if order_mode == "PAPER":
            with _paper_ledger_scope():
                _pending_block = prediction.entry_block(conn)
        else:
            _pending_block = prediction.entry_block(conn)
        if now - o["created_epoch"] > MAKER_ORDER_TTL_SECONDS or time_gate(tf, t_left) or _pending_block:
            conn.execute("UPDATE prediction_poly_orders SET status='EXPIRED', status_epoch=?, note='not filled' WHERE id=?",
                         (now, o["id"]))
            db.decide(conn, SLEEVE, sym, "CANCEL", "maker limit @ %.3f not filled in time -> cancelled (no cost)"
                      % o["limit_px"])
            _poly_live_cancel_hook(conn, o)  # GB-38: no-op while PAPER_ONLY
            continue
        b = fetch_clob_book(o["token_id"])
        st, _ = book_stats(b, now)
        if st and st["best_ask"] <= o["limit_px"] + 1e-9:
            _fill_order(conn, o, now)
            notes.append("filled order #%d" % o["id"])
    return notes


def resolution(meta, pos):
    m = fetch_event_market(meta["slug"]) if meta and meta["slug"] else None
    if not m:
        return None
    toks = [str(t) for t in _jsonlist(m.get("clobTokenIds"))]
    prices = [_f(x) for x in _jsonlist(m.get("outcomePrices"))]
    tok = str(pos["mint"])
    if tok not in toks:
        position_ids = [str(t) for t in _jsonlist(m.get("positionIds"))]
        if tok in position_ids:
            toks = position_ids
    if tok not in toks or len(prices) != len(toks):
        return None
    px = prices[toks.index(tok)]
    if px is None:
        return None
    if m.get("closed") or px >= 0.99 or px <= 0.01:
        if px >= 0.99:
            return 1.0
        if px <= 0.01:
            return 0.0
        if m.get("closed"):
            return 1.0 if px >= 0.5 else 0.0
    return None


_LAST_POLY_SYNC = 0.0


def _fmt_epoch_local(ep):
    try:
        tz = db.now_local().tzinfo
        return datetime.datetime.fromtimestamp(float(ep), tz=tz).strftime("%Y-%m-%d %H:%M:%S UTC-6")
    except Exception:
        return db.ts()


def reconcile_live_position(conn, pos, meta=None, now=None):
    """GB-98: 1:1 check of ONE open LIVE Polymarket position against Polymarket CLOB V2.
    Returns True if position was closed externally (manual sell on polymarket.com)."""
    if str(pos["mode"] or "PAPER").upper() != "LIVE":
        return False
    tok = str(pos["mint"] or "").strip()
    if not tok:
        return False
    try:
        import poly_live_exec
        bal = poly_live_exec.conditional_token_balance(tok)
    except Exception:
        return False
    entry = float(pos["entry_price"] or 0.0)
    frac_rem = float(pos["remaining_frac"]) if pos["remaining_frac"] is not None else 1.0
    expected_sh = (float(pos["size_usd"] or 0.0) * frac_rem / entry) if entry > 0 else float(pos["qty"] or 0.0)
    if bal <= 0.01:
        # Check confirmed SELL trades on CLOB V2
        try:
            opened_ep = None
            try:
                opened_ep = datetime.datetime.strptime(
                    str(pos["opened_at"])[:19], "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=db.now_local().tzinfo).timestamp()
            except Exception:
                opened_ep = None
            fills = poly_live_exec.token_sell_fills(tok, since_epoch=opened_ep)
        except Exception:
            fills = {}
        if fills.get("shares", 0.0) > 0 and fills.get("avg_price") is not None:
            sell_px = float(fills["avg_price"])
            fee = float(fills.get("fees") or 0.0)
            tx = str(fills.get("tx_hash") or "")
            tx_short = (" (tx %s)" % tx[:14]) if tx else ""
            reason = "MANUAL_CLOSE (Polymarket web UI) -> sold %.2f @ $%.3f%s" % (
                float(fills["shares"]), sell_px, tx_short)
            prediction.close_paper(conn, pos, sell_px, reason, fee)
            if fills.get("match_time"):
                ct = _fmt_epoch_local(fills["match_time"])
                conn.execute("UPDATE positions SET closed_at=? WHERE id=?", (ct, pos["id"]))
                conn.execute("UPDATE trades SET created_at=? WHERE position_id=? AND kind='EXIT'", (ct, pos["id"]))
            try:
                db.event(conn, "POLY_LIVE_SYNC", "Detected manual close #%d %s -> sold %.2f @ $%.3f" % (
                    pos["id"], pos["symbol"], float(fills["shares"]), sell_px))
            except Exception:
                pass
            return True
    elif expected_sh > 0.1 and bal < expected_sh - 0.05:
        # Partial manual close on polymarket.com
        try:
            new_frac = max(0.0, min(frac_rem, bal / (float(pos["size_usd"]) / entry)))
            sold_frac = frac_rem - new_frac
            if sold_frac > 0.01:
                fills = poly_live_exec.token_sell_fills(tok)
                sell_px = float(fills["avg_price"]) if fills.get("avg_price") is not None else float(pos["last_price"] or entry)
                sold_cost = float(pos["size_usd"]) * sold_frac
                sold_sh = sold_cost / entry
                pnl_part = sold_sh * (sell_px - entry) - float(fills.get("fees") or 0.0)
                new_realized = float(pos["realized_usd"] or 0.0) + pnl_part
                conn.execute("UPDATE positions SET remaining_frac=?, realized_usd=?, last_price=? WHERE id=?",
                             (new_frac, new_realized, sell_px, pos["id"]))
                conn.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd, mode, note)"
                             " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                             (db.ts(), pos["id"], "PREDICTION", pos["symbol"], "SELL", "EXIT",
                              sell_px, sold_sh * sell_px, float(fills.get("fees") or 0.0), "LIVE",
                              "MANUAL_PARTIAL_CLOSE (Polymarket web UI) -> %.2f sh @ $%.3f" % (sold_sh, sell_px)))
                db.event(conn, "POLY_LIVE_SYNC", "Detected partial manual close #%d %s: remaining %.2f sh" % (
                    pos["id"], pos["symbol"], bal))
        except Exception:
            pass
    return False


def manage_positions(conn, now=None):
    global _LAST_POLY_SYNC
    now = now or time.time()
    notes = []
    do_sync = (now - _LAST_POLY_SYNC) >= 10.0
    if do_sync:
        _LAST_POLY_SYNC = now
    for pos in open_poly(conn):
        meta = conn.execute("SELECT * FROM prediction_poly_positions WHERE position_id=?", (pos["id"],)).fetchone()
        end_ts = meta["end_ts"] if meta else None
        shares = pos["size_usd"] / pos["entry_price"]
        # GB-98: always check 1:1 exchange state for LIVE positions on sync cadence OR before settling
        if str(pos["mode"] or "PAPER").upper() == "LIVE" and (do_sync or (end_ts is not None and now >= end_ts)):
            if reconcile_live_position(conn, pos, meta=meta, now=now):
                notes.append("manual-closed #%d" % pos["id"])
                continue
        if end_ts is not None and now >= end_ts:
            res = resolution(meta, pos)
            src = "Polymarket resolution"
            if res is None and now - end_ts >= SETTLE_FALLBACK_AFTER_SECONDS:
                sp = spot(meta["coin"], now, max_age=30.0)
                fc = close_at(sp, end_ts)
                if fc is not None and meta["s_open"]:
                    up = fc >= meta["s_open"]
                    res = 1.0 if (up == (meta["direction"] == "Up")) else 0.0
                    src = "fallback 1m close %.6g vs open %.6g" % (fc, meta["s_open"])
            if res is None:
                notes.append("#%d awaiting resolution" % pos["id"])
                continue
            prediction.close_paper(conn, pos, res, "Polymarket window settled -> $%.2f (%s), fee 0" % (res, src),
                                   fee_for("settle", 0, res, shares))
            notes.append("settled #%d" % pos["id"])
            continue
        b = fetch_clob_book(pos["mint"]) if pos["mint"] else None
        if not b or not b["bids"]:
            notes.append("#%d no live bid" % pos["id"])
            continue
        bid = b["bids"][0][0]
        conn.execute("UPDATE positions SET last_price=?, alarm_seen_at=? WHERE id=? AND status='OPEN'",
                     (bid, now, pos["id"]))
        if HOLD_TO_EXPIRY:
            continue  # GB-37: Pure Hold-to-Expiry - no routine early TP / SL; settle at expiry above
        entry = pos["entry_price"]
        tp = meta["tp_price"] if meta and meta["tp_price"] else tp_price_for(entry)
        tp = min(tp, TP_PRICE_CAP)
        rate = meta["fee_rate"] if meta and meta["fee_rate"] is not None else DEFAULT_FEE_RATE
        if bid >= tp:
            px = min(0.999, tp)
            prediction.close_paper(conn, pos, px, "take profit (maker limit): bid %.3f >= TP %.3f, entry %.3f, maker fee 0"
                                   % (bid, tp, entry), fee_for("maker_tp", rate, px, shares))
        elif bid <= pos["stop_price"] or bid / entry - 1.0 <= STOP_LOSS_PCT:
            fee = fee_for("taker_stop", rate, bid, shares)
            prediction.close_paper(conn, pos, bid, "stop loss (taker market sell): bid %.3f = %+.1f%% vs entry %.3f,"
                                   " taker fee $%.4f" % (bid, (bid / entry - 1.0) * 100, entry, fee), fee)
    try:  # GB-69: count Polymarket closes (any path) toward the shared 3-loss pause
        sync_loss_streak(conn)
    except Exception:
        pass  # GB-69 bookkeeping must never break position management
    return notes


def save_snapshot(conn, res, placed, pending, block=None, note=None):
    prediction.ensure_tables(conn)
    ts_, ep = db.ts(), time.time()
    rows = sorted(res["rows"], key=lambda r: (TF_ORDER.get(r["timeframe"], 9), r["coin"]))[:SNAPSHOT_ROWS]
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM prediction_markets")
        for i, r in enumerate(rows, 1):
            end_iso = datetime.fromtimestamp(r["end_ts"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            reason = r.get("reason") or ""
            if r.get("seconds_left") is not None:
                reason = "%.0fs left | " % max(0.0, r["seconds_left"]) + reason
            conn.execute(
                "INSERT INTO prediction_markets (rank, scanned_at, scanned_epoch, market_id, condition_id, question,"
                " slug, outcome, token_id, best_bid, best_ask, mid, spread, yes_price, no_price, volume_24h, liquidity,"
                " end_date, p_est, edge, stressed_edge, weight, status, reason)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (i, ts_, ep, r.get("coin", "") + "-" + r.get("timeframe", ""), r.get("condition_id"), r.get("question"),
                 r.get("slug"), r.get("outcome") or ("Up" if (r.get("p_up") or 0.5) >= 0.5 else "Down"),
                 r.get("token_id"), r.get("best_bid"), r.get("best_ask"), r.get("mid"), r.get("spread"),
                 r.get("up_mid"), (1.0 - r["up_mid"]) if r.get("up_mid") is not None else None,
                 r.get("volume"), r.get("depth_usd") if r.get("depth_usd") is not None else r.get("liquidity"),
                 end_iso, r.get("p_est") if r.get("p_est") is not None else r.get("p_up"), r.get("edge"),
                 r.get("stressed_edge"), r.get("weight"), r["status"], reason))
        conn.execute("INSERT OR REPLACE INTO prediction_scan (id, scanned_at, scanned_epoch, fetched, prefiltered,"
                     " books_checked, passed, candidates, opened, note) VALUES (1,?,?,?,?,?,?,?,?,?)",
                     (ts_, ep, res["fetched"], res["fetched"], res["priced"], res["passed"],
                      len(res["candidates"]), placed, note))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


class PolyEngine:
    def __init__(self):
        self.last_scan = 0.0
        self.last_manage = 0.0
        self.last_summary = 0.0
        self.scan_detail = "starting (Polymarket 15m/1h/4h crypto)"

    def setup(self, conn):
        ensure_tables(conn)
        try:  # GB-62: silent 4H shadow log table (never blocks startup)
            ensure_4h_shadow_table(conn)
        except Exception:
            pass
        closed = close_legacy_hip4(conn)
        if closed:
            db.event(conn, "PREDICT_SWITCH", "closed legacy prediction positions %s at last price" % closed)
        try:  # GB-69: create the seen-table (marks already-closed Polymarket positions as seen)
            ensure_loss_streak_table(conn)
        except Exception:
            pass  # never blocks startup

    def step(self, conn):
        now = time.time()
        try:  # GB-69: Polymarket closes -> shared consecutive_losses / pause_until (desk.py convention)
            sync_loss_streak(conn)
        except Exception:
            pass  # GB-69 bookkeeping must never break the PREDICT loop
        if now - self.last_manage >= MANAGE_SECONDS:
            self.last_manage = now
            manage_orders(conn, now)
            manage_positions(conn, now)
        if now - self.last_scan >= SCAN_SECONDS:
            self.last_scan = now
            res = scan(now)
            try:  # GB-62: silent 4H shadow log (never places orders, never raises)
                shadow_4h_log(conn, res, now)
            except Exception:
                pass
            block = prediction.entry_block(conn)
            placed, notes = place_maker_orders(conn, res, block)
            pend = len(pending_orders(conn))
            titles = [r.get("question") for r in res["rows"] if r.get("question")]
            summary = ("Polymarket 15m/1h/4h crypto: %d markets scanned, %d passed quality, %d edges, %d maker orders"
                       " posted, %d pending%s%s" % (res["fetched"], res["passed"], len(res["candidates"]), placed, pend,
                                                   (" | " + block) if block else "",
                                                   (" | missing: %d" % len(res["missing"])) if res["missing"] else ""))
            if now - self.last_summary >= SUMMARY_DECISION_SECONDS or placed:
                self.last_summary = now
                best = max((r for r in res["rows"] if r.get("stressed_edge") is not None),
                           key=lambda r: r["stressed_edge"], default=None)
                activity = poly_activity_mode(conn)
                db.decide(conn, SLEEVE, "SCAN", "SCAN", ("[LIVE] " if activity == "LIVE" else "") + summary + (
                    (" | best: %s [%s] stressed %+.3f" % ((best.get("question") or "")[:60], best.get("outcome"),
                                                         best["stressed_edge"])) if best else "")
                    + (" | " + "; ".join(titles[:12]) if titles else ""))
            try:  # GB-32: Polymarket Intel snapshot for dashboard /api/intel (no network)
                write_poly_intel(build_poly_intel(conn, res, block))
            except Exception:
                pass
            save_snapshot(conn, res, placed, pend, block,
                          note="Polymarket 15m/1h/4h · maker entries 0%% fee · scan %.1fs%s" % (
                              res["latency_s"], (" · " + block) if block else ""))
            self.scan_detail = "PAPER | Polymarket 15m/1h/4h: scanned %d, passed %d, edges %d (%.1fs)" % (
                res["fetched"], res["passed"], len(res["candidates"]), res["latency_s"])
        n = len(open_poly(conn))
        detail = self.scan_detail
        if poly_activity_mode(conn) == "LIVE":
            detail = "LIVE" + detail[len("PAPER"):] if detail.startswith("PAPER") else detail
        return "%s | %d open" % (detail, n)
