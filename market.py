"""Public, read-only market data helpers (no keys used, no orders sent).
Every function returns None / 'unknown' on failure. Nothing is invented."""
import copy
import os
import threading
import time
import requests

HL_INFO = "https://api.hyperliquid.xyz/info"
HL_LEADERBOARD = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
GT = "https://api.geckoterminal.com/api/v2"
DEX = "https://api.dexscreener.com"
RUGCHECK = "https://api.rugcheck.xyz/v1"
JUP = "https://lite-api.jup.ag/swap/v1"
SOL_RPC = "https://api.mainnet-beta.solana.com"
WSOL = "So11111111111111111111111111111111111111112"

PERP_COINS = ("SOL", "HYPE", "ETH", "BTC", "SUI", "DOGE", "WIF", "TAO")

_S = requests.Session()
_S.headers.update({"User-Agent": "timeless-desk/1.0", "Accept": "application/json"})


# ------------------------------------------------------------------ GB-31 rate-limit visibility
# Non-200 HTTP answers (especially HTTP 429 "too many requests") are written to logs/desk.log,
# at most once every HTTP_LOG_THROTTLE_SECONDS per (endpoint, status), so rate limiting is
# visible without flooding the log. Logging never changes what callers receive.
HTTP_LOG_THROTTLE_SECONDS = 15.0
_HTTP_LOG_PATH = os.environ.get("TIMELESS_MARKET_LOG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "desk.log"))
_http_log_lock = threading.Lock()
_http_log_last = {}     # (endpoint, status) -> (last_logged_ts, suppressed_since_then)


def _endpoint_name(url, body):
    try:
        if isinstance(body, dict) and body.get("type"):
            return str(body["type"])
        if isinstance(body, dict) and body.get("method"):
            return str(body["method"])
    except Exception:
        pass
    try:
        return url.split("//", 1)[-1].split("/", 1)[0]
    except Exception:
        return str(url)


def _log_http_status(endpoint, status):
    now = time.time()
    key = (endpoint, status)
    with _http_log_lock:
        last, skipped = _http_log_last.get(key, (0.0, 0))
        if now - last < HTTP_LOG_THROTTLE_SECONDS:
            _http_log_last[key] = (last, skipped + 1)
            return False
        _http_log_last[key] = (now, 0)
    extra = " (+%d more in the last %.0fs)" % (skipped, HTTP_LOG_THROTTLE_SECONDS) if skipped else ""
    label = " RATE LIMITED" if status == 429 else ""
    try:
        os.makedirs(os.path.dirname(_HTTP_LOG_PATH), exist_ok=True)
        with open(_HTTP_LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s market: HTTP %s%s from %s%s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S UTC-6", time.localtime(now)), status, label, endpoint, extra))
    except Exception:
        pass
    return True


def _post(url, body, timeout=8):
    try:
        r = _S.post(url, json=body, timeout=timeout)
        if r.status_code != 200:
            _log_http_status(_endpoint_name(url, body), r.status_code)
            return None
        return r.json()
    except Exception:
        return None


def _get(url, timeout=10):
    try:
        r = _S.get(url, timeout=timeout)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def hl_all_mids():
    d = _post(HL_INFO, {"type": "allMids"})
    return d if isinstance(d, dict) else None


# ------------------------------------------------------------------ GB-31 short TTL caches
# metaAndAssetCtxs (weight 20) carries funding / open interest, which move slowly: reuse a
# successful answer for META_CACHE_TTL seconds. l2Book (weight 2) is reused for BOOK_CACHE_TTL
# seconds per coin, well inside BOOK_STALE_SECONDS (5 s), and the cached book keeps its own
# exchange "time" stamp so staleness checks stay honest. Failures are never cached.
# allMids is deliberately NOT cached: ALARM's 5 s blind-exit guard must see real feed outages.
META_CACHE_TTL = 5.0
BOOK_CACHE_TTL = 1.5
_cache_lock = threading.Lock()
_meta_cache = {"t": 0.0, "data": None}
_book_cache = {}          # coin -> (fetched_at, book)
_cache_enabled = True
_meta_fetch_lock = threading.Lock()
_book_fetch_locks = {}


def clear_hl_cache():
    """Drop cached metaAndAssetCtxs / l2Book answers (used by tests)."""
    with _cache_lock:
        _meta_cache["t"], _meta_cache["data"] = 0.0, None
        _book_cache.clear()


def set_hl_cache_enabled(enabled):
    """Enable/disable the GB-31 caches (disabling also clears them)."""
    global _cache_enabled
    _cache_enabled = bool(enabled)
    if not enabled:
        clear_hl_cache()


def hl_book(coin):
    key = coin
    if _cache_enabled:
        with _cache_lock:
            hit = _book_cache.get(key)
        if hit and time.time() - hit[0] < BOOK_CACHE_TTL:
            return copy.deepcopy(hit[1])
        with _cache_lock:
            lk = _book_fetch_locks.setdefault(key, threading.Lock())
    else:
        lk = None
    if lk is not None:
        lk.acquire()
    try:
        if _cache_enabled:
            with _cache_lock:
                hit = _book_cache.get(key)
            if hit and time.time() - hit[0] < BOOK_CACHE_TTL:
                return copy.deepcopy(hit[1])
        d = _post(HL_INFO, {"type": "l2Book", "coin": coin})
        if not isinstance(d, dict) or "levels" not in d:
            return None
        if _cache_enabled:
            with _cache_lock:
                _book_cache[key] = (time.time(), copy.deepcopy(d))
        return d
    finally:
        if lk is not None:
            lk.release()


def hl_meta_ctxs():
    if _cache_enabled:
        with _cache_lock:
            if _meta_cache["data"] is not None and time.time() - _meta_cache["t"] < META_CACHE_TTL:
                return copy.deepcopy(_meta_cache["data"])
        _meta_fetch_lock.acquire()
    try:
        if _cache_enabled:
            with _cache_lock:
                if _meta_cache["data"] is not None and time.time() - _meta_cache["t"] < META_CACHE_TTL:
                    return copy.deepcopy(_meta_cache["data"])
        return _hl_meta_ctxs_fetch()
    finally:
        if _cache_enabled:
            _meta_fetch_lock.release()


def _hl_meta_ctxs_fetch():
    d = _post(HL_INFO, {"type": "metaAndAssetCtxs"})
    if not isinstance(d, list) or len(d) < 2:
        return None
    out = {}
    for u, c in zip(d[0].get("universe", []), d[1]):
        out[u["name"]] = c
    if _cache_enabled:
        with _cache_lock:
            _meta_cache["t"], _meta_cache["data"] = time.time(), copy.deepcopy(out)
    return out


def hl_candles(coin, interval, start_ms, end_ms=None):
    req = {"coin": coin, "interval": interval, "startTime": int(start_ms)}
    if end_ms:
        req["endTime"] = int(end_ms)
    d = _post(HL_INFO, {"type": "candleSnapshot", "req": req})
    return d if isinstance(d, list) else None


def hl_recent_trades(coin):
    d = _post(HL_INFO, {"type": "recentTrades", "coin": coin})
    return d if isinstance(d, list) else None


def hl_fee_schedule():
    d = _post(HL_INFO, {"type": "userFees", "user": "0x0000000000000000000000000000000000000000"})
    try:
        fs = d["feeSchedule"]
        return {"taker": float(fs["cross"]), "maker": float(fs["add"])}
    except Exception:
        return None


def hl_funding_rates():
    """Live hourly funding rate per perp coin from metaAndAssetCtxs, e.g. {"BTC": 0.0000125}.
    Positive = longs pay shorts. Returns {} if Hyperliquid is unavailable (callers treat
    a missing coin as unknown and never invent a rate)."""
    ctxs = hl_meta_ctxs()
    if not ctxs:
        return {}
    out = {}
    for coin, c in ctxs.items():
        try:
            out[coin] = float(c["funding"])
        except Exception:
            continue
    return out


def hl_funding(coin, rates=None):
    """Hourly funding for one coin, or None when unknown."""
    rates = hl_funding_rates() if rates is None else rates
    v = rates.get(coin)
    return float(v) if v is not None else None


_lb_cache = {"t": 0, "rows": None}


def hl_top_wallets(n=50):
    """Top n wallets by 30-day (month window) PnL from the public leaderboard."""
    if _lb_cache["rows"] is not None and time.time() - _lb_cache["t"] < 3600:
        return _lb_cache["rows"][:n]
    d = _get(HL_LEADERBOARD, timeout=60)
    try:
        rows = d["leaderboardRows"]
        out = []
        for r in rows:
            wp = dict(r["windowPerformances"])
            if "month" in wp:
                out.append((r["ethAddress"], float(wp["month"]["pnl"])))
        out.sort(key=lambda x: x[1], reverse=True)
        _lb_cache.update(t=time.time(), rows=out)
        return out[:n]
    except Exception:
        return None


def hl_positions(user):
    d = _post(HL_INFO, {"type": "clearinghouseState", "user": user})
    if not isinstance(d, dict) or "assetPositions" not in d:
        return None
    return d["assetPositions"]


def change_1h_pct(coin, mid=None):
    """% change vs the close of the last fully finished candle at/before 60 min ago."""
    now = time.time()
    c = hl_candles(coin, "5m", (now - 2 * 3600) * 1000)
    if not c:
        return None
    target = (now - 3600) * 1000
    ref = None
    for k in c:
        if k["T"] <= target:
            ref = k
    if ref is None:
        return None
    try:
        refpx = float(ref["c"])
        cur = float(mid) if mid is not None else float(c[-1]["c"])
        return (cur / refpx - 1.0) * 100.0
    except Exception:
        return None


def gt_new_pools(pages=2):
    pools = []
    ok = False
    for p in range(1, pages + 1):
        d = _get(GT + "/networks/solana/new_pools?page=%d" % p)
        if d and isinstance(d.get("data"), list):
            ok = True
            pools.extend(d["data"])
    return pools if ok else None


def gt_pool_trades(pool):
    d = _get(GT + "/networks/solana/pools/%s/trades" % pool)
    if d and isinstance(d.get("data"), list):
        return d["data"]
    return None


def dex_token(mint):
    d = _get(DEX + "/latest/dex/tokens/%s" % mint)
    if d and isinstance(d.get("pairs"), list) and d["pairs"]:
        pairs = [p for p in d["pairs"] if p.get("chainId") == "solana"]
        if pairs:
            pairs.sort(key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0), reverse=True)
            return pairs[0]
    return None


def rugcheck(mint):
    return _get(RUGCHECK + "/tokens/%s/report" % mint, timeout=15)


def jup_quote(in_mint, out_mint, amount, slippage_bps=200):
    url = (JUP + "/quote?inputMint=%s&outputMint=%s&amount=%d&slippageBps=%d"
           % (in_mint, out_mint, int(amount), int(slippage_bps)))
    try:
        r = _S.get(url, timeout=10)
        if r.status_code == 400:
            try:
                return {"error": r.json().get("errorCode") or r.json().get("error") or "400"}
            except Exception:
                return {"error": "400"}
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def sol_mint_info(mint):
    d = _post(SOL_RPC, {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                        "params": [mint, {"encoding": "jsonParsed"}]})
    try:
        info = d["result"]["value"]["data"]["parsed"]["info"]
        return {"mintAuthority": info.get("mintAuthority"), "freezeAuthority": info.get("freezeAuthority"),
                "supply": info.get("supply"), "decimals": info.get("decimals")}
    except Exception:
        return None

_candle_1h_cache = {}


def hl_candles_1h(coin, hours=48, cache_ttl=180.0):
    """Cached 1h completed Hyperliquid candles for volatility/regime calculations."""
    now = time.time()
    key = (coin, int(hours))
    cached = _candle_1h_cache.get(key)
    if cached and (now - cached["t"]) < cache_ttl:
        return cached["bars"]
    start_ms = (now - (int(hours) + 2) * 3600) * 1000
    raw = hl_candles(coin, "1h", start_ms)
    if not raw:
        return cached["bars"] if cached else None
    end_ms = now * 1000
    bars = []
    for k in raw:
        try:
            if int(k["T"]) > end_ms:
                continue  # drop still-open candle
            bars.append({
                "t": int(k["t"]),
                "o": float(k["o"]),
                "h": float(k["h"]),
                "l": float(k["l"]),
                "c": float(k["c"]),
                "v": float(k["v"]),
            })
        except Exception:
            continue
    bars.sort(key=lambda x: x["t"])
    if bars:
        _candle_1h_cache[key] = {"t": now, "bars": bars}
        return bars
    return cached["bars"] if cached else None


def atr_pct_1h(coin, period=24, bars=None):
    """Recent hourly ATR as a fraction of the latest completed close (e.g. 0.012 = 1.2%)."""
    bars = hl_candles_1h(coin, hours=max(period + 6, 32)) if bars is None else bars
    if not bars or len(bars) < period + 1:
        return None
    trs = []
    tail = bars[-(period + 1):]
    for i in range(1, len(tail)):
        h, l, pc = tail[i]["h"], tail[i]["l"], tail[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    last_c = tail[-1]["c"]
    if not trs or last_c <= 0:
        return None
    return (sum(trs) / len(trs)) / last_c


def btc_trend_pct(bars=None):
    """Return dict with BTC 1h, 4h, and 24h percentage returns from completed 1h candles."""
    bars = hl_candles_1h("BTC", hours=36) if bars is None else bars
    out = {"r1_pct": None, "r4_pct": None, "r24_pct": None}
    if not bars or len(bars) < 2:
        return out
    c = bars[-1]["c"]
    if c <= 0:
        return out
    if len(bars) >= 2 and bars[-2]["c"] > 0:
        out["r1_pct"] = (c / bars[-2]["c"] - 1.0) * 100.0
    if len(bars) >= 5 and bars[-5]["c"] > 0:
        out["r4_pct"] = (c / bars[-5]["c"] - 1.0) * 100.0
    if len(bars) >= 25 and bars[-25]["c"] > 0:
        out["r24_pct"] = (c / bars[-25]["c"] - 1.0) * 100.0
    return out


def donchian_signal_1h(coin, lookback=24, bars=None):
    """24h Donchian breakout signal on completed 1h candles: 'LONG', 'SHORT', or 'ABSTAIN'."""
    bars = hl_candles_1h(coin, hours=max(lookback + 6, 32)) if bars is None else bars
    if not bars or len(bars) < lookback + 1:
        return "ABSTAIN"
    window = bars[-(lookback + 1):-1]
    last_c = bars[-1]["c"]
    hi = max(b["h"] for b in window)
    lo = min(b["l"] for b in window)
    if last_c > hi:
        return "LONG"
    if last_c < lo:
        return "SHORT"
    return "ABSTAIN"


# ------------------------------------------------------------------ P1 (7d chop) & P3 (OI flow)
_range7d_cache = {}
_oi_history = {}  # coin -> list[(ts, oi, px)]


def range_7d_pct(coin, candles=None):
    """7-day high-low range % from 168 1h candles: (max_high - min_low) / min_low * 100.
    Returns None if data is unavailable."""
    now = time.time()
    if candles is None:
        hit = _range7d_cache.get(coin)
        if hit and now - hit[0] < 300:
            return hit[1]
        candles = hl_candles(coin, "1h", (now - 7 * 86400 - 3600) * 1000)
    if not candles or len(candles) < 24:
        return None
    try:
        recent = candles[-168:]
        hi = max(float(k["h"]) for k in recent)
        lo = min(float(k["l"]) for k in recent)
        if lo <= 0:
            return None
        pct = (hi - lo) / lo * 100.0
        _range7d_cache[coin] = (now, pct)
        return pct
    except Exception:
        return None


def record_oi_snapshot(coin, oi, px, now=None):
    """Record a single Open Interest + price observation for rolling OI flow detection."""
    t = time.time() if now is None else float(now)
    try:
        oi_f = float(oi)
        px_f = float(px)
    except Exception:
        return
    if oi_f <= 0 or px_f <= 0:
        return
    buf = _oi_history.setdefault(coin, [])
    buf.append((t, oi_f, px_f))
    cutoff = t - 5400.0  # keep 90 minutes
    if len(buf) > 2 and buf[0][0] < cutoff:
        _oi_history[coin] = [x for x in buf if x[0] >= cutoff]


def hl_open_interest(ctxs=None):
    """Read openInterest and mark/mid price per coin from Hyperliquid metaAndAssetCtxs
    and append to the rolling OI buffer."""
    ctxs = hl_meta_ctxs() if ctxs is None else ctxs
    if not ctxs:
        return {}
    now = time.time()
    out = {}
    for coin, c in ctxs.items():
        try:
            oi = float(c.get("openInterest") or 0.0)
            px = float(c.get("markPx") or c.get("midPx") or c.get("oraclePx") or 0.0)
            if oi > 0 and px > 0:
                record_oi_snapshot(coin, oi, px, now=now)
                out[coin] = {"oi": oi, "px": px}
        except Exception:
            continue
    return out


def oi_flow_state(coin, now=None, min_age_s=900, max_age_s=3600):
    """Compare current OI & price vs 15-60 min ago.
    Blocks Perp LONG when OI is rising (>= +1.0%) while price is falling (<= -0.5%)."""
    buf = _oi_history.get(coin)
    if not buf or len(buf) < 2:
        return {"ready": False, "oi_chg_pct": None, "px_chg_pct": None, "block_long": False}
    cur_t, cur_oi, cur_px = buf[-1]
    ref_t_now = cur_t if now is None else float(now)
    lo_t = ref_t_now - float(max_age_s)
    hi_t = ref_t_now - float(min_age_s)
    ref = None
    for obs in buf[:-1]:
        if lo_t <= obs[0] <= hi_t:
            ref = obs
            break
    if ref is None:
        return {"ready": False, "oi_chg_pct": None, "px_chg_pct": None, "block_long": False}
    _, ref_oi, ref_px = ref
    if ref_oi <= 0 or ref_px <= 0:
        return {"ready": False, "oi_chg_pct": None, "px_chg_pct": None, "block_long": False}
    oi_chg = (cur_oi / ref_oi - 1.0) * 100.0
    px_chg = (cur_px / ref_px - 1.0) * 100.0
    return {
        "ready": True,
        "oi_chg_pct": round(oi_chg, 3),
        "px_chg_pct": round(px_chg, 3),
        "block_long": bool(oi_chg >= 1.0 and px_chg <= -0.5),
    }
