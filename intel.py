"""GB-27 live market Intel engine (read-only public data, no keys, no orders).

Feeds (all free public endpoints, short timeouts, each isolated on failure):
  * Hyperliquid POST /info  metaAndAssetCtxs  -> mark, oracle, OI, 24h volume, funding
  * Hyperliquid POST /info  l2Book            -> depth bands, weighted imbalance, walls
  * Hyperliquid POST /info  recentTrades      -> taker buy/sell flow
  * Hyperliquid POST /info  candleSnapshot    -> expected move + BTC intraday momentum
  * Coinbase    GET  /products/{COIN}-USD/ticker -> Coinbase spot premium (listed coins only)
  * alternative.me GET /fng/?limit=1          -> daily Crypto Fear & Greed (cached 15 min)

Nothing is invented: a value that could not be fetched is None (shown as "n/a").

Sharing: desk.py runs IntelLoop, which refreshes every ~45s and writes
intel_snapshot.json atomically. dashboard.py (/api/intel) and the agents
(get_coin_intel) only read that file / memory cache: no network calls.
"""
import copy
import json
import math
import os
import statistics
import threading
import time

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT_PATH = os.environ.get("TIMELESS_INTEL_SNAPSHOT", os.path.join(BASE, "intel_snapshot.json"))
HL_INFO = "https://api.hyperliquid.xyz/info"
COINBASE = "https://api.exchange.coinbase.com/products/%s-USD/ticker"
FNG = "https://api.alternative.me/fng/?limit=1"

COINS = ("BTC", "ETH", "SOL", "HYPE", "DOGE", "SUI", "WIF", "TAO", "XRP")
COINBASE_COINS = ("BTC", "ETH", "SOL", "DOGE", "SUI", "XRP")
BANDS = (0.25, 0.5, 1.0, 2.0)
# GB-28: the default (full precision) l2Book only returns 20 levels per side, which on liquid
# coins all sit within ~0.05% of mid, so every wider band showed the same 20 levels.
# Aggregated books (nSigFigs 4 / 3) reach further out; each band uses the finest book that
# actually reaches it on both sides. Ordered finest -> coarsest.
WIDE_BOOKS = ((4, None), (3, None))
WIDE_CACHE_SECONDS = 120.0    # GB-31: reuse a coarse book fetched < 120s ago (wide bands move slowly)
WIDE_STALE_FALLBACK_SECONDS = 240.0  # GB-31: on a failed coarse fetch, keep the last good one this long
REFRESH_SECONDS = 45.0        # GB-31: was 25s. Dashboard marks the INTEL node green while the snapshot is <= 60s old
CANDLE_REFRESH_SECONDS = 600.0  # GB-31: was 180s
# GB-31: Hyperliquid calls run one at a time with a small gap, and INTEL backs off after HTTP 429,
# so INTEL never bursts requests that could push the desk's IP over Hyperliquid's per-IP limit.
HL_PACE_SECONDS = 0.12
RATE_LIMIT_BACKOFF_SECONDS = 50.0
FNG_CACHE_SECONDS = 900.0
FRESH_MAX_AGE = 120.0
TIMEOUT = 5

WEIGHTS = {"book": 0.45, "flow": 0.30, "premium": 0.15, "funding": 0.10}
VOTE_THRESHOLD = 0.25
STRONG_THRESHOLD = 0.45

_S = requests.Session()
_S.headers.update({"User-Agent": "timeless-desk-intel/1.0", "Accept": "application/json"})

_LOCK = threading.Lock()
_STATE = {
    "meta": None, "meta_ts": 0.0,
    "oi_hist": {},          # coin -> [(ts, oi_usd)]
    "walls": {},            # coin -> {(side, px): first_seen_ts}
    "candles": {},          # coin -> {"ts":..., "15m":..., "1h":..., "4h":...}
    "trades": {},           # coin -> {tid: (time_ms, side, usd)} accumulated live taker trades
    "fng": None, "fng_ts": 0.0,
    "coins": {},            # coin -> intel dict
    "errors": {},
    "wide": {},             # (coin, nSigFigs) -> (ts, book) coarse aggregated L2 cache
}
_FILE_CACHE = {"mtime": None, "data": None, "checked": 0.0}


def _f(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except Exception:
        return None


def _clamp(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))


_PACE_LOCK = threading.Lock()
_PACE = {"last": 0.0}
_RL = {"hit": False, "count": 0, "last_ts": 0.0}   # GB-31 HTTP 429 state for the current cycle


def reset_rate_limit_state():
    """Clear the per-cycle 429 flag (called at the start of every refresh cycle; also for tests)."""
    _RL["hit"] = False


def rate_limited():
    return bool(_RL["hit"])


