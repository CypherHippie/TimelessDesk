"""GB-79 quant telemetry: measurement / reporting ONLY.

Nothing in this module places, blocks, sizes or closes trades. It only
  1. records each new PAPER/LIVE fill into fill_markouts and, from a background
     thread in desk.py, captures the mid at +10s / +60s / +300s (adverse selection),
  2. computes Spearman information coefficients of entry signals vs realized return,
  3. decomposes clean closed Perps PnL into BTC beta vs alpha (OLS on a local BTC
     1h candle cache file, refreshed only by the desk background thread).

scorecard.py / dashboard.py only READ (never create tables, never touch the network).
"""
import json
import math
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
CST = timezone(timedelta(hours=-6))
BTC_CACHE_PATH = os.path.join(BASE, "btc_hourly_cache.json")
BTC_REFRESH_SECONDS = 900.0
HORIZONS = ((10, "10s"), (60, "60s"), (300, "300s"))
GIVE_UP_AFTER_S = 3600.0  # pending rows older than this are closed out as DONE

_MIDS_GETTER = None
_LOG = None


def set_mids_getter(fn):
    global _MIDS_GETTER
    _MIDS_GETTER = fn


def set_logger(fn):
    global _LOG
    _LOG = fn


def _log(msg):
    try:
        if _LOG:
            _LOG(msg)
    except Exception:
        pass


def _has(conn, name):
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
    except Exception:
        return False


def _cst_str(epoch):
    return datetime.fromtimestamp(float(epoch), CST).strftime("%Y-%m-%d %H:%M:%S UTC-6")


def parse_cst(s):
    """'YYYY-MM-DD HH:MM:SS UTC-6' -> epoch seconds (None on failure)."""
    if not s:
        return None
    try:
        txt = str(s).strip()
        m = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})", txt)
        if not m:
            return None
        dt = datetime.strptime(m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M:%S")
        return dt.replace(tzinfo=CST).timestamp()
    except Exception:
        return None


# ------------------------------------------------------------------ schema / recording
SCHEMA = """
CREATE TABLE IF NOT EXISTS fill_markouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER UNIQUE,
    sleeve TEXT NOT NULL,
    symbol TEXT NOT NULL,
    coin TEXT,
    timeframe TEXT,
    side TEXT NOT NULL,
    fill_price REAL NOT NULL,
    fill_epoch REAL NOT NULL,
    fill_time_cst TEXT NOT NULL,
    hour_cst INTEGER NOT NULL,
    band TEXT,
    token_id TEXT,
    mid_10s REAL, markout_10s_bps REAL, markout_10s_cents REAL, captured_10s_at TEXT,
    mid_60s REAL, markout_60s_bps REAL, markout_60s_cents REAL, captured_60s_at TEXT,
    mid_300s REAL, markout_300s_bps REAL, markout_300s_cents REAL, captured_300s_at TEXT,
    status TEXT DEFAULT 'PENDING'
)
"""


def ensure_table(conn):
    conn.execute(SCHEMA)


def poly_band(px):
    try:
        c = int(round(float(px) * 100))
    except Exception:
        return None
    if 73 <= c <= 77:
        return "73-77c"
    return "%dc" % c


def _poly_meta(conn, position_id, symbol):
    coin = tf = direction = token = None
    try:
        if _has(conn, "prediction_poly_positions"):
            r = conn.execute("SELECT coin, timeframe, direction, token_id FROM prediction_poly_positions WHERE position_id=?",
                             (position_id,)).fetchone()
            if r is not None:
                coin, tf, direction, token = r[0], r[1], r[2], r[3]
    except Exception:
        pass
    m = re.match(r"^POLY-([A-Z0-9]+)-(\w+)-(UP|DOWN)$", str(symbol or "").upper())
    if m:
        coin = coin or m.group(1)
        tf = tf or m.group(2).lower()
        direction = direction or m.group(3)
    d = str(direction or "").upper()
    d = "UP" if d.startswith("UP") else ("DOWN" if d.startswith("DOWN") else (d or None))
    return coin, (str(tf).lower() if tf else None), d, token


def record_fill_markout(conn, position_id, sleeve=None, symbol=None, side=None, fill_price=None,
                        fill_epoch=None, token_id=None, coin=None, timeframe=None):
    """Record a new fill for markout tracking. Never raises; never touches positions / desk_state."""
    try:
        if position_id is None:
            return False
        ensure_table(conn)
        row = None
        try:
            row = conn.execute("SELECT sleeve, symbol, side, entry_price, mint, filled_at, opened_at FROM positions WHERE id=?",
                               (position_id,)).fetchone()
        except Exception:
            row = None
        if row is not None:
            sleeve = sleeve or row[0]
            symbol = symbol or row[1]
            side = side or row[2]
            fill_price = fill_price if fill_price is not None else row[3]
            token_id = token_id or row[4]
        sl = str(sleeve or "").upper()
        if sl == "PREDICTION":
            sl = "PREDICTION"
        elif sl == "PERPS":
            sl = "PERPS"
        else:
            return False  # only Perps and Polymarket fills are tracked
        if fill_price is None or float(fill_price) <= 0:
            return False
        fill_price = float(fill_price)
        if fill_epoch is None:
            fill_epoch = time.time()
        fill_epoch = float(fill_epoch)
        if sl == "PERPS":
            sd = str(side or "").upper()
            coin = coin or symbol
            timeframe = "PERP"
            band = "PERP"
            token_id = None
        else:
            c2, tf2, d2, tok2 = _poly_meta(conn, position_id, symbol)
            coin = coin or c2
            timeframe = (timeframe or tf2 or "").lower() or None
            sd = d2 or str(side or "").upper()
            token_id = token_id or tok2
            band = poly_band(fill_price)
        fill_time = _cst_str(fill_epoch)
        hour = datetime.fromtimestamp(fill_epoch, CST).hour
        conn.execute(
            "INSERT OR IGNORE INTO fill_markouts (position_id, sleeve, symbol, coin, timeframe, side, fill_price,"
            " fill_epoch, fill_time_cst, hour_cst, band, token_id, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'PENDING')",
            (int(position_id), sl, str(symbol), coin, timeframe, sd, fill_price, fill_epoch, fill_time, hour, band,
             str(token_id) if token_id else None))
        return True
    except Exception as e:
        _log("GB-79 markout record error: %s" % type(e).__name__)
        return False


def signed_markout(sleeve, side, fill, mid):
    """(bps, cents). Positive = moved in our favour, negative = picked off."""
    fill = float(fill)
    mid = float(mid)
    if str(sleeve).upper() == "PERPS" and str(side).upper() == "SHORT":
        bps = (fill - mid) / fill * 10000.0
        cents = (fill - mid) * 100.0
    else:
        bps = (mid - fill) / fill * 10000.0
        cents = (mid - fill) * 100.0
    return bps, cents


# ------------------------------------------------------------------ live mids
def _perps_mid(conn, symbol, position_id):
    try:
        if _MIDS_GETTER is not None:
            mids, ts = _MIDS_GETTER()
            v = (mids or {}).get(symbol)
            if v is not None and ts and time.time() - float(ts) < 30.0:
                px = float(v)
                if px > 0:
                    return px
    except Exception:
        pass
    try:
        r = conn.execute("SELECT last_price, status FROM positions WHERE id=?", (position_id,)).fetchone()
        if r is not None and r[0] is not None and r[1] == "OPEN" and float(r[0]) > 0:
            return float(r[0])
    except Exception:
        pass
    return None


_POLY_MID_CACHE = {}


def _poly_clob_mid(token_id, timeout=3.0):
    if not token_id:
        return None
    now = time.time()
    hit = _POLY_MID_CACHE.get(token_id)
    if hit and now - hit[1] < 2.0:
        return hit[0]
    try:
        import requests
        r = requests.get("https://clob.polymarket.com/book", params={"token_id": str(token_id)}, timeout=timeout)
        if r.status_code != 200:
            return None
        d = r.json()
        bids = [float(x["price"]) for x in (d.get("bids") or []) if x.get("price") is not None]
        asks = [float(x["price"]) for x in (d.get("asks") or []) if x.get("price") is not None]
        bb = max(bids) if bids else None
        ba = min(asks) if asks else None
        if bb is not None and ba is not None:
            mid = (bb + ba) / 2.0
        else:
            mid = bb if bb is not None else ba
        if mid is not None and mid > 0:
            _POLY_MID_CACHE[token_id] = (mid, now)
            return mid
    except Exception:
        return None
    return None


def _position_state(conn, position_id):
    """(status, closed_epoch, end_ts or None)"""
    status, closed_ep, end_ts = None, None, None
    try:
        r = conn.execute("SELECT status, closed_at FROM positions WHERE id=?", (position_id,)).fetchone()
        if r is not None:
            status, closed_ep = r[0], parse_cst(r[1])
    except Exception:
        pass
    try:
        if _has(conn, "prediction_poly_positions"):
            m = conn.execute("SELECT end_ts FROM prediction_poly_positions WHERE position_id=?", (position_id,)).fetchone()
            if m is not None and m[0] is not None:
                end_ts = float(m[0])
    except Exception:
        pass
    return status, closed_ep, end_ts


def capture_due_markouts(conn, now=None, price_fn=None):
    """One pass over PENDING rows. price_fn(row_dict) -> mid or None (tests inject it).
    Returns number of horizon captures written."""
    now = time.time() if now is None else float(now)
    if not _has(conn, "fill_markouts"):
        return 0
    rows = conn.execute("SELECT * FROM fill_markouts WHERE status='PENDING'").fetchall()
    cols = [d[0] for d in conn.execute("SELECT * FROM fill_markouts LIMIT 0").description]
    wrote = 0
    for raw in rows:
        row = dict(zip(cols, tuple(raw)))
        try:
            fill_ep = float(row["fill_epoch"])
            status, closed_ep, end_ts = _position_state(conn, row["position_id"])
            done_ep = None
            if status == "CLOSED" and closed_ep is not None:
                done_ep = closed_ep
            if end_ts is not None and now >= end_ts:
                done_ep = end_ts if done_ep is None else min(done_ep, end_ts)
            mid = None
            fetched = False
            updates = {}
            for secs, tag in HORIZONS:
                if row.get("mid_" + tag) is not None:
                    continue
                target = fill_ep + secs
                if now < target:
                    continue
                # position/market finished before this horizon -> no meaningful live mid
                if done_ep is not None and done_ep < target:
                    continue
                if not fetched:
                    fetched = True
                    if price_fn is not None:
                        mid = price_fn(row)
                    elif row["sleeve"] == "PERPS":
                        mid = _perps_mid(conn, row["symbol"], row["position_id"])
                    else:
                        mid = _poly_clob_mid(row.get("token_id"))
                        if mid is None and status == "OPEN":
                            try:
                                lp = conn.execute("SELECT last_price FROM positions WHERE id=?", (row["position_id"],)).fetchone()
                                mid = float(lp[0]) if lp is not None and lp[0] is not None else None
                            except Exception:
                                mid = None
                if mid is None or not (float(mid) > 0):
                    continue
                bps, cents = signed_markout(row["sleeve"], row["side"], row["fill_price"], mid)
                updates["mid_" + tag] = float(mid)
                updates["markout_" + tag + "_bps"] = round(bps, 4)
                updates["markout_" + tag + "_cents"] = round(cents, 4)
                updates["captured_" + tag + "_at"] = _cst_str(now)
            merged = dict(row)
            merged.update(updates)
            finished = merged.get("mid_300s") is not None
            if not finished and now >= fill_ep + 300.0:
                # horizons that can no longer be captured (closed before horizon) -> finish
                missing_open = False
                for secs, tag in HORIZONS:
                    if merged.get("mid_" + tag) is None and not (done_ep is not None and done_ep < fill_ep + secs):
                        missing_open = True
                if not missing_open:
                    finished = True
            if not finished and now >= fill_ep + GIVE_UP_AFTER_S:
                finished = True
            if finished:
                updates["status"] = "DONE"
            if updates:
                sets = ", ".join("%s=?" % k for k in updates)
                conn.execute("UPDATE fill_markouts SET " + sets + " WHERE id=?", list(updates.values()) + [row["id"]])
                wrote += sum(1 for k in updates if k.startswith("mid_"))
        except Exception as e:
            _log("GB-79 markout capture error #%s: %s" % (row.get("id"), type(e).__name__))
    return wrote


# ------------------------------------------------------------------ BTC hourly cache
def refresh_btc_cache(path=None, days=45, fetch=None):
    """Fetch BTC 1h candles from Hyperliquid public API and write the local cache file.
    Only called from the desk background thread / deploy seeding, never from /api/state."""
    path = path or BTC_CACHE_PATH
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - int(days * 86400 * 1000)
    if fetch is None:
        import market
        fetch = lambda: market.hl_candles("BTC", "1h", start_ms, end_ms)  # noqa: E731
    data = fetch()
    if not isinstance(data, list) or not data:
        return False
    candles = []
    for c in data:
        try:
            candles.append([int(c["t"]), float(c["o"]), float(c["c"])])
        except Exception:
            continue
    if not candles:
        return False
    candles.sort()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"coin": "BTC", "interval": "1h", "updated_epoch": time.time(),
                   "updated_cst": _cst_str(time.time()), "candles": candles}, f)
    os.replace(tmp, path)
    return True


