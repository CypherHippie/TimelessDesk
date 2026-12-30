"""PREDICT agent: PAPER-only prediction sleeve (PREDICTION).

GB-19: the live PREDICT thread now runs prediction_poly (Polymarket 15m/1h crypto
Up/Down markets, maker-limit PAPER pricing). The Hyperliquid HIP-4 functions below
are retained for legacy positions/tests but are no longer driven by the thread.

--- legacy HIP-4 description ---

Uses ONLY Hyperliquid's public read-only info endpoint
(POST https://api.hyperliquid.xyz/info: outcomeMeta, spotMetaAndAssetCtxs,
l2Book, settledOutcome, metaAndAssetCtxs). No API keys, no wallet, no private
key, never sends an order or an exchange action anywhere.
Even if the desk MODE is ever changed to LIVE, this sleeve stays PAPER.

HIP-4 facts this module relies on (verified against live API responses):
  * outcomeMeta lists the ACTIVE (unsettled) outcomes: {outcome, name,
    description ("k:v|k:v"), sideSpecs[2], quoteToken, venue?, deployerFeeScale?}
    plus questions (namedOutcomes + fallbackOutcome) and a global feeScale.
  * Outcome order books are spot-style coins "#<encoding>" with
    encoding = 10 * outcome + side (side 0 or 1), listed in
    spotMetaAndAssetCtxs with prevDayPx, dayNtlVlm, markPx, midPx.
  * A settled outcome disappears from outcomeMeta; {"type":"settledOutcome",
    "outcome": id} then returns settleFraction = payout of side 0
    (side 1 gets 1 - settleFraction), or null if not settled.
  * Times in descriptions (time/expiry/..., "YYYYMMDD-HHMM") are UTC.

Ideas borrowed from prior research:
  * quarter-Kelly sizing, and no position when there is no positive edge
  * costs_x2 stress: the edge must survive DOUBLE the trading costs
Everything stored in db.sqlite comes from live Hyperliquid responses or from
arithmetic on them; nothing is invented.
"""
import json
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

import db
import macro_calendar

SLEEVE = "PREDICTION"
AGENT = "PREDICT"
PAPER_ONLY = True  # hard-coded: PREDICTION never trades real money
SOURCE = "Hyperliquid HIP-4"

HL_INFO = "https://api.hyperliquid.xyz/info"

# Strategy settings (NOT hard risk limits; those live only in risk.py)
SCAN_SECONDS = 90.0            # rescan HIP-4 outcomes every 90 s
MANAGE_SECONDS = 15.0          # mark-to-market / exit checks for open PREDICTION positions
META_REFRESH_SECONDS = 300.0   # outcome list changes slowly; refresh every 5 min
BOOK_WORKERS = 4               # parallel l2Book reads (polite to the public API)
MAX_BOOK_OUTCOMES = 200        # at most this many outcomes get l2Book reads per scan
SNAPSHOT_ROWS = 15             # rows kept for the dashboard scanner
MIN_VOLUME_24H_USD = 1000.0    # combined 24h notional of both sides (dayNtlVlm)
MIN_DEPTH_USD = 100.0          # top-5 bid + top-5 ask notional on the side's book
MAX_SPREAD = 0.04              # max relative spread: (ask - bid) / mid <= 4%
MIN_HOURS_TO_END = 6.0         # = MIN_HOURS_TO_EXPIRY (skip markets < 6 h from expiry)
MIN_HOURS_TO_EXPIRY = 6.0      # makers pull quotes near settlement; do not enter < 6 h before expiry
MIN_BID_DEPTH_USD = 200.0      # real top-of-book bid depth: bids within 5% of best bid >= $200 notional
BID_DEPTH_BAND_FRAC = 0.05     # "within 5% of best bid" (relative)
EMPTY_BOOK_BID = 0.05          # bid below this while the market is unsettled = pulled quote / empty book
EMPTY_BOOK_DROP = 0.60         # bid dropped > 60% vs the last healthy price = pulled quote / empty book
EMPTY_BOOK_WARN_SECONDS = 300.0  # throttle for the empty-book PREDICT warning
MID_MIN, MID_MAX = 0.08, 0.92
MAX_BOOK_AGE_SECONDS = 120.0   # stale-data protection
SIM_SLIPPAGE = 0.005           # simulated extra slippage per side (0.5 cent), paper only
OUTCOME_BASE_FEE = 0.00035     # HIP-4 base fee ~0.035% (half of the 0.070% spot taker base)
KELLY_FRACTION = 0.25          # quarter-Kelly
MAX_WEIGHT_PER_EVENT = 0.02    # max 2% of equity per event (validation sizing, was 5%)
MAX_OPEN_PREDICTION = 3
MAX_TOTAL_EXPOSURE = 0.06      # max 6% of equity in open PREDICTION positions (was 15%; max 3 open)
MIN_TRADE_USD = 10.0
TAKE_PROFIT_PCT = 0.25         # close when bid >= entry * 1.25
STOP_LOSS_PCT = -0.20          # close when bid <= entry * 0.80
EXIT_BEFORE_END_HOURS = 1.0    # close when < 1 h to the outcome's resolution time
REENTRY_COOLDOWN_SECONDS = 6 * 3600
DEPTH_LEVELS = 5
DAY_DISLOCATION_WEIGHT = 0.10  # see estimate_probability
DEPTH_BAND = 0.05              # depth/imbalance ignore dust quotes > 5c away from the best price
SETTLE_CHECK_GRACE_SECONDS = 600.0  # after end time, ask settledOutcome
# Price-outcome focus: sports outcomes are skipped (no sports model; competing blind
# against sports sharps). Only price / macro outcomes are scanned for entries.
SKIP_SPORTS = True
CRYPTO_ONLY_HIP4 = True        # restrict NEW HIP-4 entries to 24/7 crypto underlyings
ALLOWED_CRYPTO_UNDERLYINGS = frozenset({
    "BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "AVAX", "LINK",
    "ARB", "OP", "TAO", "WIF", "AAVE", "UNI", "LTC", "BNB", "ADA",
})
# Realized-volatility pricing (hourly Hyperliquid candles, cached per coin)
VOL_CACHE_SECONDS = 600.0
VOL_LOOKBACK_HOURS = 24 * 14
VOL_MIN_RETURNS = 48
HOURS_PER_YEAR = 24.0 * 365.0
MODEL_BLEND_WEIGHT = 0.5      # weight of p_model vs the market-based estimate
MODEL_MAX_PULL = 0.05         # final p_est may differ from the market estimate by at most 5 cents

_S = requests.Session()
_S.headers.update({"User-Agent": "timeless-desk-predict-hip4/1.0", "Accept": "application/json"})
COIN_RE = re.compile(r"^#(\d+)$")
FAST_SYMBOL_RE = re.compile(r"^[A-Z0-9]+-(5M|15M)-(UP|DOWN)$")