def _pace():
    """Space Hyperliquid requests at least HL_PACE_SECONDS apart (thread-safe)."""
    if HL_PACE_SECONDS <= 0:
        return
    with _PACE_LOCK:
        wait = _PACE["last"] + HL_PACE_SECONDS - time.time()
        if wait > 0:
            time.sleep(wait)
        _PACE["last"] = time.time()


def _post(body, timeout=TIMEOUT):
    # GB-31: once this cycle hit HTTP 429, skip the remaining Hyperliquid calls of the cycle.
    if _RL["hit"]:
        return None
    _pace()
    try:
        r = _S.post(HL_INFO, json=body, timeout=timeout)
        if r.status_code == 429:
            _RL["hit"] = True
            _RL["count"] += 1
            _RL["last_ts"] = time.time()
            return None
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def _get(url, timeout=TIMEOUT):
    try:
        r = _S.get(url, timeout=timeout)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


# ------------------------------------------------------------------ pure math
def classify(p):
    if p is None:
        return "n/a"
    if p >= 0.45:
        return "STRONG BUY"
    if p >= 0.25:
        return "BUY LEAN"
    if p <= -0.45:
        return "STRONG SELL"
    if p <= -0.25:
        return "SELL LEAN"
    return "FLAT"


def pressure_score(book=None, flow=None, premium=None, funding=None):
    """Weighted blend of available components in [-1, 1]; weights re-normalized
    over the components that are present. Returns (pressure, components_used)."""
    comps = {"book": book, "flow": flow, "premium": premium, "funding": funding}
    num = den = 0.0
    used = {}
    for k, v in comps.items():
        v = _f(v)
        if v is None:
            continue
        v = _clamp(v)
        num += WEIGHTS[k] * v
        den += WEIGHTS[k]
        used[k] = round(v, 4)
    if den <= 0:
        return None, used
    return round(_clamp(num / den), 4), used


def book_metrics(book, now=None):
    """Depth bands (USD) within +-0.25/0.5/1/2% of mid, weighted imbalance, candidate walls."""
    now = now or time.time()
    try:
        bids = [(float(x["px"]), float(x["sz"])) for x in book["levels"][0]]
        asks = [(float(x["px"]), float(x["sz"])) for x in book["levels"][1]]
    except Exception:
        return None
    if not bids or not asks:
        return None
    bb, ba = bids[0][0], asks[0][0]
    mid = (bb + ba) / 2.0
    if mid <= 0:
        return None
    bands = {}
    for b in BANDS:
        lo, hi = mid * (1 - b / 100.0), mid * (1 + b / 100.0)
        bu = sum(px * sz for px, sz in bids if px >= lo)
        au = sum(px * sz for px, sz in asks if px <= hi)
        bands["%.2f" % b] = {"bid_usd": round(bu, 2), "ask_usd": round(au, 2),
                             "ratio": round(bu / au, 3) if au > 0 else None,
                             "imbalance": round((bu - au) / (bu + au), 4) if (bu + au) > 0 else None}
    # weighted imbalance: each level weighted by exp(-dist% / 0.5), within 2%
    wb = wa = 0.0
    for px, sz in bids:
        d = (mid - px) / mid * 100.0
        if d <= 2.0:
            wb += px * sz * math.exp(-max(d, 0) / 0.5)
    for px, sz in asks:
        d = (px - mid) / mid * 100.0
        if d <= 2.0:
            wa += px * sz * math.exp(-max(d, 0) / 0.5)
    imb = (wb - wa) / (wb + wa) if (wb + wa) > 0 else None
    # walls: levels within 2% whose USD size >= 3x the median level size of both sides
    near = []
    for side, lv in (("bid", bids), ("ask", asks)):
        for px, sz in lv:
            d = abs(px - mid) / mid * 100.0
            if d <= 2.0:
                near.append((side, px, px * sz, d))
    walls = []
    if len(near) >= 4:
        med = statistics.median([x[2] for x in near])
        if med > 0:
            for side, px, usd, d in near:
                if usd >= 3.0 * med:
                    walls.append({"side": side, "px": px, "usd": round(usd, 2), "dist_pct": round(d, 3),
                                  "x_median": round(usd / med, 2)})
    walls.sort(key=lambda w: -w["usd"])
    b1 = bands["1.00"]
    return {"mid": mid, "best_bid": bb, "best_ask": ba, "bands": bands,
            "imbalance": round(imb, 4) if imb is not None else None,
            "bid_usd_1pct": b1["bid_usd"], "ask_usd_1pct": b1["ask_usd"], "ratio_1pct": b1["ratio"],
            "_walls": walls[:12], "levels_near": len(near)}



def _parse_levels(book):
    try:
        bids = [(float(x["px"]), float(x["sz"])) for x in book["levels"][0]]
        asks = [(float(x["px"]), float(x["sz"])) for x in book["levels"][1]]
    except Exception:
        return None
    if not bids or not asks:
        return None
    return bids, asks