_BTC_MEM = {"mtime": None, "candles": None, "updated": None}


def load_btc_cache(path=None):
    path = path or BTC_CACHE_PATH
    try:
        mt = os.path.getmtime(path)
    except Exception:
        return None, None
    if _BTC_MEM["mtime"] == mt and _BTC_MEM["candles"] is not None and path == BTC_CACHE_PATH:
        return _BTC_MEM["candles"], _BTC_MEM["updated"]
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        candles = sorted((int(c[0]), float(c[1]), float(c[2])) for c in d.get("candles") or [])
        if path == BTC_CACHE_PATH:
            _BTC_MEM.update(mtime=mt, candles=candles, updated=d.get("updated_cst"))
        return candles, d.get("updated_cst")
    except Exception:
        return None, None


def btc_price_at(candles, epoch):
    """Linear interpolation between the 1h candle open and close containing epoch."""
    if not candles or epoch is None:
        return None
    ms = float(epoch) * 1000.0
    lo, hi = 0, len(candles) - 1
    if ms < candles[0][0]:
        return None
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if candles[mid][0] <= ms:
            lo = mid
        else:
            hi = mid - 1
    t, o, c = candles[lo]
    if ms > t + 3600000.0 + 1000.0:
        return None  # gap in cache
    frac = min(1.0, max(0.0, (ms - t) / 3600000.0))
    return o + (c - o) * frac