# ------------------------------------------------------------------ helpers
def _info(body, timeout=12):
    """Read-only POST to the Hyperliquid info endpoint. Returns parsed JSON or None."""
    try:
        r = _S.post(HL_INFO, json=body, timeout=timeout)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def _f(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except Exception:
        return None


def _clip(x, lo, hi):
    return max(lo, min(hi, x))


def kv_parse(desc):
    out = {}
    for part in str(desc or "").split("|"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def parse_hl_time(s):
    """'20261223-0600' (UTC) -> aware datetime, or None."""
    try:
        return datetime.strptime(str(s).strip(), "%Y%m%d-%H%M").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def coin_for(outcome_id, side):
    return "#%d" % (10 * int(outcome_id) + int(side))


def parse_coin(coin):
    """'#825040' -> (82504, 0) or None if not a HIP-4 outcome coin."""
    m = COIN_RE.match(str(coin or ""))
    if not m:
        return None
    enc = int(m.group(1))
    side = enc % 10
    if side not in (0, 1):
        return None
    return enc // 10, side


def pause_active(pause_until, now=None):
    """True only if pause_until is set AND still in the future (local UTC-6)."""
    if not pause_until:
        return False
    try:
        pu = datetime.strptime(str(pause_until)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
    except Exception:
        return False
    return (now or db.now_local()) < pu


def ensure_tables(conn):
    """Additive, idempotent migration: creates the scanner snapshot tables only
    (same schema the earlier Polymarket sleeve used, so VX migrates seamlessly)."""
    conn.execute("""CREATE TABLE IF NOT EXISTS prediction_markets (
        rank INTEGER PRIMARY KEY,
        scanned_at TEXT NOT NULL,
        scanned_epoch REAL NOT NULL,
        market_id TEXT,
        condition_id TEXT,
        question TEXT,
        slug TEXT,
        outcome TEXT,
        token_id TEXT,
        best_bid REAL,
        best_ask REAL,
        mid REAL,
        spread REAL,
        yes_price REAL,
        no_price REAL,
        volume_24h REAL,
        liquidity REAL,
        end_date TEXT,
        p_est REAL,
        edge REAL,
        stressed_edge REAL,
        weight REAL,
        status TEXT NOT NULL,
        reason TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS prediction_scan (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        scanned_at TEXT NOT NULL,
        scanned_epoch REAL NOT NULL,
        fetched INTEGER,
        prefiltered INTEGER,
        books_checked INTEGER,
        passed INTEGER,
        candidates INTEGER,
        opened INTEGER,
        note TEXT
    )""")


# ------------------------------------------------------------------ data
def fetch_outcome_meta():
    d = _info({"type": "outcomeMeta"}, timeout=15)
    if not isinstance(d, dict) or not isinstance(d.get("outcomes"), list):
        return None
    return d


def fetch_spot_ctxs():
    d = _info({"type": "spotMetaAndAssetCtxs"}, timeout=15)
    if not isinstance(d, list) or len(d) < 2 or not isinstance(d[1], list):
        return None
    return {c.get("coin"): c for c in d[1] if isinstance(c, dict) and str(c.get("coin", "")).startswith("#")}


def fetch_book(coin):
    d = _info({"type": "l2Book", "coin": coin}, timeout=10)
    if not isinstance(d, dict) or not isinstance(d.get("levels"), list) or len(d["levels"]) < 2:
        return None
    try:
        bids = sorted(((_f(x["px"]), _f(x["sz"])) for x in d["levels"][0]), key=lambda t: -t[0])
        asks = sorted(((_f(x["px"]), _f(x["sz"])) for x in d["levels"][1]), key=lambda t: t[0])
        bids = [b for b in bids if None not in b]
        asks = [a for a in asks if None not in a]
    except Exception:
        return None
    ts_ms = _f(d.get("time"))
    return {"bids": bids, "asks": asks, "ts": ts_ms / 1000.0 if ts_ms else None, "fetched": time.time()}


def fetch_books(coins):
    coins = list(dict.fromkeys(coins))
    if not coins:
        return {}
    with ThreadPoolExecutor(BOOK_WORKERS) as ex:
        return dict(zip(coins, ex.map(fetch_book, coins)))


def fetch_settled(outcome_id):
    """(status, record): status 'settled' with record, 'unsettled' (null), or 'error'."""
    try:
        r = _S.post(HL_INFO, json={"type": "settledOutcome", "outcome": int(outcome_id)}, timeout=10)
        if r.status_code != 200:
            return "error", None
        d = r.json()
    except Exception:
        return "error", None
    if d is None:
        return "unsettled", None
    if isinstance(d, dict) and "settleFraction" in d:
        return "settled", d
    return "error", None


_MARKS = {"t": 0.0, "dex": {}, "marks": {}}


def perp_mark(perp):
    """Live Hyperliquid perp mark price for 'BTC' or 'xyz:SP500' (cached 30 s)."""
    if not perp:
        return None
    dex = perp.split(":", 1)[0] if ":" in perp else ""
    now = time.time()
    if dex not in _MARKS["marks"] or now - _MARKS["dex"].get(dex, 0) > 30.0:
        body = {"type": "metaAndAssetCtxs"}
        if dex:
            body["dex"] = dex
        d = _info(body, timeout=12)
        table = {}
        try:
            for u, c in zip(d[0]["universe"], d[1]):
                table[u["name"]] = _f(c.get("markPx"))
        except Exception:
            table = {}
        if table:
            _MARKS["marks"][dex] = table
            _MARKS["dex"][dex] = now
    return (_MARKS["marks"].get(dex) or {}).get(perp)


def outcome_fee_rate(o, meta):
    """Conservative HIP-4 fee rate on traded notional: base 0.035% scaled by
    max(scale, 1) + scale (protocol cut + deployer cut), scale = the outcome's
    deployerFeeScale, else outcomeMeta feeScale, else 1."""
    s = _f((o or {}).get("deployerFeeScale"))
    if s is None:
        s = _f((meta or {}).get("feeScale"))
    if s is None:
        s = 1.0
    s = max(0.0, s)
    return OUTCOME_BASE_FEE * (max(s, 1.0) + s)


# ------------------------------------------------------------------ catalogue
def _side_labels(o, kv, qkv):
    labels = []
    for s in (o.get("sideSpecs") or [])[:2]:
        n = str((s or {}).get("name") or "")
        if n.startswith("template:"):
            n = n[len("template:"):]
        if n == "{shortNameA}":
            n = kv.get("shortNameA") or kv.get("participantA") or "A"
        elif n == "{shortNameB}":
            n = kv.get("shortNameB") or kv.get("participantB") or "B"
        labels.append(n or "?")
    while len(labels) < 2:
        labels.append("?")
    return labels


def _fmt_num(x):
    v = _f(x)
    if v is None:
        return str(x)
    return ("%.10g" % v) if abs(v) < 1e6 else ("%.0f" % v)


def build_catalogue(meta):
    """Turn outcomeMeta into a list of dicts with human-readable titles,
    side labels, kind, resolution time, and outcome id. Pure formatting."""
    outcomes = meta.get("outcomes") or []
    by_id = {o.get("outcome"): o for o in outcomes}
    q_of, q_role = {}, {}
    for q in meta.get("questions") or []:
        if q.get("fallbackOutcome") is not None:
            q_of[q["fallbackOutcome"]] = q
            q_role[q["fallbackOutcome"]] = "fallback"
        for i, oid in enumerate(q.get("namedOutcomes") or []):
            q_of[oid] = q
            q_role[oid] = i
    cat = []
    for o in outcomes:
        oid = o.get("outcome")
        name = str(o.get("name") or "")
        kv = kv_parse(o.get("description"))
        q = q_of.get(oid)
        qkv = kv_parse(q.get("description")) if q else {}
        labels = _side_labels(o, kv, qkv)
        kind, title, end, model = "other", None, None, None
        short = name.replace("template:", "").replace("template ", "")
        if q is not None:
            qn = str(q.get("name") or "")
            role = q_role.get(oid)
            if "sportsTournamentWinner" in qn:
                comp = qkv.get("competition", "tournament")
                who = kv.get("participant")
                title = ("%s wins %s %s" % (who, comp, qkv.get("season", ""))).strip() if who else "Other winner of %s" % comp
                kind = "sports"
            elif "sportsContestResult" in qn:
                a, b = qkv.get("participantA", "A"), qkv.get("participantB", "B")
                comp = qkv.get("competition", "")
                if name.endswith("Draw2"):
                    what = "%s vs %s ends in a draw" % (a, b)
                elif kv.get("participant"):
                    what = "%s wins" % kv["participant"]
                else:
                    what = "other result"
                title = "%s (%s)" % (what, comp) if comp else what
                kind = "sports"
            elif "policyRate" in qn:
                lab = {"policyRateNoChange": "unchanged", "policyRateDecrease": "cut",
                       "policyRateIncrease": "hike"}.get(short, short)
                title = "%s rate decision %s: %s" % (qkv.get("institution", "Policy").strip(),
                                                   qkv.get("decisionLabel", ""), lab)
                kind = "macro"
            elif qkv.get("class") == "priceBucket":
                u = qkv.get("underlying", "?")
                th = [_f(x) for x in (qkv.get("priceThresholds") or "").split(",") if x.strip()]
                th = [x for x in th if x is not None]
                if role == "fallback":
                    what = "fallback"
                elif isinstance(role, int) and len(th) >= 1:
                    if role == 0:
                        what = "below %s" % _fmt_num(th[0])
                    elif role >= len(th):
                        what = "above %s" % _fmt_num(th[-1])
                    else:
                        what = "between %s and %s" % (_fmt_num(th[role - 1]), _fmt_num(th[role]))
                else:
                    what = "bucket"
                title = "%s daily price bucket: %s" % (u, what)
                kind = "crypto-bucket"
            else:
                title = "%s outcome %s" % (qn.replace("template:", ""), oid)
            end = (parse_hl_time(qkv.get("expiry")) or parse_hl_time(qkv.get("resolutionDeadline"))
                   or parse_hl_time(qkv.get("decisionDeadline")))
            if role == "fallback" or "fallback" in name.lower():
                kind = "fallback"
        else:
            if name == "Recurring" and kv.get("class") == "priceBinary":
                u = kv.get("underlying", "?")
                title = "%s above %s at daily expiry" % (u, _fmt_num(kv.get("targetPrice")))
                kind = "crypto-daily"
                model = {"perp": u, "strike": _f(kv.get("targetPrice")), "yes_above": True, "touch": False}
            elif short == "binaryPrice" or short == "binaryPriceExternal":
                u = kv.get("perp") or kv.get("shortName") or kv.get("instrument") or "?"
                pd = kv.get("priceDescription", "")
                horizon = re.search(r"\(([^)]*)\)", pd)
                title = "%s above %s%s" % (u, _fmt_num(kv.get("threshold")),
                                           (" (%s)" % horizon.group(1)) if horizon else "")
                kind = "price-binary"
                und = kv.get("perp")
                if not und and short == "binaryPriceExternal" and kv.get("shortName"):
                    und = kv["shortName"]  # external (e.g. Chainlink) feed; HL perp mark used as a close proxy
                if und:
                    model = {"perp": und, "strike": _f(kv.get("threshold")), "yes_above": True, "touch": False}
            elif short == "priceTouch":
                u = kv.get("perp", "?")
                title = "%s touches %s before deadline" % (u, _fmt_num(kv.get("target")))
                kind = "price-touch"
                if kv.get("perp"):
                    model = {"perp": kv["perp"], "strike": _f(kv.get("target")), "yes_above": True, "touch": True}
            elif short == "scalarPrice":
                u = kv.get("perp", "?")
                title = "%s scalar range %s-%s" % (u, _fmt_num(kv.get("low")), _fmt_num(kv.get("high")))
                kind = "scalar"
            elif "sportsContestWinner" in short:
                title = "%s vs %s (%s)" % (kv.get("participantA", "?"), kv.get("participantB", "?"),
                                           kv.get("competition", "sports"))
                kind = "sports"
            elif "fallback" in name.lower():
                title = "Fallback outcome %s" % oid
                kind = "fallback"
            else:
                title = "%s %s" % (short, (o.get("description") or "")[:60])
            end = (parse_hl_time(kv.get("time")) or parse_hl_time(kv.get("expiry"))
                   or parse_hl_time(kv.get("resolutionDeadline")) or parse_hl_time(kv.get("scheduledStart")))
        if kind == "sports" and end is None:
            end = parse_hl_time(kv.get("scheduledStart")) or parse_hl_time(kv.get("resolutionDeadline"))
        start = None
        if kind == "sports":
            start = parse_hl_time(kv.get("scheduledStart")) or parse_hl_time(qkv.get("scheduledStart"))
            if start is not None:
                end = start  # stop entering before kick-off; in-play books are not our game
        sports = (kind == "sports" or "sports" in name.lower() or "sport" in kv or "sport" in qkv
                  or "participantA" in kv or "participantA" in qkv or "competition" in qkv)
        if sports and kind not in ("fallback",):
            kind = "sports"
        cat.append({"outcome": oid, "name": name, "kind": kind, "title": (title or str(oid)).strip(),
                    "sports": sports,
                    "labels": labels, "end": end, "start": start, "model": model, "raw": o,
                    "question": q.get("question") if q else None})
    return cat


# ------------------------------------------------------------------ filters
def _extract_underlying(c):
    """Best-effort extraction of an outcome's underlying asset name (e.g. 'BTC', 'xyz:SP500')."""
    model = c.get("model") or {}
    u = model.get("perp")
    if u:
        return str(u).strip()
    raw = c.get("raw") or {}
    kv = kv_parse(raw.get("description"))
    for k in ("perp", "underlying", "shortName", "instrument"):
        if kv.get(k):
            return str(kv[k]).strip()
    title = str(c.get("title") or "").strip()
    if title:
        first = title.split()[0]
        if ":" in first or first.upper() in ALLOWED_CRYPTO_UNDERLYINGS:
            return first
    return None


def is_crypto_underlying(c):
    """Return (ok, detail) checking whether a HIP-4 outcome tracks a 24/7 crypto underlying.
    Explicitly rejects equity/commodity/forex prefixes like 'xyz:SP500', 'xyz:GOLD', 'xyz:NVDA'."""
    u = _extract_underlying(c)
    if not u:
        return False, "non-crypto / unknown underlying (macro or non-price outcome)"
    raw_u = u.strip()
    if ":" in raw_u:
        prefix, rest = raw_u.split(":", 1)
        if prefix.lower() not in ("perp", "crypto"):
            return False, "non-crypto underlying %s" % raw_u
        base = rest.strip()
    else:
        base = raw_u
    base_up = base.upper()
    for suf in ("-PERP", "-USD", "USDT", "USDC", "USD", "PERP"):
        if base_up.endswith(suf) and len(base_up) > len(suf):
            cand = base_up[:-len(suf)]
            if cand in ALLOWED_CRYPTO_UNDERLYINGS:
                base_up = cand
                break
    if base_up in ALLOWED_CRYPTO_UNDERLYINGS:
        return True, base_up
    return False, "non-crypto underlying %s" % raw_u


def ctx_prefilter(c, ctxs, now_utc):
    """Cheap checks from outcomeMeta + spotMetaAndAssetCtxs (no book calls)."""
    if c["kind"] in ("fallback", "scalar"):
        return False, "%s outcome (not a clean Yes/No binary)" % c["kind"], {}
    if SKIP_SPORTS and (c.get("sports") or c["kind"] == "sports"):
        return False, "sports outcome skipped (HIP-4 focused on price/macro outcomes)", {}
    if CRYPTO_ONLY_HIP4:
        ok_crypto, crypto_detail = is_crypto_underlying(c)
        if not ok_crypto:
            return False, "%s (HIP-4 restricted to 24/7 crypto)" % crypto_detail, {}
    y, n = ctxs.get(coin_for(c["outcome"], 0)), ctxs.get(coin_for(c["outcome"], 1))
    if y is None or n is None:
        return False, "no HIP-4 spot context for this outcome", {}
    vol = (_f(y.get("dayNtlVlm")) or 0.0) + (_f(n.get("dayNtlVlm")) or 0.0)
    hours = None
    if c["end"] is not None:
        hours = (c["end"] - now_utc).total_seconds() / 3600.0
        if hours < MIN_HOURS_TO_EXPIRY:
            return False, "resolves in %.1fh (< %.0fh to expiry)" % (hours, MIN_HOURS_TO_EXPIRY), {"volume24h": vol}
    if vol < MIN_VOLUME_24H_USD:
        return False, "24h volume $%.0f < $%.0f" % (vol, MIN_VOLUME_24H_USD), {"volume24h": vol}
    return True, "ok", {"volume24h": vol, "hours_to_end": hours,
                        "yes_mid": _f(y.get("midPx")), "no_mid": _f(n.get("midPx")),
                        "yes_prev": _f(y.get("prevDayPx")), "no_prev": _f(n.get("prevDayPx"))}


def book_quality(book, now=None):
    """Order-book checks. Returns (ok, reason, stats)."""
    now = now or time.time()
    if not book or not book["bids"] or not book["asks"]:
        return False, "order book missing or one-sided", {}
    if book["ts"] is not None and now - book["ts"] > MAX_BOOK_AGE_SECONDS:
        return False, "stale order book (%.0fs old)" % (now - book["ts"]), {}
    bb, ba = book["bids"][0][0], book["asks"][0][0]
    mid, spread = (bb + ba) / 2.0, ba - bb
    depth = (sum(p * s for p, s in band_levels(book["bids"], bb, -1))
             + sum(p * s for p, s in band_levels(book["asks"], ba, 1)))
    st = {"best_bid": bb, "best_ask": ba, "mid": mid, "spread": spread, "depth": depth}
    if not (bb > 0 and ba < 1):
        return False, "no valid two-sided book (bid %.4f / ask %.4f)" % (bb, ba), st
    if bb >= ba:
        return False, "crossed/locked book", st
    rel_spread = spread / mid if mid > 0 else float("inf")
    st["rel_spread"] = rel_spread
    if rel_spread > MAX_SPREAD + 1e-9:
        return False, "spread %.1f%% of mid > %.0f%%" % (rel_spread * 100, MAX_SPREAD * 100), st
    bid_depth = bid_depth_usd(book)
    st["bid_depth"] = bid_depth
    if bid_depth < MIN_BID_DEPTH_USD:
        return False, "bid depth $%.0f < $%.0f (bids within %.0f%% of best bid)" % (
            bid_depth, MIN_BID_DEPTH_USD, BID_DEPTH_BAND_FRAC * 100), st
    if not (MID_MIN <= mid <= MID_MAX):
        return False, "tail odds mid %.3f outside [%.2f, %.2f]" % (mid, MID_MIN, MID_MAX), st
    if depth < MIN_DEPTH_USD:
        return False, "top-%d depth $%.0f < $%.0f" % (DEPTH_LEVELS, depth, MIN_DEPTH_USD), st
    return True, "ok", st


def bid_depth_usd(book):
    """Notional (USD) resting on the bid side within BID_DEPTH_BAND_FRAC of the best bid.
    This is the depth a stop / exit would actually sell into."""
    bids = (book or {}).get("bids") or []
    if not bids:
        return 0.0
    bb = bids[0][0]
    near = [(p, s) for p, s in bids if p >= bb * (1.0 - BID_DEPTH_BAND_FRAC) - 1e-12]
    if not near:
        near = bids[:3]
    return float(sum(p * s for p, s in near))


def band_levels(levels, best, sign):
    """Levels within DEPTH_BAND of the best price (sign -1 bids, +1 asks).
    HIP-4 books carry far-away dust quotes (e.g. 0.00025 bids) that would
    otherwise dominate raw size imbalance."""
    out = []
    for px, sz in levels:
        if (best - px if sign < 0 else px - best) <= DEPTH_BAND + 1e-12:
            out.append((px, sz))
        if len(out) >= DEPTH_LEVELS:
            break
    return out


# ------------------------------------------------------------------ volatility pricing
_VOL_CACHE = {}


def realized_vol(perp):
    """Realized volatility of a Hyperliquid perp from hourly candle closes (last
    VOL_LOOKBACK_HOURS, cached VOL_CACHE_SECONDS). Returns dict with hourly sigma and
    annualized sigma, or None when candles are unavailable."""
    if not perp:
        return None
    now = time.time()
    hit = _VOL_CACHE.get(perp)
    if hit and now - hit["t"] < VOL_CACHE_SECONDS:
        return hit["v"]
    body_coin = perp
    end_ms = int(now * 1000)
    start_ms = end_ms - VOL_LOOKBACK_HOURS * 3600 * 1000
    d = _info({"type": "candleSnapshot", "req": {"coin": body_coin, "interval": "1h",
                                                 "startTime": start_ms, "endTime": end_ms}}, timeout=15)
    v = None
    try:
        closes = []
        for k in d or []:
            # only fully finished candles (no partial current hour)
            if float(k["T"]) <= end_ms:
                closes.append(float(k["c"]))
        rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
        if len(rets) >= VOL_MIN_RETURNS:
            m = sum(rets) / len(rets)
            var = sum((x - m) ** 2 for x in rets) / (len(rets) - 1)
            sig_h = math.sqrt(var)
            if sig_h > 0:
                v = {"sigma_h": sig_h, "sigma_ann": sig_h * math.sqrt(HOURS_PER_YEAR), "n": len(rets)}
    except Exception:
        v = None
    if v is not None or hit is None:
        _VOL_CACHE[perp] = {"t": now, "v": v}
    elif hit:
        return hit["v"]
    return v


def _phi(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def vol_probability_yes(model, S, T_hours, vol):
    """Model probability of the YES side for a price outcome.
    above (binary European): p = Phi(ln(S/K) / (sigma_h * sqrt(T)))
    touches (one-touch barrier), reflection approximation:
        p = min(0.99, 2 * (1 - Phi(|ln(K/S)| / (sigma_h * sqrt(T)))))
    Returns (p_yes, text) or (None, None)."""
    try:
        K = float(model.get("strike"))
        S = float(S)
        T = float(T_hours)
    except Exception:
        return None, None
    if not vol or K <= 0 or S <= 0 or T <= 0:
        return None, None
    sd = vol["sigma_h"] * math.sqrt(T)
    if sd <= 0:
        return None, None
    if model.get("touch"):
        # still listed => not settled as touched; only exactly at the barrier is ~certain
        if abs(math.log(K / S)) < 1e-9:
            p = 0.99
        else:
            p = min(0.99, 2.0 * (1.0 - _phi(abs(math.log(K / S)) / sd)))
        kind = "touch"
    else:
        p = 0.5 * (1.0 + math.erf(math.log(S / K) / (sd * math.sqrt(2.0))))
        kind = "above"
    p = _clip(p, 0.01, 0.99)
    txt = "vol-priced %s: S=%s K=%s sigma=%.0f%% ann. T=%.1fh -> p_model=%.2f" % (
        kind, _fmt_num(round(S, 6)), _fmt_num(K), vol["sigma_ann"] * 100.0, T, p)
    return p, txt


# ------------------------------------------------------------------ signal
def estimate_probability(book, side, prev_px, model=None, mark=None, vol_p_yes=None):
    """Transparent p_est for ONE outcome side, from live Hyperliquid data only.

    1) depth imbalance (top of book + top DEPTH_LEVELS):
         adj_depth = 0.5 * spread * (0.5*top_imb + 0.5*deep_imb)   (bounded by half the spread)
    2) 24h dislocation of this side (mid vs prevDayPx from spotMetaAndAssetCtxs),
       treated as mean-reverting (a big 1-day jump is partly faded):
         adj_day = -DAY_DISLOCATION_WEIGHT * clip(mid - prevDayPx, -0.10, 0.10)
       (weight 0.10: HIP-4 books are often quoted 1 tick wide, so a larger
       weight would turn every 1-day odds move into a fake "edge")
    3) price outcomes with a clean strike (daily 'above' binaries): compare the
       live Hyperliquid perp mark with the strike:
         adj_px = clip(0.5 * signed_distance_pct/10, -0.03, 0.03)
         (1% in favour of this side -> +0.05c ... capped at +/-3c)
    p_est = clip(mid + adj_depth + adj_day + adj_px, 0.01, 0.99)
    """
    bids, asks = book["bids"], book["asks"]
    bb, ba = bids[0][0], asks[0][0]
    mid, spread = (bb + ba) / 2.0, ba - bb
    bd = sum(s for _, s in band_levels(bids, bb, -1))
    ad = sum(s for _, s in band_levels(asks, ba, 1))
    top_bd, top_ad = bids[0][1], asks[0][1]
    deep_imb = (bd - ad) / (bd + ad) if (bd + ad) > 0 else 0.0
    top_imb = (top_bd - top_ad) / (top_bd + top_ad) if (top_bd + top_ad) > 0 else 0.0
    imbalance = 0.5 * deep_imb + 0.5 * top_imb
    adj_depth = 0.5 * spread * imbalance
    adj_day = -DAY_DISLOCATION_WEIGHT * _clip(mid - prev_px, -0.10, 0.10) if (prev_px is not None and prev_px > 0) else 0.0
    adj_px, dist_pct = 0.0, None
    if model and mark and model.get("strike"):
        dist_pct = (mark / model["strike"] - 1.0) * 100.0
        signed = dist_pct if model.get("yes_above", True) else -dist_pct
        if side == 1:
            signed = -signed
        adj_px = _clip(0.5 * signed / 10.0, -0.03, 0.03)
    p_market = _clip(mid + adj_depth + adj_day + adj_px, 0.01, 0.99)
    p = p_market
    p_model_side = None
    if vol_p_yes is not None:
        # 4) volatility pricing: blend the model with the market-based estimate, then bound
        #    how far the blend may move away from the market estimate (no crazy bets).
        p_model_side = vol_p_yes if side == 0 else 1.0 - vol_p_yes
        blend = MODEL_BLEND_WEIGHT * p_model_side + (1.0 - MODEL_BLEND_WEIGHT) * p_market
        p = _clip(blend, p_market - MODEL_MAX_PULL, p_market + MODEL_MAX_PULL)
        p = _clip(p, 0.01, 0.99)
    return {"p_est": p, "mid": mid, "spread": spread, "imbalance": imbalance, "adj_depth": adj_depth,
            "adj_day": adj_day, "adj_px": adj_px, "prev_px": prev_px, "mark": mark, "dist_pct": dist_pct,
            "p_market": p_market, "p_model_side": p_model_side}


def evaluate_edge(p_est, ask, spread, fee_rate):
    """Net edge vs executable entry, then the 2x-cost stress (prior research costs_x2):
    stressed = (p_est - entry) - 2 * [spread + slippage + entry fee + exit fee]."""
    edge = p_est - ask
    fee_ps = fee_rate * ask
    cost = spread + SIM_SLIPPAGE + fee_ps + fee_ps
    return {"edge": edge, "cost_1x": cost, "stressed_edge": edge - 2.0 * cost, "fee_ps": fee_ps}


def quarter_kelly_weight(p_est, ask, stressed_edge):
    """Quarter-Kelly for a binary $0/$1 contract bought at 'ask':
         f_kelly = (p_est - ask) / (1 - ask)
         weight  = min(0.25 * f_kelly, MAX_WEIGHT_PER_EVENT)   (cap 0.02 during validation)
    Returns 0.0 when the edge is <= 0 or the 2x-cost stressed edge is <= 0."""
    if p_est is None or ask is None or not (0 < ask < 1):
        return 0.0
    edge = p_est - ask
    if edge <= 0 or stressed_edge is None or stressed_edge <= 0:
        return 0.0
    f = edge / (1.0 - ask)
    return float(max(0.0, min(KELLY_FRACTION * f, MAX_WEIGHT_PER_EVENT)))


# ------------------------------------------------------------------ scan
def scan(now=None):
    """Fetch + filter + score live HIP-4 outcomes. Returns dict with rows and summary.
    Raises RuntimeError if Hyperliquid's outcome list or contexts cannot be fetched."""
    meta = fetch_outcome_meta()
    if meta is None:
        raise RuntimeError("Hyperliquid outcomeMeta unavailable (stale-data guard: no new entries)")
    ctxs = fetch_spot_ctxs()
    if ctxs is None:
        raise RuntimeError("Hyperliquid spotMetaAndAssetCtxs unavailable (stale-data guard: no new entries)")
    now_utc = datetime.now(timezone.utc)
    cat = build_catalogue(meta)
    rows, pre = [], []
    for c in cat:
        ok, why, info = ctx_prefilter(c, ctxs, now_utc)
        base = {"market_id": str(c["outcome"]), "condition_id": str(c["outcome"]), "question": c["title"],
                "slug": "hip4-%s" % c["outcome"], "kind": c["kind"], "volume_24h": info.get("volume24h"),
                "liquidity": None, "end_date": c["end"].strftime("%Y-%m-%d %H:%M UTC") if c["end"] else None,
                "yes_price": info.get("yes_mid"), "no_price": info.get("no_mid"),
                "outcome": None, "token_id": None, "best_bid": None, "best_ask": None, "mid": None,
                "spread": None, "p_est": None, "edge": None, "stressed_edge": None, "weight": 0.0,
                "labels": c["labels"], "fee_rate": outcome_fee_rate(c["raw"], meta)}
        if ok:
            pre.append((c, info, base))
        else:
            base.update(status="FILTERED", reason=why)
            rows.append(base)
    pre.sort(key=lambda t: -(t[1].get("volume24h") or 0))
    todo = pre[:MAX_BOOK_OUTCOMES]
    for c, info, base in pre[MAX_BOOK_OUTCOMES:]:
        base.update(status="NOT_CHECKED", reason="book check budget reached this scan")
        rows.append(base)
    books = fetch_books([coin_for(c["outcome"], s) for c, _, _ in todo for s in (0, 1)])
    books_checked, passed, two_sided = 0, 0, 0
    candidates = []
    for c, info, base in todo:
        best, reasons, outcome_passed, any_two = None, [], False, False
        for s in (0, 1):
            coin = coin_for(c["outcome"], s)
            book = books.get(coin)
            books_checked += 1
            if book and book["bids"] and book["asks"] and book["bids"][0][0] > 0 and book["asks"][0][0] < 1:
                any_two = True
            q_ok, q_why, st = book_quality(book)
            label = c["labels"][s]
            if not q_ok:
                reasons.append("%s: %s" % (label, q_why))
                if best is None and st:
                    best = dict(base, outcome=label, token_id=coin, **st)
                continue
            outcome_passed = True
            mark = None
            vol_p_yes, vol_txt = None, None
            if c["model"]:
                mark = perp_mark(c["model"]["perp"])
                if mark and c["model"].get("strike") and info.get("hours_to_end"):
                    vol_p_yes, vol_txt = vol_probability_yes(
                        c["model"], mark, info.get("hours_to_end"), realized_vol(c["model"]["perp"]))
            prev = info.get("yes_prev") if s == 0 else info.get("no_prev")
            sig = estimate_probability(book, s, prev, c["model"], mark, vol_p_yes)
            entry = min(0.999, st["best_ask"] + SIM_SLIPPAGE)
            ev = evaluate_edge(sig["p_est"], entry, st["spread"], base["fee_rate"])
            w = quarter_kelly_weight(sig["p_est"], entry, ev["stressed_edge"])
            cand = dict(base, outcome=label, token_id=coin, **st)
            cand.update(p_est=sig["p_est"], edge=ev["edge"], stressed_edge=ev["stressed_edge"], weight=w,
                        entry=entry, fee_ps=ev["fee_ps"], side=s, signal=sig, hours_to_end=info.get("hours_to_end"),
                        vol_note=vol_txt, p_model_yes=vol_p_yes)
            bs = best.get("stressed_edge") if best is not None else None
            if best is None or (cand["stressed_edge"] or -9) > (bs if bs is not None else -9):
                cand["liquidity"] = st["depth"]
                best = cand
        if outcome_passed:
            passed += 1
        if any_two:
            two_sided += 1
        row = best if best is not None else base
        if row.get("liquidity") is None and row.get("depth") is not None:
            row["liquidity"] = row["depth"]
        if not outcome_passed:
            row.update(status="FILTERED", reason="; ".join(reasons) or "order book unavailable")
        elif row["weight"] > 0:
            row.update(status="EDGE", reason="stressed edge %.4f > 0, quarter-Kelly weight %.4f"
                       % (row["stressed_edge"], row["weight"]))
            candidates.append(row)
        else:
            row.update(status="NO_EDGE", reason="edge %.4f, stressed (2x cost) edge %.4f <= 0 -> skip"
                       % (row["edge"], row["stressed_edge"]))
        if row.get("vol_note") and row.get("reason"):
            row["reason"] = row["reason"] + " | " + row["vol_note"]
        rows.append(row)
    candidates.sort(key=lambda r: -(r["stressed_edge"] or 0))
    order = {"EDGE": 0, "NO_EDGE": 1, "FILTERED": 2, "NOT_CHECKED": 3}

    def vol_key(r):
        return (order.get(r["status"], 9),
                0 if r["status"] in ("EDGE", "NO_EDGE") else 1,
                -(r.get("stressed_edge") or 0) if r["status"] in ("EDGE", "NO_EDGE") else -(r.get("volume_24h") or 0))
    snap = sorted(rows, key=vol_key)[:SNAPSHOT_ROWS]
    sports_total = sum(1 for c in cat if c.get("sports") or c["kind"] == "sports")
    return {"fetched": len(cat), "prefiltered": len(pre), "books_checked": books_checked,
            "sports_skipped": sports_total if SKIP_SPORTS else 0,
            "two_sided_outcomes": two_sided, "passed": passed, "candidates": candidates,
            "rows": rows, "snapshot": snap, "meta_fee_scale": meta.get("feeScale")}


def save_snapshot(conn, res, opened, note=None):
    ensure_tables(conn)
    now, ep = db.ts(), time.time()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM prediction_markets")
        for i, r in enumerate(res["snapshot"], 1):
            conn.execute(
                "INSERT INTO prediction_markets (rank, scanned_at, scanned_epoch, market_id, condition_id, question,"
                " slug, outcome, token_id, best_bid, best_ask, mid, spread, yes_price, no_price, volume_24h, liquidity,"
                " end_date, p_est, edge, stressed_edge, weight, status, reason)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (i, now, ep, r.get("market_id"), r.get("condition_id"), r.get("question"), r.get("slug"),
                 r.get("outcome"), r.get("token_id"), r.get("best_bid"), r.get("best_ask"), r.get("mid"),
                 r.get("spread"), r.get("yes_price"), r.get("no_price"), r.get("volume_24h"), r.get("liquidity"),
                 r.get("end_date"), r.get("p_est"), r.get("edge"), r.get("stressed_edge"), r.get("weight"),
                 r["status"], r.get("reason")))
        conn.execute("INSERT OR REPLACE INTO prediction_scan (id, scanned_at, scanned_epoch, fetched, prefiltered,"
                     " books_checked, passed, candidates, opened, note) VALUES (1,?,?,?,?,?,?,?,?,?)",
                     (now, ep, res["fetched"], res["prefiltered"], res["books_checked"], res["passed"],
                      len(res["candidates"]), opened, note))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ------------------------------------------------------------------ paper execution
def is_fast_symbol(sym):
    """Legacy 5m/15m Polymarket crypto positions (BTC-5M-UP, ...) from the retired
    PREDICT_FAST agent."""
    return bool(FAST_SYMBOL_RE.match(str(sym or "")))


def is_legacy_polymarket(p):
    """PREDICTION rows opened by the retired Polymarket sleeves have a numeric
    CLOB token id (or a 5m/15m symbol), not a HIP-4 '#<encoding>' coin."""
    return parse_coin(p["mint"]) is None


def _open_prediction(conn):
    return conn.execute("SELECT * FROM positions WHERE status='OPEN' AND sleeve=?", (SLEEVE,)).fetchall()


def _sym(c):
    return "%s [%s]" % ((c.get("slug") or c.get("market_id"))[:60], c["outcome"])


def open_paper(conn, c, approved_id=None):
    """Open a PAPER (default) or guarded LIVE Hyperliquid HIP-4 outcome position."""
    rm = db.get_runtime_mode(conn)
    is_live = (rm["mode"] == "LIVE" and rm["live_max_usd"] > 0)
    if db.is_entries_paused(conn, "LIVE" if is_live else "PAPER"):
        return False, "%s entries paused (/stop)" % ("LIVE" if is_live else "PAPER")
    real_equity = None
    if is_live:
        import live_exec
        rd = live_exec.check_live_readiness(conn, requested_budget_usd=rm["live_max_usd"])
        db.save_live_readiness(conn, rd)
        if not rd["ready"]:
            return False, "LIVE readiness blocked: " + "; ".join(rd["blockers"])
        real_equity = float((rd.get("account_summary") or {}).get("total_equity_usd") or 0.0)
        eq = min(real_equity, rm["live_max_usd"])
    else:
        eq = db.state(conn)["equity_usd"] or 0.0
    size = eq * c["weight"]
    opens = _open_prediction(conn)
    exposure = sum((p["size_usd"] or 0) * (p["remaining_frac"] if p["remaining_frac"] is not None else 1.0)
                   for p in opens)
    size = min(size, eq * MAX_WEIGHT_PER_EVENT, max(0.0, eq * MAX_TOTAL_EXPOSURE - exposure))
    if is_live:
        size = size * float(rm.get("pilot_size_mult", 1.0))
    sym = _sym(c)
    if len(opens) >= MAX_OPEN_PREDICTION:
        return False, "max open PREDICTION positions (%d) reached" % MAX_OPEN_PREDICTION
    if size < MIN_TRADE_USD:
        return False, "size $%.2f < min $%.0f (exposure cap / equity)" % (size, MIN_TRADE_USD)
    if any((p["mint"] or "") == c["token_id"] or (p["entry_mint_sig"] or "") == (c.get("condition_id") or "?")
           for p in opens):
        return False, "already holding this outcome"
    recent = conn.execute("SELECT closed_at FROM positions WHERE sleeve=? AND mint=? AND status='CLOSED'"
                          " ORDER BY id DESC LIMIT 1", (SLEEVE, c["token_id"])).fetchone()
    if recent and recent["closed_at"]:
        try:
            ct = datetime.strptime(recent["closed_at"][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
            if (db.now_local() - ct).total_seconds() < REENTRY_COOLDOWN_SECONDS:
                return False, "re-entry cooldown after last close at %s" % recent["closed_at"]
        except Exception:
            pass
    book = fetch_book(c["token_id"])
    q_ok, q_why, st_b = book_quality(book)
    if not q_ok:
        return False, "book re-check failed: " + q_why
    entry = st_b["best_ask"] if is_live else min(0.999, st_b["best_ask"] + SIM_SLIPPAGE)
    if entry > c["entry"] + 0.01:
        return False, "ask moved away (%.3f -> %.3f)" % (c["entry"], entry)
    if is_live and rm.get("live_level", "L1") == "L1" and approved_id is None:
        stop_est = entry * (1.0 + STOP_LOSS_PCT)
        aid = db.create_pending_approval(
            conn, SLEEVE, sym, "LONG", entry, stop_est, size,
            reason="HIP-4 edge %.4f (%s)" % (c.get("stressed_edge", 0.0), (c.get("question") or sym)[:80]),
            payload=c, ttl_seconds=300,
        )
        db.publish(conn, AGENT, "chief.approval", SLEEVE, {
            "approval_id": aid, "sleeve": SLEEVE, "symbol": sym, "side": "LONG",
            "entry_price": entry, "stop_price": stop_est, "size_usd": size,
            "reason": (c.get("question") or sym)[:120],
        })
        return False, "awaiting L1 approval #%d" % aid
    if is_live:
        import live_exec
        ex = live_exec.place_hip4_order(
            coin_id=c["token_id"], is_buy=True, size_usd=size, limit_px=entry,
            dry_run=False, conn=conn, live_max_usd=rm["live_max_usd"], real_equity=real_equity,
        )
        db.event(conn, "LIVE_HIP4_ORDER", "%s $%.2f @ %.4f -> ok=%s %s" % (
            c["token_id"], size, entry, ex.get("ok"), str(ex.get("error") or ex.get("response"))[:240]))
        if not ex.get("ok"):
            return False, "LIVE HIP-4 order rejected: %s" % (ex.get("error") or "exchange rejected")
        entry = float(ex.get("price") or entry)
        size = float(ex.get("size_usd") or size)
    shares = size / entry
    fee = shares * c["fee_rate"] * entry
    now = db.ts()
    stop = entry * (1.0 + STOP_LOSS_PCT)
    pos_mode = "LIVE" if is_live else "PAPER"
    conn.execute("BEGIN IMMEDIATE")
    try:
        if db.state(conn)["kill_switch"]:
            conn.execute("ROLLBACK")
            return False, "kill switch ON"
        cur = conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, pnl_usd,"
            " qty, mint, margin_usd, stop_placed_at, filled_at, tier_hit, peak_price, fees_usd, mode, alarm_seen_at,"
            " last_price, remaining_frac, realized_usd, entry_mint_sig)"
            " VALUES (?,?,?,'LONG',?,?,?,'OPEN',0,?,?,?,?,?,0,?,?,?,?,?,1.0,?,?)",
            (now, SLEEVE, sym, entry, stop, size, shares, c["token_id"], size, now, now, entry, fee, pos_mode,
             time.time(), st_b["best_bid"], -fee, c.get("condition_id")))
        pid = cur.lastrowid
        note = ("%s PREDICTION buy %s | %s | HIP-4 coin %s | live ask %.4f | shares %.2f"
                % (pos_mode, c["outcome"], (c.get("question") or "")[:160], c["token_id"], st_b["best_ask"], shares))
        conn.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd,"
                     " slippage_pct, mode, note) VALUES (?,?,?,?, 'BUY', ?, ?,?,?,?,?, ?)",
                     (now, pid, SLEEVE, sym, "LIVE_LIMIT" if is_live else "LIMIT_FILL",
                      entry, size, fee, 0.0 if is_live else SIM_SLIPPAGE / st_b["best_ask"], pos_mode, note))
        if not is_live:
            conn.execute("UPDATE desk_state SET equity_usd=equity_usd-? WHERE id=1", (fee,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    db.decide(conn, SLEEVE, sym, "TRADE",
              "%s HIP-4 buy %s @ %.4f, $%.2f | p_est %.3f, edge %.4f, 2x-cost stressed edge %.4f, quarter-Kelly w %.4f | %s%s"
              % (pos_mode, c["outcome"], entry, size, c["p_est"], c["edge"], c["stressed_edge"], c["weight"],
                 (c.get("question") or "")[:120], (" | " + c["vol_note"]) if c.get("vol_note") else ""))
    db.publish(conn, AGENT, "predict.fill", SLEEVE, {"position_id": pid, "symbol": sym, "outcome": c["outcome"],
                                                     "price": entry, "size_usd": size, "mode": pos_mode})
    return True, "opened #%d %s" % (pid, sym)


def close_paper(conn, pos, exit_px, reason, fee):
    frac = pos["remaining_frac"] if pos["remaining_frac"] is not None else 1.0
    part = pos["size_usd"] * frac
    gross = (exit_px / pos["entry_price"] - 1.0) * part
    realized = (pos["realized_usd"] or 0.0) + gross - fee
    now = db.ts()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # GB-26: record the exit fee on the position (display/record only; pnl_usd and
        # equity_usd below already include this fee exactly once).
        cur = conn.execute("UPDATE positions SET status='CLOSED', closed_at=?, pnl_usd=?, realized_usd=?, remaining_frac=0,"
                           " exit_reason=?, last_price=?, fees_usd=COALESCE(fees_usd, 0) + ? WHERE id=? AND status='OPEN'",
                           (now, realized, realized, reason, exit_px, float(fee or 0.0), pos["id"]))
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return None
        pos_mode = (pos["mode"] or "PAPER").upper()
        # GB-90: never let a stored LIVE position change PAPER equity through a stale caller row.
        _stored_mode = conn.execute("SELECT mode FROM positions WHERE id=?", (pos["id"],)).fetchone()
        if _stored_mode is not None and str(_stored_mode[0] or "").strip().upper() == "LIVE":
            pos_mode = "LIVE"
        _is_poly = str(pos["symbol"] or "").startswith("poly-")
        # Polymarket positions must never send a Hyperliquid HIP-4 exit order.
        if pos_mode == "LIVE" and pos["mint"] and not _is_poly:
            try:
                import live_exec
                ex = live_exec.place_hip4_order(
                    coin_id=pos["mint"], is_buy=False, size_usd=part, limit_px=exit_px,
                    dry_run=False, conn=conn,
                )
                db.event(conn, "LIVE_HIP4_EXIT", "%s $%.2f @ %.4f -> ok=%s %s" % (
                    pos["mint"], part, exit_px, ex.get("ok"), str(ex.get("error") or ex.get("response"))[:240]))
            except Exception as e:
                db.event(conn, "LIVE_HIP4_EXIT_ERROR", "%s: %s" % (pos["mint"], type(e).__name__))
        conn.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd,"
                     " slippage_pct, mode, note) VALUES (?,?,?,?, 'SELL', 'EXIT', ?,?,?,?,?, ?)",
                     (now, pos["id"], SLEEVE, pos["symbol"], exit_px, part, fee, None, pos_mode, reason))
        if pos_mode != "LIVE":
            conn.execute("UPDATE desk_state SET equity_usd=equity_usd+? WHERE id=1", (gross - fee,))
        if realized < 0:
            conn.execute("INSERT INTO lessons (created_at, sleeve, symbol, lesson, check_rule) VALUES (?,?,?,?,?)",
                         (now, SLEEVE, pos["symbol"],
                          ("[LIVE] " if pos_mode == "LIVE" else "") + "Loss %.2f USD on PREDICTION %s (%s)" % (realized, pos["symbol"], reason),
                          "token:%s" % (pos["mint"] or pos["symbol"])))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    db.decide(conn, SLEEVE, pos["symbol"], "EXIT", "%s @ %.4f, pnl %.2f USD (%s)"
              % (reason, exit_px, realized, "LIVE" if pos_mode == "LIVE" else "PAPER"))
    return realized


_META_CACHE = {"t": 0.0, "cat": None, "meta": None}


def active_catalogue(force=False):
    now = time.time()
    if force or _META_CACHE["cat"] is None or now - _META_CACHE["t"] > META_REFRESH_SECONDS:
        meta = fetch_outcome_meta()
        if meta is not None:
            _META_CACHE.update(t=now, cat={c["outcome"]: c for c in build_catalogue(meta)}, meta=meta)
    return _META_CACHE["cat"], _META_CACHE["meta"]


_EMPTY_WARN_AT = {}


def bid_vanished(bid, prev_ref, entry):
    """True when the best bid looks like a pulled quote / empty book rather than a real price:
    bid < EMPTY_BOOK_BID, or bid dropped > EMPTY_BOOK_DROP vs the last healthy price
    (entry_price on the first check)."""
    if bid is None:
        return True
    if bid < EMPTY_BOOK_BID:
        return True
    for ref in (prev_ref, entry):
        if ref and ref > 0 and bid < ref * (1.0 - EMPTY_BOOK_DROP):
            return True
    return False


def _warn_empty_book(conn, pos, bid):
    """Throttled PREDICT warning event: empty book / bid vanished, holding."""
    now = time.time()
    if now - _EMPTY_WARN_AT.get(pos["id"], 0.0) < EMPTY_BOOK_WARN_SECONDS:
        return
    _EMPTY_WARN_AT[pos["id"]] = now
    db.event(conn, "PREDICT_EMPTY_BOOK",
             "%s #%d: empty book / bid vanished (bid %s, last healthy %s, entry %.4f), holding for quote recovery or settlement"
             % (pos["symbol"], pos["id"], ("%.4f" % bid) if bid is not None else "none",
                ("%.4f" % pos["last_price"]) if pos["last_price"] else "n/a", pos["entry_price"]))


def _settle_if_done(conn, pos, oid, side, notes):
    """If settledOutcome reports the official result, close at the official payout. Returns True if closed."""
    stt, rec = fetch_settled(oid)
    if stt == "settled":
        sf = _f(rec.get("settleFraction"))
        if sf is not None:
            px = _clip(sf if side == 0 else 1.0 - sf, 0.0, 1.0)
            close_paper(conn, pos, px, "HIP-4 outcome settled (settleFraction %.3f -> side %d pays %.3f)"
                        % (sf, side, px), 0.0)
            notes.append("settled #%d" % pos["id"])
            _EMPTY_WARN_AT.pop(pos["id"], None)
            return True
    return False


def manage_positions(conn):
    """Mark open PREDICTION positions to the live HIP-4 bid and close on TP / SL /
    settlement (settledOutcome) / near resolution. Legacy Polymarket PAPER
    positions are closed once at their last recorded price (venue retired)."""
    opens = _open_prediction(conn)
    notes = []
    cat = meta = None
    for pos in opens:
        if is_legacy_polymarket(pos):
            px = pos["last_price"] or pos["entry_price"]
            close_paper(conn, pos, px, "Polymarket sleeve retired (switched to Hyperliquid HIP-4): closed at last recorded price", 0.0)
            notes.append("retired legacy #%d" % pos["id"])
            continue
        oid, side = parse_coin(pos["mint"])
        if cat is None:
            cat, meta = active_catalogue()
        # settlement: only ask when the outcome left the active list or its end time passed
        c = cat.get(oid) if cat is not None else None
        ended = c is not None and c["end"] is not None and datetime.now(timezone.utc) >= c["end"]
        if cat is not None and (c is None or ended):
            stt, rec = fetch_settled(oid)
            if stt == "settled":
                sf = _f(rec.get("settleFraction"))
                if sf is not None:
                    px = _clip(sf if side == 0 else 1.0 - sf, 0.0, 1.0)
                    fee = 0.0
                    close_paper(conn, pos, px, "HIP-4 outcome settled (settleFraction %.3f -> side %d pays %.3f)"
                                % (sf, side, px), fee)
                    notes.append("settled #%d" % pos["id"])
                    continue
        book = fetch_book(pos["mint"])
        no_bid = not book or not book["bids"]
        stale = (not no_bid) and book["ts"] is not None and time.time() - book["ts"] > MAX_BOOK_AGE_SECONDS
        if no_bid or stale:
            # Empty / missing / stale book: never dump. If the outcome settled meanwhile, settle cleanly.
            if _settle_if_done(conn, pos, oid, side, notes):
                continue
            if no_bid:
                _warn_empty_book(conn, pos, None)
                notes.append("#%d no live bid (empty book, holding)" % pos["id"])
            else:
                notes.append("#%d stale book" % pos["id"])
            continue
        bid = book["bids"][0][0]
        prev_ref = pos["last_price"] or pos["entry_price"]
        vanished = bid_vanished(bid, prev_ref, pos["entry_price"])
        if vanished:
            # Pulled quote / empty book: do NOT record the ghost bid as last_price and do NOT stop out.
            if _settle_if_done(conn, pos, oid, side, notes):
                continue
            _warn_empty_book(conn, pos, bid)
            notes.append("#%d empty book / bid vanished (%.4f), holding" % (pos["id"], bid))
            continue
        conn.execute("UPDATE positions SET last_price=?, alarm_seen_at=? WHERE id=? AND status='OPEN'",
                     (bid, time.time(), pos["id"]))
        shares = (pos["size_usd"] / pos["entry_price"]) * (pos["remaining_frac"] if pos["remaining_frac"] is not None else 1.0)
        rate = outcome_fee_rate(c["raw"] if c else {}, meta)
        fee = shares * rate * bid
        entry = pos["entry_price"]
        chg = bid / entry - 1.0
        end = c["end"] if c else None
        if chg >= TAKE_PROFIT_PCT:
            close_paper(conn, pos, bid, "take profit: bid %.4f = %+.1f%% vs entry %.4f" % (bid, chg * 100, entry), fee)
        elif bid <= pos["stop_price"] or chg <= STOP_LOSS_PCT:
            close_paper(conn, pos, bid, "stop loss: bid %.4f = %+.1f%% vs entry %.4f" % (bid, chg * 100, entry), fee)
        elif end is not None and (end - datetime.now(timezone.utc)).total_seconds() < EXIT_BEFORE_END_HOURS * 3600:
            close_paper(conn, pos, bid, "near resolution (< %.0fh) -> closed at live bid" % EXIT_BEFORE_END_HOURS, fee)
    return "managing %d open PREDICTION%s" % (len(opens), ("; " + ", ".join(notes)) if notes else "")


def entry_block(conn):
    """Why new PREDICTION entries are not allowed right now (or None)."""
    st = db.state(conn)
    if st["kill_switch"]:
        return "kill switch ON (%s)" % (st["kill_reason"] or "")
    ps = db.pause_state(conn)
    if ps["paused"]:
        return "entries paused (/stop)"
    if ps["live_paused"] or ps["paper_paused"]:
        poly_live = False
        try:
            import prediction_poly
            poly_live = prediction_poly.is_poly_live_armed(conn)
        except Exception:
            poly_live = False
        if poly_live and ps["live_paused"]:
            # Live Polymarket is paused; a paper-only order may continue unless paper is paused too.
            if ps["paper_paused"]:
                return "LIVE and PAPER entries paused (/stop)"
        elif not poly_live and ps["paper_paused"]:
            return "PAPER entries paused (/stop)"
    m_blk, m_ev = macro_calendar.in_macro_blackout()
    if m_blk:
        return "macro blackout (+/-15m): %s" % (m_ev or "macro event")
    if st["market_mode"] == "NO_BUYS":
        return "market mode NO_BUYS: no new entries"
    pause_until = st["pause_until"]
    try:
        import prediction_poly
        if prediction_poly._poly_guard_mode(conn) == "LIVE":
            pause_until = db.live_loss_state(conn)["pause_until"]
    except ImportError:
        pass
    if pause_active(pause_until):
        return "paused after losses until %s" % pause_until
    return None


# ------------------------------------------------------------------ agent thread
class Predict(threading.Thread):
    """PREDICT agent thread: same heartbeat / error handling convention as desk.Agent
    (kept independent of desk.py to avoid a circular import)."""
    NAME = AGENT
    interval = 5.0

    def __init__(self, stop_event):
        super().__init__(name=self.NAME, daemon=True)
        self.conn = None
        self.stop_event = stop_event

    def setup(self):
        # GB-19: the PREDICT sleeve now trades Polymarket 15m/1h crypto (PAPER).
        # The HIP-4 helpers above are kept only for legacy tests / history.
        import prediction_poly
        ensure_tables(self.conn)
        self.poly = prediction_poly.PolyEngine()
        self.poly.setup(self.conn)
        self.scan_detail = "starting (Polymarket 15m/1h crypto)"

    def step(self):
        self.detail = self.poly.step(self.conn)

    def run(self):
        import traceback
        self.conn = db.connect()
        try:
            self.setup()
        except Exception as e:
            db.event(self.conn, "PREDICT_SETUP_ERROR", type(e).__name__)
        while not self.stop_event.is_set():
            t0 = time.time()
            try:
                self.step()
                db.heartbeat(self.conn, self.NAME, "OK", getattr(self, "detail", None))
            except Exception as e:
                try:
                    db.event(self.conn, "PREDICT_ERROR", "%s: %s\n%s" % (type(e).__name__, e, traceback.format_exc()))
                    db.heartbeat(self.conn, self.NAME, "ERROR", "%s: %s" % (type(e).__name__, str(e)[:120]))
                except Exception:
                    pass
            self.stop_event.wait(max(0.05, self.interval - (time.time() - t0)))
        self.conn.close()