def book_span(book, mid):
    """How far (in % of mid) the last returned level on each side sits from mid.
    Returns (bid_span_pct, ask_span_pct) or None."""
    lv = _parse_levels(book)
    if lv is None or not mid or mid <= 0:
        return None
    bids, asks = lv
    return (mid - bids[-1][0]) / mid * 100.0, (asks[-1][0] - mid) / mid * 100.0


def _depth_within(levels_pair, mid, b):
    bids, asks = levels_pair
    lo, hi = mid * (1 - b / 100.0), mid * (1 + b / 100.0)
    return (sum(px * sz for px, sz in bids if px >= lo),
            sum(px * sz for px, sz in asks if px <= hi))


def merge_wide_bands(bm, fine_book, wide_books):
    """GB-28 Book Depth Mirror: fill the +-0.25/0.5/1/2% bands from the finest book that
    reaches each band on BOTH sides.

    wide_books: list of (label, book) ordered finest -> coarsest aggregation, e.g.
    [("nSigFigs4", book4), ("nSigFigs3", book3)]. The fine (full precision) book is the
    finest source and keeps powering tight levels, weighted imbalance and Wall Watch.

    Rules (all real resting depth, nothing estimated):
      * a source "reaches" band b when its last level on each side is >= b% from mid
        (or it returned fewer than 20 levels, i.e. the whole book);
      * the band uses the finest source that reaches it; if none reaches, the source
        with the widest coverage on its weaker side is used and marked partial;
      * a band is never smaller than the fine book's depth inside it, and never
        smaller than the previous (narrower) band -> monotonic bands.
    Adds bm["band_sources"], bm["band_partial"], bm["fine_bands"], bm["book_spans"].
    """
    if not bm:
        return bm
    mid = bm["mid"]
    fine = _parse_levels(fine_book)
    if fine is None:
        return bm
    sources = [("fine", fine_book, fine)]
    for label, wb in wide_books or []:
        lv = _parse_levels(wb) if isinstance(wb, dict) else None
        if lv is not None:
            sources.append((label, wb, lv))
    spans = {}
    for label, wb, lv in sources:
        bs, as_ = book_span(wb, mid)
        full = len(lv[0]) < 20 and len(lv[1]) < 20
        spans[label] = {"bid_pct": round(bs, 3), "ask_pct": round(as_, 3), "complete": full}

    def reaches(label, b):
        sp = spans[label]
        return sp["complete"] or (sp["bid_pct"] >= b - 1e-9 and sp["ask_pct"] >= b - 1e-9)

    bm["fine_bands"] = json.loads(json.dumps(bm["bands"]))
    out, used, partial = {}, {}, {}
    prev_b = prev_a = 0.0
    fine_b = fine_a = 0.0
    for b in BANDS:
        key = "%.2f" % b
        pick = None
        for label, wb, lv in sources:
            if reaches(label, b):
                pick = (label, lv)
                break
        is_partial = False
        if pick is None:
            label, wb, lv = max(sources, key=lambda s_: min(spans[s_[0]]["bid_pct"], spans[s_[0]]["ask_pct"]))
            pick = (label, lv)
            is_partial = True
        bu, au = _depth_within(pick[1], mid, b)
        fb, fa = _depth_within(fine, mid, b)
        fine_b, fine_a = max(fine_b, fb), max(fine_a, fa)
        bu, au = max(bu, fine_b, prev_b), max(au, fine_a, prev_a)
        prev_b, prev_a = bu, au
        out[key] = {"bid_usd": round(bu, 2), "ask_usd": round(au, 2),
                    "ratio": round(bu / au, 3) if au > 0 else None,
                    "imbalance": round((bu - au) / (bu + au), 4) if (bu + au) > 0 else None}
        used[key] = pick[0]
        partial[key] = is_partial
    bm["bands"] = out
    bm["band_sources"] = used
    bm["band_partial"] = partial
    bm["book_spans"] = spans
    b1 = out["1.00"]
    bm["bid_usd_1pct"], bm["ask_usd_1pct"], bm["ratio_1pct"] = b1["bid_usd"], b1["ask_usd"], b1["ratio"]
    return bm