# ------------------------------------------------------------------ background loop (desk.py)
def background_loop(stop_event, connect_fn, interval=2.0):
    """Daemon loop: capture due markouts every ~2s and refresh BTC cache every ~15 min.
    Own SQLite connection per pass; every error is caught."""
    try:
        c = connect_fn()
        try:
            ensure_table(c)
            try:
                ensure_alo_table(c)
            except Exception as e2:
                _log("GB-84 alo telemetry table init error: %s" % type(e2).__name__)
        finally:
            c.close()
    except Exception as e:
        _log("GB-79 telemetry table init error: %s" % type(e).__name__)
    last_btc = 0.0
    _log("GB-79 quant telemetry thread started (markouts every %.0fs, BTC cache every %.0fs)" % (interval, BTC_REFRESH_SECONDS))
    while not stop_event.is_set():
        t0 = time.time()
        try:
            c = connect_fn()
            try:
                capture_due_markouts(c)
                try:  # GB-84: post-cancel missed-breakout markouts (measurement only)
                    capture_due_alo_markouts(c)
                except Exception as e2:
                    _log("GB-84 alo markout tracker error: %s" % type(e2).__name__)
            finally:
                c.close()
        except Exception as e:
            _log("GB-79 markout tracker error: %s" % type(e).__name__)
        if t0 - last_btc >= BTC_REFRESH_SECONDS or last_btc == 0.0:
            last_btc = t0
            try:
                if not refresh_btc_cache():
                    _log("GB-79 BTC hourly cache refresh returned no data")
            except Exception as e:
                _log("GB-79 BTC hourly cache refresh error: %s" % type(e).__name__)
        stop_event.wait(max(0.2, interval - (time.time() - t0)))


# ------------------------------------------------------------------ statistics
def _avg_ranks(xs):
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _pearson(a, b):
    n = len(a)
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return None
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    return cov / math.sqrt(va * vb)


def spearman(x, y, min_n=5):
    pairs = [(float(a), float(b)) for a, b in zip(x, y)
             if a is not None and b is not None and math.isfinite(float(a)) and math.isfinite(float(b))]
    n = len(pairs)
    if n < min_n:
        return {"n": n, "ic": None, "note": "insufficient sample (n < %d)" % min_n}
    r = _pearson(_avg_ranks([p[0] for p in pairs]), _avg_ranks([p[1] for p in pairs]))
    if r is None:
        return {"n": n, "ic": None, "note": "zero variance in signal or outcome"}
    return {"n": n, "ic": round(r, 4), "note": "ok"}


def ols(x, y):
    """y = alpha + beta * x. Returns dict or None when undefined."""
    n = len(x)
    if n < 3:
        return None
    mx, my = sum(x) / n, sum(y) / n
    sxx = sum((a - mx) ** 2 for a in x)
    if sxx <= 0:
        return None
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y))
    beta = sxy / sxx
    alpha = my - beta * mx
    sst = sum((b - my) ** 2 for b in y)
    sse = sum((b - (alpha + beta * a)) ** 2 for a, b in zip(x, y))
    r2 = (1.0 - sse / sst) if sst > 0 else None
    return {"n": n, "alpha": alpha, "beta": beta, "r_squared": r2}




# ======================================================================
# GB-90: connection-local, read-only separation of PAPER and LIVE ledgers.
# Temporary views shadow the main tables on this connection only. No stored
# row or main-database schema is changed.
# ======================================================================
_scope_local = threading.local()


def normalize_ledger_mode(v):
    return "LIVE" if str(v or "").strip().upper() == "LIVE" else "PAPER"


def parse_view_mode(v, default="PAPER"):
    if v is None or str(v).strip() == "":
        return default
    m = str(v).strip().upper()
    if m not in ("PAPER", "LIVE", "ALL"):
        raise ValueError("mode must be PAPER, LIVE or ALL")
    return m


def scoped_mode(conn):
    scopes = getattr(_scope_local, "scopes", None) or {}
    item = scopes.get(id(conn))
    if item is not None and item[0] is conn:
        return item[1]
    return None


def _sc_cols(conn, table):
    return [r[1] for r in conn.execute('PRAGMA main.table_info("%s")' % table).fetchall()]