def fetch_wide_books(coin, now=None):
    """Fetch the aggregated L2 books (nSigFigs 4 and 3) one at a time, with a cache.
    Returns [(label, book_or_None), ...] finest -> coarsest. Never raises."""
    now = now or time.time()
    out = [None] * len(WIDE_BOOKS)
    todo = []
    for i, (ns, mant) in enumerate(WIDE_BOOKS):
        hit = _STATE["wide"].get((coin, ns))
        if hit and now - hit[0] < WIDE_CACHE_SECONDS and isinstance(hit[1], dict):
            out[i] = hit[1]
        else:
            todo.append((i, ns, mant))

    def one(item):
        i, ns, mant = item
        body = {"type": "l2Book", "coin": coin, "nSigFigs": ns}
        if mant:
            body["mantissa"] = mant
        return i, ns, _post(body)

    for item in todo:
        try:
            i, ns, d = one(item)
        except Exception:
            i, ns, d = item[0], item[1], None
        if isinstance(d, dict):
            out[i] = d
            _STATE["wide"][(coin, ns)] = (time.time(), d)
        else:
            hit = _STATE["wide"].get((coin, ns))
            # a recent previous coarse book is better than none
            if hit and time.time() - hit[0] < WIDE_STALE_FALLBACK_SECONDS:
                out[i] = hit[1]
    return [("nSigFigs%d" % ns, out[i]) for i, (ns, _) in enumerate(WIDE_BOOKS)]

def track_walls(coin, walls, now, store=None):
    """Keep first_seen_ts per (coin, side, price) so each wall shows standing_sec."""
    store = _STATE["walls"] if store is None else store
    prev = store.get(coin, {})
    cur = {}
    out = []
    for w in walls or []:
        key = (w["side"], "%.10g" % w["px"])
        first = prev.get(key, now)
        cur[key] = first
        out.append(dict(w, first_seen_ts=first, standing_sec=int(max(0, now - first))))
    store[coin] = cur
    return out


def flow_metrics(trades):
    if not isinstance(trades, list) or not trades:
        return None
    buy = sell = 0.0
    ts = []
    for t in trades:
        try:
            usd = float(t["px"]) * float(t["sz"])
        except Exception:
            continue
        if t.get("side") == "B":
            buy += usd
        elif t.get("side") == "A":
            sell += usd
        if t.get("time"):
            ts.append(int(t["time"]))
    tot = buy + sell
    if tot <= 0:
        return None
    return {"buy_usd": round(buy, 2), "sell_usd": round(sell, 2), "delta_usd": round(buy - sell, 2),
            "buy_ratio": round(buy / tot, 4), "imbalance": round((buy - sell) / tot, 4),
            "trades": len(trades), "window_sec": int((max(ts) - min(ts)) / 1000) if len(ts) >= 2 else None}


TRADE_WINDOW_MS = 15 * 60 * 1000   # accumulate live taker trades over a rolling 15 min


def accumulate_trades(coin, trades, store=None):
    """Hyperliquid recentTrades only returns the latest ~10 prints, so keep every
    new live print (deduped by tid) for a rolling 15 min window. Returns the list
    of accumulated prints, or None if nothing is available."""
    store = _STATE["trades"] if store is None else store
    buf = store.setdefault(coin, {})
    if isinstance(trades, list):
        for t in trades:
            try:
                tid = t.get("tid") or (t.get("hash"), t.get("time"), t.get("px"), t.get("sz"))
                buf[tid] = (int(t["time"]), t.get("side"), float(t["px"]) * float(t["sz"]))
            except Exception:
                continue
    if not buf:
        return None
    newest = max(v[0] for v in buf.values())
    for k in [k for k, v in buf.items() if newest - v[0] > TRADE_WINDOW_MS]:
        del buf[k]
    return list(buf.values())


def flow_from_buffer(buf):
    if not buf:
        return None
    buy = sum(u for _, sd, u in buf if sd == "B")
    sell = sum(u for _, sd, u in buf if sd == "A")
    tot = buy + sell
    if tot <= 0:
        return None
    ts = [t for t, _, _ in buf]
    return {"buy_usd": round(buy, 2), "sell_usd": round(sell, 2), "delta_usd": round(buy - sell, 2),
            "buy_ratio": round(buy / tot, 4), "imbalance": round((buy - sell) / tot, 4),
            "trades": len(buf), "window_sec": int((max(ts) - min(ts)) / 1000) if len(ts) >= 2 else 0,
            "source": "live recentTrades accumulated (rolling 15m)"}


def coinbase_premium(spot, mark):
    spot, mark = _f(spot), _f(mark)
    if spot is None or mark is None or mark <= 0:
        return None
    bps = (spot - mark) / mark * 10000.0
    return {"spot": spot, "hl_mark": mark, "bps": round(bps, 2), "pct": round(bps / 100.0, 4),
            "lean": round(_clamp(bps / 10.0), 4)}


def funding_lean(funding_hourly):
    """Contrarian lean: crowded longs (positive funding) lean bearish. Hourly funding
    0.00125%/h is the HL baseline (~11% APR); scale so +-50% APR ~ +-0.76."""
    f = _f(funding_hourly)
    if f is None:
        return None, None
    ann = f * 24 * 365 * 100.0
    return round(-math.tanh(ann / 50.0), 4), round(ann, 3)