def _sc_json(v):
    if isinstance(v, dict):
        return v
    try:
        d = json.loads(v or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def explicit_ledger_mode(d):
    """Explicit mode recorded in a dict/JSON metadata object, or None."""
    d = _sc_json(d)
    for k in ("mode", "ledger_mode", "trading_mode", "account_mode", "execution_mode", "desk_mode"):
        v = str(d.get(k) or "").strip().upper()
        if v in ("PAPER", "LIVE"):
            return v
    for k in ("metadata", "meta"):
        if isinstance(d.get(k), dict):
            v = explicit_ledger_mode(d[k])
            if v:
                return v
    return None


_SHARED_EVENTS = {"START", "RESTART", "RESTART_PLANNED", "RESTART_AFTER_CRASH", "MARKET_MODE", "DAY_ROLLOVER"}
_DEC_LIVE = re.compile(
    r"^(?:LIVE (?:maker fill|HIP-4|mode:|readiness blocked|perp order)|POLY_LIVE)"
    r"|\|\s*LIVE\s+(?:LONG|SHORT)\s+limit\b"
    r"|pnl\s+[+-]?[0-9.]+\s+USD\s+\(LIVE\)"
    r"|\[LIVE\]|\bmode=LIVE\b", re.I)


def _live_aux_ids(conn, tables, cols):
    """Classify auxiliary rows once. Returns {table: set(rowids that are LIVE)}."""
    live = {}
    pos = {}
    if "positions" in tables:
        pc0 = cols("positions")
        pm, sym, sleeve, opened, closed = [k if k in pc0 else "NULL"
                                          for k in ("mode", "symbol", "sleeve", "opened_at", "closed_at")]
        for r in conn.execute("SELECT id, %s, %s, %s, %s, %s FROM main.positions"
                              % (pm, sym, sleeve, opened, closed)):
            pos[r[0]] = {"mode": normalize_ledger_mode(r[1]), "symbol": r[2], "sleeve": r[3],
                         "opened_at": str(r[4] or "")[:19], "closed_at": str(r[5] or "")[:19]}
    live_pos = {pid: p for pid, p in pos.items() if p["mode"] == "LIVE"}

    def explicit(r):
        return normalize_ledger_mode(r.get("mode")) == "LIVE"

    # Orders: the orders table historically has no mode; ALO telemetry records it.
    alo_orders = {}
    if "alo_entry_telemetry" in tables and "order_id" in cols("alo_entry_telemetry"):
        ac = cols("alo_entry_telemetry")
        for r in conn.execute("SELECT * FROM main.alo_entry_telemetry"):
            d = dict(zip(ac, tuple(r)))
            pid = d.get("position_id")
            m = pos[pid]["mode"] if pid in pos else normalize_ledger_mode(d.get("mode"))
            if d.get("order_id") is not None:
                if m == "LIVE" or d.get("order_id") not in alo_orders:
                    alo_orders[d["order_id"]] = m

    live_poly = []
    if "prediction_poly_orders" in tables:
        pc = cols("prediction_poly_orders")
        cond = []
        if "live_order_id" in pc:
            cond.append("TRIM(COALESCE(live_order_id,'')) <> ''")
        if "mode" in pc:
            cond.append("UPPER(TRIM(COALESCE(mode,'')))='LIVE'")
        if cond:
            for r in conn.execute("SELECT * FROM main.prediction_poly_orders WHERE " + " OR ".join(cond)):
                live_poly.append(dict(zip(pc, tuple(r))))

    def poly_symbol(o):
        return "poly-%s-%s-%s" % (str(o.get("coin") or "").upper(), str(o.get("timeframe") or "").upper(),
                                  str(o.get("direction") or "").upper())

    order_keys = {(poly_symbol(o), str(o.get("created_at") or "")[:19]) for o in live_poly}
    cancel_keys = set()
    for o in live_poly:
        if str(o.get("status") or "").upper() in ("EXPIRED", "CANCELED", "CANCELLED") and o.get("status_epoch"):
            try:
                t = datetime.fromtimestamp(float(o["status_epoch"]), CST)
                for delta in (-1, 0, 1, 2):
                    cancel_keys.add((poly_symbol(o), (t + timedelta(seconds=delta)).strftime("%Y-%m-%d %H:%M:%S")))
            except Exception:
                pass

    def scan(table, where=None):
        c = cols(table)
        sql = "SELECT rowid AS _gb90_rid, * FROM main.%s" % table
        if where:
            sql += " WHERE " + where
        for r in conn.execute(sql):
            yield r[0], dict(zip(c, tuple(r)[1:]))

    if "orders" in tables:
        s = set()
        for rid, d in scan("orders"):
            m = explicit(d) or (not d.get("mode") and alo_orders.get(d.get("id")) == "LIVE")
            if m:
                s.add(rid)
        live["orders"] = s

    if "decisions" in tables:
        dc = cols("decisions")
        where = "instr(UPPER(COALESCE(reason,'')),'LIVE')>0 OR action='PENDING_L1'"
        if "mode" in dc:
            where += " OR UPPER(TRIM(COALESCE(mode,'')))='LIVE'"
        if live_poly:
            where += " OR action IN ('ORDER','CANCEL')"
        prior_live_scans = None
        if "events" in tables:
            for er in conn.execute("SELECT detail FROM main.events WHERE kind='POLY_MODE_CHANGE'"
                                   " AND detail LIKE '%live scans since%' ORDER BY id LIMIT 1"):
                mm = re.search(r"live scans since (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) until (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)",
                               str(er[0] or ""))
                if mm:
                    prior_live_scans = (mm.group(1), mm.group(2))
        if prior_live_scans:
            where = "(" + where + ") OR (sleeve='PREDICTION' AND action='SCAN')"
        s = set()
        for rid, d in scan("decisions", where):
            if "mode" in dc and d.get("mode"):
                if explicit(d):
                    s.add(rid)
                continue
            reason = str(d.get("reason") or "")
            if reason.startswith("[PAPER]"):
                continue
            action = str(d.get("action") or "").upper()
            key = (d.get("symbol"), str(d.get("created_at") or "")[:19])
            is_live = bool(_DEC_LIVE.search(reason)) or action == "PENDING_L1"
            if action == "ORDER" and key in order_keys:
                is_live = True
            if action == "CANCEL" and key in cancel_keys:
                is_live = True
            if (prior_live_scans and action == "SCAN" and d.get("sleeve") == "PREDICTION"
                    and prior_live_scans[0] <= str(d.get("created_at") or "")[:19] <= prior_live_scans[1]):
                is_live = True
            if is_live:
                s.add(rid)
        live["decisions"] = s

    if "queue_messages" in tables:
        qc = cols("queue_messages")
        where = "instr(COALESCE(payload_json,''),'LIVE')>0 OR instr(COALESCE(payload_json,''),'live')>0"
        if live_pos:
            where += " OR instr(COALESCE(payload_json,''),'position_id')>0"
        if "mode" in qc:
            where += " OR UPPER(TRIM(COALESCE(mode,'')))='LIVE'"
        s = set()
        for rid, d in scan("queue_messages", where):
            p = _sc_json(d.get("payload_json"))
            pid = p.get("position_id")
            if d.get("mode"):
                m = normalize_ledger_mode(d.get("mode"))
            elif isinstance(pid, int) and pid in pos:
                m = pos[pid]["mode"]
            else:
                m = explicit_ledger_mode(p) or "PAPER"
            if m == "LIVE":
                s.add(rid)
        live["queue_messages"] = s

    if "lessons" in tables:
        closed_live = {(p["symbol"], p["closed_at"]) for p in live_pos.values() if p["closed_at"]}
        s = set()
        lc = cols("lessons")
        if closed_live or "mode" in lc:
            for rid, d in scan("lessons"):
                if d.get("mode"):
                    is_live = explicit(d)
                else:
                    is_live = ((d.get("symbol"), str(d.get("created_at") or "")[:19]) in closed_live
                               or bool(re.search(r"\[LIVE\]|\bmode=LIVE\b", str(d.get("lesson") or ""))))
                if is_live:
                    s.add(rid)
        live["lessons"] = s

    if "events" in tables:
        s = set()
        for rid, d in scan("events"):
            kind = str(d.get("kind") or "").upper()
            detail = str(d.get("detail") or "")
            if d.get("mode"):
                is_live = explicit(d)
            else:
                is_live = (kind.startswith("LIVE_") or kind.startswith("POLY_LIVE_")
                           or kind.startswith("L1_APPROVAL") or kind.startswith("HIP4_LIVE")
                           or kind == "KILL_POLY_LIVE_CANCEL")
                if not is_live and kind == "MODE_CHANGE":
                    # Perps mode transitions that involve real money belong in the LIVE history too.
                    is_live = bool(re.search(r"(?:^|\s)LIVE\b", detail.split(" by ")[0]))
                if not is_live and kind not in _SHARED_EVENTS and not kind.startswith("PAPER"):
                    is_live = bool(re.search(r"\bmode=LIVE\b|\[LIVE\]|\(LIVE\)", detail))
                if not is_live and live_pos and not kind.startswith("PAPER"):
                    m = re.search(r"(?:position\s*#|PERPS\s*#|PREDICTION\s*#|MEMES\s*#)\s*(\d+)", detail, re.I)
                    if m and int(m.group(1)) in live_pos:
                        is_live = True
            if is_live:
                s.add(rid)
        live["events"] = s

    if "pending_approvals" in tables:
        s = set()
        for rid, d in scan("pending_approvals"):
            # L1 approvals are created only for real-money entries.
            m = explicit_ledger_mode(d) or explicit_ledger_mode(d.get("payload_json")) or "LIVE"
            if m == "LIVE":
                s.add(rid)
        live["pending_approvals"] = s
    return live


def scope_connection(conn, mode):
    """Restrict this connection to PAPER or LIVE using temporary read-only views."""
    mode = parse_view_mode(mode)
    if mode == "ALL":
        raise ValueError("a scoped connection requires PAPER or LIVE")
    scopes = getattr(_scope_local, "scopes", None)
    if scopes is None:
        scopes = _scope_local.scopes = {}
    prev = scopes.get(id(conn))
    if prev is not None and prev[0] is conn:
        for t in prev[2]:
            conn.execute('DROP VIEW IF EXISTS temp."%s"' % t)

    tables = {r[0] for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'").fetchall()}
    cache = {}

    def cols(t):
        if t not in cache:
            cache[t] = _sc_cols(conn, t)
        return cache[t]

    def norm(expr):
        return "(CASE WHEN UPPER(TRIM(COALESCE(%s,'')))='LIVE' THEN 'LIVE' ELSE 'PAPER' END)" % expr

    has_pos_mode = "positions" in tables and "mode" in cols("positions")

    def linked(alias="x", fallback="NULL"):
        if "positions" in tables:
            pm = norm("gp.mode") if has_pos_mode else "'PAPER'"
            return ("COALESCE((SELECT %s FROM main.positions gp WHERE gp.id=%s.position_id), %s)"
                    % (pm, alias, norm(fallback)))
        return norm(fallback)

    aux = _live_aux_ids(conn, tables, cols)
    created = []

    def add(table, expr, shared=None):
        if table not in tables:
            return
        c = cols(table)
        cond = "(%s)='%s'" % (expr, mode)
        if shared:
            cond = "(%s OR %s)" % (cond, shared)
        extra = ""
        if "mode" not in c:
            extra = ", (%s) AS mode" % expr
        conn.execute('CREATE TEMP VIEW "%s" AS SELECT x.*%s FROM main."%s" x WHERE %s'
                     % (table, extra, table, cond))
        created.append(table)

    if "positions" in tables:
        add("positions", norm("x.mode") if has_pos_mode else "'PAPER'")
    if "trades" in tables:
        tc = cols("trades")
        own = "x.mode" if "mode" in tc else "NULL"
        add("trades", linked("x", own) if "position_id" in tc else norm(own))

    for t in ("fill_markouts", "alo_entry_telemetry", "prediction_poly_positions", "prediction_fast_positions",
              "excluded_bug_positions", "poly_loss_streak_seen"):
        if t in tables and "position_id" in cols(t):
            own = "x.mode" if "mode" in cols(t) else "NULL"
            add(t, linked("x", own))

    if "prediction_poly_orders" in tables:
        pc = cols("prediction_poly_orders")
        parts = []
        if "live_order_id" in pc:
            parts.append("TRIM(COALESCE(x.live_order_id,''))<>''")
        if "mode" in pc:
            parts.append("UPPER(TRIM(COALESCE(x.mode,'')))='LIVE'")
        expr = "(CASE WHEN %s THEN 'LIVE' ELSE 'PAPER' END)" % (" OR ".join(parts) if parts else "0")
        add("prediction_poly_orders", expr)

    for t in ("paper_nights", "poly_4h_shadow_log", "hip3_shadow_log", "hip3_shadow_positions",
              "hip3_shadow_state", "pnl_adjustments"):
        if t in tables:
            add(t, norm("x.mode") if "mode" in cols(t) else "'PAPER'")

    for t, ids in aux.items():
        frozen = frozenset(ids)
        if not frozen:
            expr = "'PAPER'"
        else:
            fn = "gb90_aux_" + t

            def make(fs):
                return lambda rid: "LIVE" if rid in fs else "PAPER"
            conn.create_function(fn, 1, make(frozen))
            expr = "%s(x.rowid)" % fn
        shared = None
        if t == "events":
            names = ",".join("'%s'" % k for k in sorted(_SHARED_EVENTS))
            shared = "UPPER(COALESCE(x.kind,'')) IN (%s)" % names
            # Shared infrastructure events remain visible in every view and are labeled SYSTEM.
            if "mode" not in cols(t):
                expr = "(CASE WHEN %s THEN 'SYSTEM' ELSE (%s) END)" % (shared, expr)
                if mode == "PAPER":
                    pass
        add(t, expr, shared)

    scopes[id(conn)] = (conn, mode, created)
    return conn


def unscope_connection(conn):
    scopes = getattr(_scope_local, "scopes", None) or {}
    prev = scopes.pop(id(conn), None)
    if prev is not None and prev[0] is conn:
        try:
            for t in prev[2]:
                conn.execute('DROP VIEW IF EXISTS temp."%s"' % t)
        except Exception:
            pass

def _ledger_metric(fn):
    """Run one read-only metric over a single ledger. Default is PAPER."""
    import functools
    import inspect

    @functools.wraps(fn)
    def wrapped(conn, *args, mode=None, **kwargs):
        current = scoped_mode(conn)
        if mode is None:
            if current is not None:
                return fn(conn, *args, **kwargs)
            mode = "PAPER"
        mode = parse_view_mode(mode)
        if mode == "ALL":
            paper = wrapped(conn, *args, mode="PAPER", **kwargs)
            live = wrapped(conn, *args, mode="LIVE", **kwargs)
            return {"mode": "ALL", "separated": True, "by_mode": {"PAPER": paper, "LIVE": live}}
        if current == mode:
            return fn(conn, *args, **kwargs)
        # Use a separate connection when possible? The caller's connection is reused and restored.
        scope_connection(conn, mode)
        try:
            return fn(conn, *args, **kwargs)
        finally:
            unscope_connection(conn)
            if current is not None:
                scope_connection(conn, current)
    return wrapped



# ------------------------------------------------------------------ reporting metrics
def _excluded(conn):
    try:
        import db
        return set(db.excluded_bug_ids(conn))
    except Exception:
        try:
            if _has(conn, "excluded_bug_positions"):
                return set(r[0] for r in conn.execute("SELECT position_id FROM excluded_bug_positions"))
        except Exception:
            pass
        return set()


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, tuple(r))) for r in cur.fetchall()]