def fuel_score(funding_ann, oi_chg_pct):
    parts = []
    if funding_ann is not None:
        parts.append(min(1.0, abs(funding_ann) / 50.0))
    if oi_chg_pct is not None:
        parts.append(min(1.0, abs(oi_chg_pct) / 5.0))
    if not parts:
        return 0.5
    return round(_clamp(sum(parts) / len(parts), 0.0, 1.0), 4)


def _median_range_pct(candles, n=24):
    vals = []
    for c in candles or []:
        h, l, cl = _f(c.get("h")), _f(c.get("l")), _f(c.get("c"))
        if h is None or l is None or not cl:
            continue
        vals.append((h - l) / cl * 100.0)
    vals = vals[-n:]
    return statistics.median(vals) if vals else None


def expected_move(candles_by_tf, fuel, mark):
    out = {}
    for tf in ("15m", "1h", "4h"):
        typ = _median_range_pct((candles_by_tf or {}).get(tf))
        if typ is None:
            out[tf] = None
            continue
        pct = typ * (0.75 + 0.5 * fuel)
        out[tf] = {"typical_pct": round(typ, 4), "pct": round(pct, 4),
                   "usd": round(mark * pct / 100.0, 6) if mark else None}
    return out


def btc_intraday(candles_15m):
    """Returns over the last 15m / 1h / 4h from 15m BTC candles (close vs close N bars back)."""
    cs = [c for c in (candles_15m or []) if _f(c.get("c"))]
    if len(cs) < 2:
        return None
    last = float(cs[-1]["c"])
    out = {}
    for name, back in (("15m", 1), ("1h", 4), ("4h", 16)):
        if len(cs) > back:
            prev = float(cs[-1 - back]["c"])
            out[name] = round((last / prev - 1.0) * 100.0, 4) if prev else None
        else:
            out[name] = None
    parts = [(out.get("15m"), 0.5), (out.get("1h"), 0.3), (out.get("4h"), 0.2)]
    num = sum(v * w for v, w in parts if v is not None)
    den = sum(w for v, w in parts if v is not None)
    blend = num / den if den else None
    out["blend_pct"] = round(blend, 4) if blend is not None else None
    out["shift_pts"] = round(_clamp(blend * 8.0, -15.0, 15.0), 2) if blend is not None else None
    return out


def intel_vote(ci, now=None):
    """BRAIN voter: LONG / SHORT / ABSTAIN. Abstains when missing, stale (>120s) or flat."""
    if not isinstance(ci, dict):
        return "ABSTAIN"
    now = now or time.time()
    ts = _f(ci.get("ts"))
    if ts is None or now - ts > FRESH_MAX_AGE:
        return "ABSTAIN"
    p = _f(ci.get("pressure"))
    if p is None:
        return "ABSTAIN"
    if p >= VOTE_THRESHOLD:
        return "LONG"
    if p <= -VOTE_THRESHOLD:
        return "SHORT"
    return "ABSTAIN"


def poly_intel_check(direction, ci, now=None):
    """Polymarket confirmation/veto. Returns (block_reason or None, note).
    Fails open (None, "") when Intel is missing or stale."""
    if not isinstance(ci, dict):
        return None, ""
    now = now or time.time()
    ts = _f(ci.get("ts"))
    if ts is None or now - ts > FRESH_MAX_AGE:
        return None, ""
    p = _f(ci.get("pressure"))
    if p is None:
        return None, ""
    d = (direction or "").strip().lower()
    if d == "up":
        if p <= -STRONG_THRESHOLD:
            return "Intel strong bearish pressure (%+.2f) opposes UP" % p, ""
        if p >= VOTE_THRESHOLD:
            return None, "Intel confirms UP (pressure %+.2f)" % p
    elif d == "down":
        if p >= STRONG_THRESHOLD:
            return "Intel strong bullish pressure (%+.2f) opposes DOWN" % p, ""
        if p <= -VOTE_THRESHOLD:
            return None, "Intel confirms DOWN (pressure %+.2f)" % p
    return None, "Intel neutral (pressure %+.2f)" % p


# ------------------------------------------------------------------ GB-55 Polymarket market keys
# The Polymarket CLOB pressure itself is computed per market by prediction_poly.py (ORACLE scan) and
# saved to its own Polymarket snapshot file. These constants name the 12 Polymarket Up/Down markets that
# scan covers (BTC/ETH/SOL/XRP x 15m/1h/4h) and give one normalized (COIN, tf) key so the CLOB veto
# lookup matches 4h markets the same way as 15m / 1h.
POLY_CLOB_COINS = ("BTC", "ETH", "SOL", "XRP")
POLY_CLOB_TIMEFRAMES = ("15m", "1h", "4h")
POLY_CLOB_MARKETS = tuple((c, tf) for tf in POLY_CLOB_TIMEFRAMES for c in POLY_CLOB_COINS)
_POLY_TF_ALIASES = {"15min": "15m", "15": "15m", "hourly": "1h", "1hr": "1h", "60m": "1h",
                    "4hr": "4h", "4hour": "4h", "4hours": "4h", "240m": "4h"}