def _clean_closed(conn, sleeve):
    ex = _excluded(conn)
    out = []
    for r in _rows(conn, "SELECT id, symbol, side, opened_at, closed_at, filled_at, entry_price, size_usd, pnl_usd"
                         " FROM positions WHERE status='CLOSED' AND sleeve=?", (sleeve,)):
        if r["id"] in ex:
            continue
        if not r["size_usd"] or float(r["size_usd"]) <= 0:
            continue
        r["ret"] = float(r["pnl_usd"] or 0.0) / float(r["size_usd"])
        out.append(r)
    return out


@_ledger_metric
def markout_summary(conn):
    out = {"total": 0, "pending": 0, "done": 0, "by_sleeve": {}}
    if not _has(conn, "fill_markouts"):
        out["note"] = "fill_markouts table not created yet"
        return out
    rows = _rows(conn, "SELECT * FROM fill_markouts")
    out["total"] = len(rows)
    out["pending"] = sum(1 for r in rows if r["status"] == "PENDING")
    out["done"] = sum(1 for r in rows if r["status"] == "DONE")
    for sl in ("PERPS", "PREDICTION"):
        sub = [r for r in rows if r["sleeve"] == sl]
        d = {"rows": len(sub), "pending": sum(1 for r in sub if r["status"] == "PENDING"),
             "done": sum(1 for r in sub if r["status"] == "DONE")}
        for secs, tag in HORIZONS:
            vals_bps = [r["markout_%s_bps" % tag] for r in sub if r["markout_%s_bps" % tag] is not None]
            vals_c = [r["markout_%s_cents" % tag] for r in sub if r["markout_%s_cents" % tag] is not None]
            key = "5m" if secs == 300 else tag
            d["n_" + key] = len(vals_bps)
            d["avg_%s_bps" % key] = round(sum(vals_bps) / len(vals_bps), 3) if vals_bps else None
            if sl == "PREDICTION":
                d["avg_%s_cents" % key] = round(sum(vals_c) / len(vals_c), 3) if vals_c else None
            if vals_bps:
                d["picked_off_%s" % key] = sum(1 for v in vals_bps if v < 0)
        out["by_sleeve"][sl] = d
    out["note"] = "positive markout = mid moved in our favour after the fill; negative = picked off"
    return out


_RE_P = re.compile(r"\bp=([0-9]*\.?[0-9]+)")
_RE_MAJ = re.compile(r"majority\s+(\d+)\s*/\s*(\d+)")
_RE_CLOB = re.compile(r"CLOB pressure\s+([+-]?[0-9]*\.?[0-9]+)")
_RE_FILLED = re.compile(r"filled -> position #(\d+)")


@_ledger_metric
def information_coefficient(conn):
    res = {}
    # ---- Polymarket
    poly = _clean_closed(conn, "PREDICTION")
    ret_by_id = {r["id"]: r["ret"] for r in poly}
    order_by_pid = {}
    if _has(conn, "prediction_poly_orders"):
        for o in _rows(conn, "SELECT * FROM prediction_poly_orders WHERE status='FILLED'"):
            m = _RE_FILLED.search(str(o.get("note") or ""))
            if m:
                order_by_pid[int(m.group(1))] = o
    xs_e, ys_e, xs_s, ys_s = [], [], [], []
    for pid, ret in ret_by_id.items():
        o = order_by_pid.get(pid)
        if not o:
            continue
        if o.get("edge") is not None:
            xs_e.append(o["edge"]); ys_e.append(ret)
        if o.get("stressed_edge") is not None:
            xs_s.append(o["stressed_edge"]); ys_s.append(ret)
    res["poly_edge"] = spearman(xs_e, ys_e)
    res["poly_stressed_edge"] = spearman(xs_s, ys_s)
    # CLOB pressure from the ORDER decision text (not stored as a column)
    xs_c, ys_c, xs_al, ys_al = [], [], [], []
    if _has(conn, "decisions") and order_by_pid:
        decs = _rows(conn, "SELECT created_at, symbol, reason FROM decisions WHERE sleeve='PREDICTION' AND action='ORDER'"
                           " AND reason LIKE '%CLOB pressure%'")
        by_key = {}
        for d in decs:
            by_key.setdefault((d["symbol"], str(d["created_at"])[:19]), d["reason"])
        pos_sym = {}
        for r in _rows(conn, "SELECT id, symbol FROM positions WHERE sleeve='PREDICTION'"):
            pos_sym[r["id"]] = r["symbol"]
        for pid, ret in ret_by_id.items():
            o = order_by_pid.get(pid)
            if not o:
                continue
            reason = by_key.get((pos_sym.get(pid), str(o.get("created_at"))[:19]))
            if reason is None:
                continue
            m = _RE_CLOB.search(reason)
            if not m:
                continue
            cp = float(m.group(1))
            xs_c.append(cp); ys_c.append(ret)
            direction = str(o.get("direction") or "").upper()
            al = cp if direction.startswith("UP") else -cp
            xs_al.append(al); ys_al.append(ret)
    res["poly_clob_pressure"] = spearman(xs_c, ys_c)
    res["poly_clob_pressure"]["note"] += "; raw CLOB pressure as logged (+ = bullish UP)"
    res["poly_clob_pressure_aligned"] = spearman(xs_al, ys_al)
    res["poly_clob_pressure_aligned"]["note"] += "; pressure signed toward the bought side (UP: +, DOWN: -)"
    # ---- Perps entry vote scores from TRADE decision text
    perps = _clean_closed(conn, "PERPS")
    xs_p, ys_p, xs_m, ys_m = [], [], [], []
    if _has(conn, "decisions"):
        tds = _rows(conn, "SELECT created_at, symbol, reason FROM decisions WHERE sleeve='PERPS' AND action='TRADE'")
        idx = {}
        for d in tds:
            idx.setdefault((d["symbol"], str(d["created_at"])[:19]), d["reason"])
        for r in perps:
            reason = idx.get((r["symbol"], str(r["filled_at"] or r["opened_at"])[:19]))
            if reason is None:
                continue
            mp = _RE_P.search(reason)
            if mp:
                xs_p.append(float(mp.group(1))); ys_p.append(r["ret"])
            mm = _RE_MAJ.search(reason)
            if mm and float(mm.group(2)) > 0:
                xs_m.append(float(mm.group(1)) / float(mm.group(2))); ys_m.append(r["ret"])
    res["perps_vote_confidence_p"] = spearman(xs_p, ys_p)
    res["perps_vote_confidence_p"]["note"] += "; entry vote probability p= from the TRADE decision"
    res["perps_vote_majority_share"] = spearman(xs_m, ys_m)
    res["perps_vote_majority_share"]["note"] += "; majority votes / active votes at entry"
    res["outcome"] = "realized return = pnl_usd / size_usd; clean closed trades only (excluded_bug_positions skipped)"
    return res


@_ledger_metric
def perps_alpha_beta(conn, candles=None, cache_path=None):
    out = {"n": 0, "beta_to_btc": None, "alpha_per_trade_pct": None, "r_squared": None,
           "total_perps_pnl_usd": None, "btc_beta_pnl_usd": None, "alpha_pnl_usd": None}
    perps = _clean_closed(conn, "PERPS")
    out["clean_closed_perps"] = len(perps)
    updated = None
    if candles is None:
        candles, updated = load_btc_cache(cache_path)
    out["btc_cache_updated_cst"] = updated
    if not candles:
        out["note"] = "BTC hourly cache not available"
        out["total_perps_pnl_usd"] = round(sum(float(r["pnl_usd"] or 0.0) for r in perps), 4)
        return out
    xs, ys, sizes, pnls = [], [], [], []
    for r in perps:
        t0 = parse_cst(r["filled_at"] or r["opened_at"])
        t1 = parse_cst(r["closed_at"])
        p0 = btc_price_at(candles, t0)
        p1 = btc_price_at(candles, t1)
        if p0 is None or p1 is None or p0 <= 0:
            continue
        xs.append(p1 / p0 - 1.0)
        ys.append(r["ret"])
        sizes.append(float(r["size_usd"]))
        pnls.append(float(r["pnl_usd"] or 0.0))
    out["n"] = len(xs)
    out["total_perps_pnl_usd"] = round(sum(pnls), 4)
    fit = ols(xs, ys)
    if fit is None:
        out["note"] = "undefined: n < 3 or zero BTC-return variance"
        return out
    beta, alpha = fit["beta"], fit["alpha"]
    beta_pnl = sum(s * beta * x for s, x in zip(sizes, xs))
    out.update({
        "beta_to_btc": round(beta, 4),
        "alpha_per_trade_pct": round(alpha * 100.0, 4),
        "r_squared": round(fit["r_squared"], 4) if fit["r_squared"] is not None else None,
        "btc_beta_pnl_usd": round(beta_pnl, 4),
        "alpha_pnl_usd": round(sum(pnls) - beta_pnl, 4),
        "note": "OLS r_trade = alpha + beta * r_btc over each trade's [fill, close] window; "
                "BTC price linearly interpolated from 1h candles; alpha_pnl = total - beta component "
                "(intercept + residuals)",
    })
    return out


def compute_quant_metrics(conn, mode=None):
    current = scoped_mode(conn)
    selected = parse_view_mode(mode) if mode is not None else (current or "PAPER")
    if selected == "ALL":
        paper = compute_quant_metrics(conn, mode="PAPER")
        live = compute_quant_metrics(conn, mode="LIVE")
        out = {"measurement_only": True, "mode": "ALL", "separated": True,
               "by_mode": {"PAPER": paper, "LIVE": live}}
        return out
    changed = current != selected
    if changed:
        scope_connection(conn, selected)
    try:
        out = {"measurement_only": True, "mode": selected}
        for key, fn in (("fill_markouts", markout_summary), ("information_coefficient", information_coefficient),
                        ("perps_alpha_beta", perps_alpha_beta), ("alo_fill_telemetry", alo_fill_summary),
                        ("poly_clob_fill_telemetry", poly_clob_fill_summary)):
            try:
                out[key] = fn(conn)
            except Exception as e:
                out[key] = {"error": type(e).__name__}
        return out
    finally:
        if changed:
            unscope_connection(conn)
            if current is not None:
                scope_connection(conn, current)