def poly_clob_key(coin, tf):
    """Normalized (COIN, timeframe) key for a Polymarket Up/Down market, e.g. ('BTC', '4h')."""
    t = str(tf or "").strip().lower()
    t = _POLY_TF_ALIASES.get(t, t)
    return str(coin or "").strip().upper(), t


def poly_clob_markets():
    """The 12 (coin, tf) Polymarket markets covered by the CLOB pressure scan."""
    return list(POLY_CLOB_MARKETS)


def _usd(x):
    if x is None:
        return "n/a"
    a = abs(x)
    s = "-" if x < 0 else ""
    if a >= 1e6:
        return "%s$%.2fM" % (s, a / 1e6)
    if a >= 1e3:
        return "%s$%.1fK" % (s, a / 1e3)
    if a >= 10:
        return "%s$%.0f" % (s, a)
    if a >= 0.01 or a == 0:
        return "%s$%.2f" % (s, a)
    return "%s$%.4f" % (s, a)


def narrative(coin, c):
    b = c.get("book") or {}
    fl = c.get("flow") or {}
    p = c.get("pressure")
    ratio = b.get("ratio_1pct")
    s1 = []
    if ratio is not None:
        s1.append("resting bids within 1%% are %.2fx the asks (%s vs %s)" % (ratio, _usd(b.get("bid_usd_1pct")), _usd(b.get("ask_usd_1pct"))))
    if fl.get("delta_usd") is not None:
        s1.append("takers net %s %s across %s live trades" % ("bought" if fl["delta_usd"] >= 0 else "sold",
                  _usd(abs(fl["delta_usd"])), fl.get("trades", "?")))
    fa = c.get("funding_annual_pct")
    if fa is not None:
        crowd = "longs pay shorts" if fa > 0 else "shorts pay longs"
        s1.append("funding is %+.1f%% APR (%s)" % (fa, crowd))
    first = ("%s: " % coin) + ("; ".join(s1) if s1 else "live order-book data unavailable right now") + "."
    em = ((c.get("expected_move") or {}).get("1h") or {})
    lean = c.get("lean") or "n/a"
    if p is None:
        second = "No pressure reading yet, so there is no directional lean."
    else:
        if p >= 0.25:
            tilt = "buyers have the upper hand, so a push higher is more likely than a drop"
        elif p <= -0.25:
            tilt = "sellers have the upper hand, so a push lower is more likely than a rise"
        else:
            tilt = "neither side dominates, so price is more likely to chop than trend"
        rng = (" A typical 1h swing is about %.2f%% (%s)." % (em["pct"], _usd(em.get("usd")))) if em.get("pct") is not None else ""
        second = "Pressure %+.2f (%s): %s.%s" % (p, lean, tilt, rng)
    return first + " " + second


# ------------------------------------------------------------------ fetching
def fetch_meta():
    d = _post({"type": "metaAndAssetCtxs"})
    if not isinstance(d, list) or len(d) < 2:
        return None
    out = {}
    try:
        for u, c in zip(d[0].get("universe", []), d[1]):
            out[u["name"]] = c
    except Exception:
        return None
    return out


def fetch_candles(coin, interval, bars):
    ms = {"15m": 900000, "1h": 3600000, "4h": 14400000}[interval]
    end = int(time.time() * 1000)
    d = _post({"type": "candleSnapshot", "req": {"coin": coin, "interval": interval,
                                                 "startTime": end - ms * bars, "endTime": end}})
    return d if isinstance(d, list) else None


def fetch_coinbase(coin):
    if coin not in COINBASE_COINS:
        return None, False
    d = _get(COINBASE % coin)
    if not isinstance(d, dict):
        return None, True
    return _f(d.get("price")), True


def fetch_fng(now):
    with _LOCK:
        if _STATE["fng"] is not None and now - _STATE["fng_ts"] < FNG_CACHE_SECONDS:
            return _STATE["fng"]
    d = _get(FNG, timeout=6)
    try:
        row = d["data"][0]
        val = int(row["value"])
        fng = {"value": val, "classification": row.get("value_classification"), "timestamp": int(row.get("timestamp") or 0)}
    except Exception:
        with _LOCK:
            return _STATE["fng"]  # keep last good reading (or None)
    with _LOCK:
        _STATE["fng"], _STATE["fng_ts"] = fng, now
    return fng


def _oi_change(coin, oi_usd, now):
    hist = _STATE["oi_hist"].setdefault(coin, [])
    hist.append((now, oi_usd))
    while hist and now - hist[0][0] > 3900:
        hist.pop(0)
    ref = None
    for ts, v in hist:
        if now - ts >= 900:       # prefer a reference 15-60 min old
            ref = (ts, v)
        else:
            break
    if ref is None and len(hist) >= 2 and now - hist[0][0] >= 60:
        ref = hist[0]
    if ref is None or not ref[1]:
        return None, None
    return round((oi_usd / ref[1] - 1.0) * 100.0, 3), int(now - ref[0])


def refresh_coin(coin, meta, now):
    ctx = (meta or {}).get(coin)
    c = {"coin": coin, "ts": now, "errors": []}
    mark = oracle = oi_usd = vol = funding = None
    if ctx:
        mark = _f(ctx.get("markPx"))
        oracle = _f(ctx.get("oraclePx"))
        oi = _f(ctx.get("openInterest"))
        oi_usd = oi * mark if (oi is not None and mark is not None) else None
        vol = _f(ctx.get("dayNtlVlm"))
        funding = _f(ctx.get("funding"))
    else:
        c["errors"].append("meta")
    c.update(mark=mark, oracle=oracle, open_interest_usd=round(oi_usd, 2) if oi_usd is not None else None,
             volume_24h_usd=vol, funding_hourly=funding)
    oi_chg, oi_win = _oi_change(coin, oi_usd, now) if oi_usd else (None, None)
    c["oi_change_pct"], c["oi_change_window_sec"] = oi_chg, oi_win
    fl_lean, ann = funding_lean(funding)
    c["funding_annual_pct"], c["funding_lean"] = ann, fl_lean

    # GB-28 wide books, fetched sequentially after the fine book (GB-31: no parallel bursts)
    book = _post({"type": "l2Book", "coin": coin})
    bm = book_metrics(book, now) if isinstance(book, dict) else None
    if bm is None:
        c["errors"].append("l2Book")
        c["book"], c["walls"] = None, []
    else:
        walls = track_walls(coin, bm.pop("_walls"), now)   # Wall Watch stays on the fine book
        try:
            wide = fetch_wide_books(coin)
        except Exception:
            wide = []
        if not any(isinstance(w, dict) for _, w in wide):
            c["errors"].append("l2Book_wide")
        try:
            merge_wide_bands(bm, book, wide)
        except Exception:
            c["errors"].append("wide_bands")
        c["book"], c["walls"] = bm, walls

    trades = _post({"type": "recentTrades", "coin": coin})
    fm = flow_from_buffer(accumulate_trades(coin, trades))
    if fm is None:
        c["errors"].append("recentTrades")
    c["flow"] = fm

    spot, listed = fetch_coinbase(coin)
    c["coinbase_listed"] = listed
    prem = coinbase_premium(spot, mark) if (listed and spot is not None) else None
    if listed and prem is None:
        c["errors"].append("coinbase")
    c["premium"] = prem

    # candles (cached ~10 min, GB-31)
    cc = _STATE["candles"].get(coin)
    if not cc or now - cc["ts"] >= CANDLE_REFRESH_SECONDS:
        new = {"ts": now}
        for tf, bars in (("15m", 32), ("1h", 24), ("4h", 24)):
            d = fetch_candles(coin, tf, bars)
            new[tf] = d if d is not None else (cc or {}).get(tf)
        _STATE["candles"][coin] = new
        cc = new
    fuel = fuel_score(ann, oi_chg)
    c["fuel"] = fuel
    c["expected_move"] = expected_move(cc, fuel, mark) if cc else {tf: None for tf in ("15m", "1h", "4h")}

    p, used = pressure_score(book=(bm or {}).get("imbalance"), flow=(fm or {}).get("imbalance"),
                             premium=(prem or {}).get("lean"), funding=fl_lean)
    c["pressure"], c["pressure_components"] = p, used
    c["lean"] = classify(p)
    c["narrative"] = narrative(coin, c)
    return c


def _keep_previous(coin, results):
    """GB-31: after HTTP 429, keep the last good intel for a coin instead of writing errors."""
    prev = _STATE["coins"].get(coin)
    if isinstance(prev, dict):
        results[coin] = copy.deepcopy(prev)
        return True
    return False