# ======================================================================
# GB-84: live Alo / passive maker entry fill-rate & missed-breakout telemetry
# Measurement ONLY. Every function swallows its own errors; nothing here places,
# cancels, blocks or sizes orders.
# ======================================================================
ALO_SCHEMA = """
CREATE TABLE IF NOT EXISTS alo_entry_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER,
    position_id INTEGER,
    quote_epoch REAL NOT NULL,
    quote_time_cst TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    mode TEXT,
    tif TEXT DEFAULT 'Alo',
    limit_price REAL,
    mid_at_quote REAL,
    size_usd REAL,
    drift_mult REAL,
    outcome TEXT NOT NULL,
    outcome_epoch REAL,
    outcome_time_cst TEXT,
    latency_ms REAL,
    note TEXT,
    mid_60s REAL, missed_60s_bps REAL, captured_60s_at TEXT,
    mid_300s REAL, missed_300s_bps REAL, captured_300s_at TEXT,
    markout_status TEXT DEFAULT 'PENDING'
)
"""
ALO_HORIZONS = ((60, "60s"), (300, "300s"))
ALO_UNFILLED = ("CANCELED", "EXPIRED", "REJECTED")


def ensure_alo_table(conn):
    conn.execute(ALO_SCHEMA)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alo_entry_order ON alo_entry_telemetry(order_id)")


def record_alo_attempt(conn, order_id, symbol, side, mode, limit_price, mid_at_quote, outcome,
                       quote_epoch=None, outcome_epoch=None, size_usd=None, position_id=None,
                       drift_mult=None, note=None, tif="Alo"):
    """Log one Perps passive entry attempt outcome. Never raises. Returns row id or None."""
    try:
        ensure_alo_table(conn)
        oc = str(outcome or "").upper()
        if oc == "CANCELLED":
            oc = "CANCELED"
        if oc not in ("FILLED",) + ALO_UNFILLED:
            oc = "CANCELED"
        now = time.time()
        qe = float(quote_epoch) if quote_epoch else now
        oe = float(outcome_epoch) if outcome_epoch else now
        lat = max(0.0, (oe - qe) * 1000.0)
        cur = conn.execute(
            "INSERT INTO alo_entry_telemetry (order_id, position_id, quote_epoch, quote_time_cst, symbol, side, mode,"
            " tif, limit_price, mid_at_quote, size_usd, drift_mult, outcome, outcome_epoch, outcome_time_cst,"
            " latency_ms, note, markout_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(order_id) if order_id is not None else None,
             int(position_id) if position_id is not None else None,
             qe, _cst_str(qe), str(symbol), str(side or "").upper(), str(mode or "").upper() or None, tif,
             float(limit_price) if limit_price is not None else None,
             float(mid_at_quote) if mid_at_quote is not None else None,
             float(size_usd) if size_usd is not None else None,
             float(drift_mult) if drift_mult is not None else None,
             oc, oe, _cst_str(oe), round(lat, 1), note,
             "PENDING" if oc in ALO_UNFILLED else "N/A"))
        return cur.lastrowid
    except Exception as e:
        _log("GB-84 alo telemetry record error: %s" % type(e).__name__)
        return None


def missed_breakout_bps(side, ref_price, mid_later):
    """Signed bps the market moved in the trade's intended direction after an unfilled
    passive entry. Positive = price ran away in our favour (missed breakout)."""
    ref_price = float(ref_price)
    mid_later = float(mid_later)
    if str(side).upper() == "SHORT":
        return (ref_price - mid_later) / ref_price * 10000.0
    return (mid_later - ref_price) / ref_price * 10000.0


def _symbol_mid(symbol):
    try:
        if _MIDS_GETTER is not None:
            mids, ts = _MIDS_GETTER()
            v = (mids or {}).get(symbol)
            if v is not None and ts and time.time() - float(ts) < 30.0 and float(v) > 0:
                return float(v)
    except Exception:
        pass
    return None


def capture_due_alo_markouts(conn, now=None, price_fn=None):
    """Capture +60s / +5m mid after unfilled (canceled/expired/rejected) attempts.
    price_fn(symbol) -> mid or None (tests inject it). Returns captures written."""
    now = time.time() if now is None else float(now)
    if not _has(conn, "alo_entry_telemetry"):
        return 0
    try:
        cols = [d[0] for d in conn.execute("SELECT * FROM alo_entry_telemetry LIMIT 0").description]
        rows = conn.execute("SELECT * FROM alo_entry_telemetry WHERE markout_status='PENDING'").fetchall()
    except Exception as e:
        _log("GB-84 alo markout read error: %s" % type(e).__name__)
        return 0
    wrote = 0
    for raw in rows:
        row = dict(zip(cols, tuple(raw)))
        try:
            base_ep = float(row["outcome_epoch"] or row["quote_epoch"])
            updates = {}
            mid = None
            fetched = False
            for secs, tag in ALO_HORIZONS:
                if row.get("mid_" + tag) is not None or now < base_ep + secs:
                    continue
                if not fetched:
                    fetched = True
                    mid = price_fn(row["symbol"]) if price_fn is not None else _symbol_mid(row["symbol"])
                if mid is None or not (float(mid) > 0):
                    continue
                ref = row.get("mid_at_quote") or row.get("limit_price")
                updates["mid_" + tag] = float(mid)
                if ref and float(ref) > 0:
                    updates["missed_" + tag + "_bps"] = round(missed_breakout_bps(row["side"], ref, mid), 4)
                updates["captured_" + tag + "_at"] = _cst_str(now)
            merged = dict(row)
            merged.update(updates)
            if merged.get("mid_60s") is not None and merged.get("mid_300s") is not None:
                updates["markout_status"] = "DONE"
            elif now >= base_ep + 300.0 + GIVE_UP_AFTER_S:
                updates["markout_status"] = "DONE"
            if updates:
                sets = ", ".join("%s=?" % k for k in updates)
                conn.execute("UPDATE alo_entry_telemetry SET " + sets + " WHERE id=?",
                             list(updates.values()) + [row["id"]])
                wrote += sum(1 for k in updates if k.startswith("mid_"))
        except Exception as e:
            _log("GB-84 alo markout capture error #%s: %s" % (row.get("id"), type(e).__name__))
    return wrote


@_ledger_metric
def alo_fill_summary(conn):
    out = {"measurement_only": True, "attempts": 0, "filled": 0, "canceled": 0, "expired": 0, "rejected": 0,
           "fill_rate_pct": None, "cancel_rate_pct": None, "unfilled": 0,
           "avg_missed_breakout_60s_bps": None, "avg_missed_breakout_300s_bps": None,
           "missed_breakout_60s_n": 0, "missed_breakout_300s_n": 0, "by_symbol": {}}
    if not _has(conn, "alo_entry_telemetry"):
        out["note"] = "alo_entry_telemetry not created yet"
        return out
    rows = _rows(conn, "SELECT symbol, outcome, missed_60s_bps, missed_300s_bps FROM alo_entry_telemetry")
    m60, m300 = [], []
    for r in rows:
        oc = str(r["outcome"] or "").upper()
        out["attempts"] += 1
        key = {"FILLED": "filled", "CANCELED": "canceled", "EXPIRED": "expired", "REJECTED": "rejected"}.get(oc)
        if key:
            out[key] += 1
        bs = out["by_symbol"].setdefault(r["symbol"], {"attempts": 0, "filled": 0, "unfilled": 0})
        bs["attempts"] += 1
        if oc == "FILLED":
            bs["filled"] += 1
        elif oc in ALO_UNFILLED:
            bs["unfilled"] += 1
            if r["missed_60s_bps"] is not None:
                m60.append(float(r["missed_60s_bps"]))
            if r["missed_300s_bps"] is not None:
                m300.append(float(r["missed_300s_bps"]))
    n = out["attempts"]
    out["unfilled"] = out["canceled"] + out["expired"] + out["rejected"]
    if n:
        out["fill_rate_pct"] = round(100.0 * out["filled"] / n, 2)
        out["cancel_rate_pct"] = round(100.0 * (out["canceled"] + out["expired"]) / n, 2)
    if m60:
        out["avg_missed_breakout_60s_bps"] = round(sum(m60) / len(m60), 3)
        out["missed_breakout_60s_n"] = len(m60)
    if m300:
        out["avg_missed_breakout_300s_bps"] = round(sum(m300) / len(m300), 3)
        out["missed_breakout_300s_n"] = len(m300)
    out["note"] = ("fill/cancel rates over logged Perps passive (Alo) entry attempts; cancel rate counts "
                   "CANCELED + EXPIRED (timeout); missed-breakout bps = signed move of mid vs mid at quote "
                   "in the intended direction after an unfilled attempt (positive = ran away without us)")
    return out