def refresh_all(coins=COINS):
    t0 = time.time()
    reset_rate_limit_state()
    meta = fetch_meta()
    if meta:
        _STATE["meta"], _STATE["meta_ts"] = meta, t0
    else:
        meta = _STATE["meta"]
    fng = fetch_fng(t0)
    results = {}
    skipped = []
    for coin in coins:
        if _RL["hit"]:
            # GB-31: 429 earlier in this cycle -> no more Hyperliquid calls; keep last good data
            if not _keep_previous(coin, results):
                skipped.append(coin)
            continue
        try:
            c = refresh_coin(coin, meta, time.time())
            if _RL["hit"] and c.get("errors") and _keep_previous(coin, results):
                continue
            results[coin] = c
        except Exception as e:
            prev = _STATE["coins"].get(coin)
            if prev:
                results[coin] = prev
            _STATE["errors"][coin] = type(e).__name__
    btc_c = _STATE["candles"].get("BTC") or {}
    intra = btc_intraday(btc_c.get("15m"))
    fg = None
    if fng:
        fg = dict(fng)
        fg["intraday"] = intra
        sh = (intra or {}).get("shift_pts")
        fg["live_value"] = int(round(_clamp(fng["value"] + sh, 0, 100))) if sh is not None else None
    now = time.time()
    for coin, c in results.items():
        c["ts"] = c.get("ts") or now
    snap = {"generated_at": now, "generated_iso": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "refresh_sec": round(now - t0, 2), "coins_order": list(coins), "coins": results,
            "fear_greed": fg, "meta_ok": bool(meta),
            "weights": WEIGHTS,
            "rate_limited": bool(_RL["hit"])}
    if skipped:
        snap["rate_limited_skipped"] = skipped
    with _LOCK:
        _STATE["coins"].update(results)
    write_snapshot(snap)
    return snap


def write_snapshot(snap):
    tmp = SNAPSHOT_PATH + ".tmp%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snap, f, allow_nan=False)
    for i in range(5):
        try:
            os.replace(tmp, SNAPSHOT_PATH)
            return True
        except PermissionError:   # Windows: reader may hold the file briefly
            time.sleep(0.05)
    try:
        os.remove(tmp)
    except Exception:
        pass
    return False


def read_snapshot():
    try:
        st = os.stat(SNAPSHOT_PATH)
        if _FILE_CACHE["mtime"] == st.st_mtime and _FILE_CACHE["data"] is not None:
            return _FILE_CACHE["data"]
        with open(SNAPSHOT_PATH, encoding="utf-8") as f:
            data = json.load(f)
        _FILE_CACHE.update(mtime=st.st_mtime, data=data)
        return data
    except Exception:
        return None


def get_coin_intel(coin, now=None):
    """Cached intel for a coin (memory first, then intel_snapshot.json). No network.
    Adds age_sec and fresh (<=120s). Returns None if unavailable."""
    now = now or time.time()
    c = None
    with _LOCK:
        c = _STATE["coins"].get(coin)
    if c is None:
        # Isolated test runs point TIMELESS_DESK_DB at a temp DB; they must not pick up the
        # live desk snapshot (unless a test snapshot is given explicitly).
        if os.environ.get("TIMELESS_DESK_DB") and not os.environ.get("TIMELESS_INTEL_SNAPSHOT"):
            return None
        snap = read_snapshot()
        c = ((snap or {}).get("coins") or {}).get(coin)
    if not isinstance(c, dict):
        return None
    out = dict(c)
    ts = _f(out.get("ts"))
    out["age_sec"] = round(now - ts, 1) if ts is not None else None
    out["fresh"] = ts is not None and now - ts <= FRESH_MAX_AGE
    return out


class IntelLoop(threading.Thread):
    """Background refresher started by desk.py."""
    daemon = True

    def __init__(self, stop_event, log=None, interval=REFRESH_SECONDS):
        super().__init__(name="INTEL")
        self.stop_event = stop_event
        self.log = log or (lambda m: None)
        self.interval = interval

    def run(self):
        fails = 0
        while not self.stop_event.is_set():
            t0 = time.time()
            backoff = False
            try:
                snap = refresh_all()
                fails = 0
                if snap.get("rate_limited"):
                    backoff = True
                    self.log("intel: Hyperliquid HTTP 429 (rate limited) -> kept last good coin data, "
                             "backing off %.0fs" % RATE_LIMIT_BACKOFF_SECONDS)
                if not getattr(self, "_announced", False):
                    self._announced = True
                    ok = sum(1 for c in snap["coins"].values() if c.get("pressure") is not None)
                    self.log("intel: first snapshot written (%d/%d coins with pressure, %.1fs)" % (
                        ok, len(snap["coins"]), snap["refresh_sec"]))
            except Exception as e:
                fails += 1
                if fails <= 3 or fails % 20 == 0:
                    self.log("intel refresh error: %s: %s" % (type(e).__name__, str(e)[:120]))
            wait = max(5.0, self.interval - (time.time() - t0))
            if backoff:
                wait = max(wait, RATE_LIMIT_BACKOFF_SECONDS)
            self.stop_event.wait(wait)


if __name__ == "__main__":
    s = refresh_all()
    for k in COINS:
        c = s["coins"].get(k) or {}
        print(k, c.get("pressure"), c.get("lean"), (c.get("book") or {}).get("ratio_1pct"),
              (c.get("flow") or {}).get("delta_usd"), (c.get("premium") or {}).get("bps"), c.get("errors"))
    print(json.dumps(s.get("fear_greed")))