# ======================================================================
# GB-85: read-only Polymarket CLOB maker fill-rate telemetry over
# prediction_poly_orders. Measurement ONLY: SELECT statements only, never
# creates tables, never places/cancels/sizes orders, never calls the network.
# ======================================================================
def _poly_norm_coin(v):
    return str(v or "?").upper()


def _poly_norm_tf(v):
    return str(v or "?").lower()


def _poly_bucket():
    return {"orders": 0, "filled": 0, "expired": 0, "canceled_other": 0, "pending": 0, "fill_rate_pct": None}


def _poly_rate(b):
    done = b["filled"] + b["expired"] + b["canceled_other"]
    b["fill_rate_pct"] = round(100.0 * b["filled"] / done, 2) if done else None
    return b


def _poly_resolution_winners(conn):
    """condition_id -> winning direction ('UP'/'DOWN') inferred ONLY from positions on the same
    Polymarket condition that settled by official resolution ('Polymarket window settled -> $1.00/$0.00').
    Early exits (TP / SL), manual settles and open positions are NOT treated as resolutions."""
    winners = {}
    conflict = set()
    if not (_has(conn, "prediction_poly_positions") and _has(conn, "positions")):
        return winners
    try:
        rows = _rows(conn,
                     "SELECT pp.condition_id, pp.direction, pp.position_id, p.exit_reason"
                     " FROM prediction_poly_positions pp JOIN positions p ON p.id = pp.position_id"
                     " WHERE UPPER(p.status)='CLOSED' AND p.exit_reason LIKE 'Polymarket window settled -> $%'")
    except Exception:
        return winners
    ex = _excluded(conn)
    for r in rows:
        cid = r.get("condition_id")
        if not cid:
            continue
        try:
            if int(r.get("position_id")) in ex:
                continue
        except Exception:
            pass
        reason = str(r.get("exit_reason") or "")
        d = str(r.get("direction") or "").upper()
        if d not in ("UP", "DOWN"):
            continue
        if "settled -> $1.00" in reason:
            w = d
        elif "settled -> $0.00" in reason:
            w = "DOWN" if d == "UP" else "UP"
        else:
            continue
        if cid in winners and winners[cid] != w:
            conflict.add(cid)
        winners[cid] = w
    for cid in conflict:
        winners.pop(cid, None)
    return winners


@_ledger_metric
def poly_clob_fill_summary(conn):
    """Read-only summary of Polymarket maker orders: totals, fill rate, breakdown by coin and
    timeframe, and missed-fill tracking on EXPIRED orders (resolved in the missed bet's direction
    only when the DB records an official resolution for that market; never fabricated)."""
    out = {"measurement_only": True, "total_orders": 0, "filled": 0, "expired": 0, "canceled_other": 0,
           "pending": 0, "fill_rate_pct": None, "by_coin": {}, "by_timeframe": {}, "by_coin_timeframe": {},
           "expired_by_reason": {},
           "missed_fills": {"expired": 0, "resolved": 0, "resolved_in_missed_direction": 0,
                            "resolved_against_missed_direction": 0, "unresolved": 0,
                            "missed_winner_rate_pct": None, "avg_expired_limit_px": None,
                            "avg_spread": None, "spread_recorded": False}}
    if not _has(conn, "prediction_poly_orders"):
        out["note"] = "prediction_poly_orders table not present"
        return out
    try:
        rows = _rows(conn, "SELECT id, coin, timeframe, direction, condition_id, limit_px, status, note"
                           " FROM prediction_poly_orders")
    except Exception as e:
        out["error"] = type(e).__name__
        return out
    expired_rows = []
    for r in rows:
        st = str(r.get("status") or "").upper()
        coin = _poly_norm_coin(r.get("coin"))
        tf = _poly_norm_tf(r.get("timeframe"))
        if st == "FILLED":
            key = "filled"
        elif st == "EXPIRED":
            key = "expired"
        elif st == "PENDING":
            key = "pending"
        else:
            key = "canceled_other"
        out["total_orders"] += 1
        out[key] += 1
        for d, k in ((out["by_coin"], coin), (out["by_timeframe"], tf),
                     (out["by_coin_timeframe"], "%s %s" % (coin, tf))):
            b = d.setdefault(k, _poly_bucket())
            b["orders"] += 1
            b[key] += 1
        if st == "EXPIRED":
            expired_rows.append(r)
            why = str(r.get("note") or "unknown")
            out["expired_by_reason"][why] = out["expired_by_reason"].get(why, 0) + 1
    for d in (out["by_coin"], out["by_timeframe"], out["by_coin_timeframe"]):
        for b in d.values():
            _poly_rate(b)
    done = out["filled"] + out["expired"] + out["canceled_other"]
    out["fill_rate_pct"] = round(100.0 * out["filled"] / done, 2) if done else None
    out["expired_rate_pct"] = round(100.0 * out["expired"] / done, 2) if done else None

    mf = out["missed_fills"]
    mf["expired"] = len(expired_rows)
    px = [float(r["limit_px"]) for r in expired_rows if r.get("limit_px") is not None]
    if px:
        mf["avg_expired_limit_px"] = round(sum(px) / len(px), 4)
    winners = _poly_resolution_winners(conn) if expired_rows else {}
    for r in expired_rows:
        w = winners.get(r.get("condition_id"))
        d = str(r.get("direction") or "").upper()
        if w is None or d not in ("UP", "DOWN"):
            mf["unresolved"] += 1
            continue
        mf["resolved"] += 1
        if w == d:
            mf["resolved_in_missed_direction"] += 1
        else:
            mf["resolved_against_missed_direction"] += 1
    if mf["resolved"]:
        mf["missed_winner_rate_pct"] = round(100.0 * mf["resolved_in_missed_direction"] / mf["resolved"], 2)
    mf["note"] = ("resolution counted only when a position on the same condition_id settled by official "
                  "Polymarket resolution; otherwise the expired order is 'unresolved' (spread is not stored "
                  "on prediction_poly_orders, so avg_spread is null)")
    out["note"] = ("fill rate = FILLED / (FILLED + EXPIRED + canceled/other); PENDING orders excluded from the "
                   "rate. Polymarket guard cancels are recorded with status EXPIRED.")
    return out


def get_summary(conn, mode=None):
    """Alias of compute_quant_metrics (includes alo_fill_telemetry and poly_clob_fill_telemetry)."""
    return compute_quant_metrics(conn, mode=mode)
