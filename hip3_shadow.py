"""GB-75: HIP-3 US-session trend strategy, SHADOW ONLY, 2-day test (Mon 2026-12-28 and Tue 2026-12-29 CST).

Mirrors /workspace/web3_backtests/hip3_uniswap_backtest/hip3_backtest.py (strategy 'trend', session 'us')
restricted to xyz:SP500, xyz:XYZ100, xyz:NVDA, xyz:CL.

Safety contract:
- Never places, cancels or signs any order. Only public read-only Hyperliquid /info calls.
- Writes ONLY to hip3_shadow_positions, hip3_shadow_log and hip3_shadow_state.
- Never reads or writes positions, orders, trades or desk_state.
- Every public entry point swallows exceptions; network calls have short timeouts.
"""
import datetime as dt
import json
import statistics as st
import time
import urllib.request

CST = dt.timezone(dt.timedelta(hours=-6))
HOUR_MS = 3600000

MARKETS = ("xyz:SP500", "xyz:XYZ100", "xyz:NVDA", "xyz:CL")   # priority order = backtest HIP3 order
DEX = "xyz"
NOTIONAL = 250.0
MAX_POS = 3
TAKER_FEE = 0.00009          # 0.045% base taker x (1 + deployerFeeScale 1.0) x 0.1 growth mode = 0.009%
SLIP_BUFFER = 0.0001         # 1 bp extra slippage / stop-fill buffer per side
SPREAD_BPS = {"xyz:SP500": 0.14, "xyz:XYZ100": 0.36, "xyz:NVDA": 0.71, "xyz:CL": 0.25}  # live book, backtest snapshot
N_BREAK = 48                 # breakout channel (hours)
M_EXIT = 24                  # exit channel (hours)
ATR_N = 14
INIT_STOP_ATR = 2.0
TRAIL_ATR = 3.0

TEST_DATES = (dt.date(2026, 12, 28), dt.date(2026, 12, 29))
TEST_END_DATE = TEST_DATES[-1]
SESSION_CLOSE_HOUR = 15      # flatten at the open of the 15:00 CST bar
HOLIDAYS = {dt.date(2026, 11, 26), dt.date(2026, 12, 25)}
HALF_DAYS = {dt.date(2026, 11, 27), dt.date(2026, 12, 24)}

TICK_SECONDS = 60.0
HTTP_TIMEOUT = 5.0
HISTORY_HOURS = 24 * 12      # warm-up for EMA50 / ATR / 48h channel
API = "https://api.hyperliquid.xyz/info"


# ------------------------------------------------------------------ helpers
def cst(ms):
    return dt.datetime.fromtimestamp(ms / 1000.0, CST)


def fmt(ms):
    return cst(ms).strftime("%Y-%m-%d %H:%M:%S")


def in_session_bar(t_open):
    """Same as backtest: hourly bar fully inside the US cash session (opens 09:00..14:00 CST on a weekday)."""
    d = cst(t_open)
    if d.weekday() >= 5 or d.date() in HOLIDAYS:
        return False
    end_h = 12 if d.date() in HALF_DAYS else SESSION_CLOSE_HOUR
    return d.hour >= 9 and d.hour < end_h


def entries_allowed(t_open):
    """Entry at the open of bar t_open: only on the two test dates and only for session bars."""
    return cst(t_open).date() in TEST_DATES and in_session_bar(t_open)


def session_close_bar(t_open):
    """Backtest session-close condition evaluated on bar t_open (exit at its open)."""
    d = cst(t_open)
    if d.weekday() >= 5 or d.date() in HOLIDAYS:
        return True
    return (not in_session_bar(t_open)) and d.hour >= SESSION_CLOSE_HOUR


def past_test_end(now_ms):
    d = cst(now_ms)
    return d.date() > TEST_END_DATE or (d.date() == TEST_END_DATE and d.hour >= SESSION_CLOSE_HOUR)


def fee_rate(c):
    return TAKER_FEE


def slip_rate(c):
    return SPREAD_BPS.get(c, 1.0) / 2.0 / 1e4 + SLIP_BUFFER


def side_cost(c):
    return fee_rate(c) + slip_rate(c)


def trade_costs(c, entry, exit_px):
    """(fees, slippage) in USD, charged on entry notional + exit notional, exactly like backtest cost split."""
    mult = NOTIONAL * (1.0 + exit_px / entry)
    return fee_rate(c) * mult, slip_rate(c) * mult


# ------------------------------------------------------------------ indicators (identical to hip3_backtest.indicators)
def indicators(bars):
    n = len(bars)
    close = [b["c"] for b in bars]
    tr = [bars[0]["h"] - bars[0]["l"]]
    for i in range(1, n):
        tr.append(max(bars[i]["h"] - bars[i]["l"], abs(bars[i]["h"] - close[i - 1]), abs(bars[i]["l"] - close[i - 1])))
    atr = [None] * n
    if n >= 14:
        a = sum(tr[:14]) / 14
        atr[13] = a
        for i in range(14, n):
            a = (a * 13 + tr[i]) / 14
            atr[i] = a

    def ema(p):
        e = [None] * n
        if n < p:
            return e
        k = 2 / (p + 1)
        s = sum(close[:p]) / p
        e[p - 1] = s
        for i in range(p, n):
            s = close[i] * k + s * (1 - k)
            e[i] = s
        return e
    return dict(atr=atr, e20=ema(20), e50=ema(50))


def sig_trend(bars, I, i, N=N_BREAK):
    if i < max(N, 60) or I["atr"][i] is None or I["e20"][i] is None or I["e50"][i] is None:
        return 0
    hh = max(b["h"] for b in bars[i - N:i])
    ll = min(b["l"] for b in bars[i - N:i])
    cl = bars[i]["c"]
    if cl > hh and I["e20"][i] > I["e50"][i]:
        return 1
    if cl < ll and I["e20"][i] < I["e50"][i]:
        return -1
    return 0


# ------------------------------------------------------------------ storage
def ensure_tables(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS hip3_shadow_positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        entry_time TEXT NOT NULL,
        entry_ms INTEGER NOT NULL,
        entry_price REAL NOT NULL,
        exit_time TEXT,
        exit_ms INTEGER,
        exit_price REAL,
        size_usd REAL NOT NULL,
        qty REAL NOT NULL,
        gross_pnl_usd REAL,
        fees_usd REAL,
        slippage_usd REAL,
        funding_usd REAL NOT NULL DEFAULT 0,
        net_pnl_usd REAL,
        exit_reason TEXT,
        status TEXT NOT NULL DEFAULT 'OPEN',
        stop_price REAL,
        ext_price REAL,
        exit_next_open TEXT,
        atr_entry REAL,
        last_mark REAL,
        last_mark_ms INTEGER,
        funded_through_ms INTEGER,
        shadow_only INTEGER NOT NULL DEFAULT 1,
        created_at TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS hip3_shadow_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        created_ms INTEGER NOT NULL,
        kind TEXT NOT NULL,
        test_phase TEXT,
        feed_ok INTEGER,
        symbols_ok TEXT,
        last_closed_bar TEXT,
        open_positions INTEGER,
        closed_positions INTEGER,
        net_pnl_usd REAL,
        detail TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS hip3_shadow_state (
        k TEXT PRIMARY KEY,
        v TEXT
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hip3_shadow_log_ms ON hip3_shadow_log (created_ms)")


def _get(conn, k, default=None):
    r = conn.execute("SELECT v FROM hip3_shadow_state WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def _set(conn, k, v):
    conn.execute("INSERT INTO hip3_shadow_state (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (k, None if v is None else str(v)))


def _phase(now_ms):
    d = cst(now_ms).date()
    if d < TEST_DATES[0]:
        return "PRE_TEST"
    if d in TEST_DATES and not past_test_end(now_ms):
        return "ACTIVE"
    return "COMPLETE" if _complete_flag else "POST_TEST"


_complete_flag = False


# ------------------------------------------------------------------ public API (read-only)
def _post(body, timeout=HTTP_TIMEOUT):
    req = urllib.request.Request(API, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def fetch_market_data(now_ms, timeout=HTTP_TIMEOUT):
    """Returns dict(candles={sym:[bars]}, funding={sym:{hour:rate}}, mids={sym:px}, symbols_ok=[...], errors=[...])."""
    out = dict(candles={}, funding={}, mids={}, marks={}, symbols_ok=[], errors=[])
    try:
        m = _post({"type": "metaAndAssetCtxs", "dex": DEX}, timeout)
        names = [u["name"] for u in m[0]["universe"]]
        for s in MARKETS:
            if s in names:
                out["symbols_ok"].append(s)
                try:
                    out["marks"][s] = float(m[1][names.index(s)]["markPx"])
                except Exception:
                    pass
    except Exception as e:
        out["errors"].append("meta:%s" % type(e).__name__)
    try:
        mids = _post({"type": "allMids", "dex": DEX}, timeout)
        for s in MARKETS:
            if mids.get(s) is not None:
                out["mids"][s] = float(mids[s])
    except Exception as e:
        out["errors"].append("mids:%s" % type(e).__name__)
    start = now_ms - HISTORY_HOURS * HOUR_MS
    for s in MARKETS:
        try:
            cs = _post({"type": "candleSnapshot", "req": {"coin": s, "interval": "1h", "startTime": start, "endTime": now_ms}}, timeout)
            bars = [dict(t=int(x["t"]), o=float(x["o"]), h=float(x["h"]), l=float(x["l"]), c=float(x["c"])) for x in cs]
            bars.sort(key=lambda b: b["t"])
            out["candles"][s] = bars
        except Exception as e:
            out["errors"].append("candles %s:%s" % (s, type(e).__name__))
        try:
            fh = _post({"type": "fundingHistory", "coin": s, "startTime": start}, timeout)
            out["funding"][s] = {int(x["time"]) // HOUR_MS: float(x["fundingRate"]) for x in fh}
        except Exception as e:
            out["errors"].append("funding %s:%s" % (s, type(e).__name__))
            out["funding"][s] = {}
    return out


# ------------------------------------------------------------------ engine
class Engine:
    """Bar-by-bar replay identical to hip3_backtest.run('trend','us', coins=MARKETS), persisted in SQLite."""

    def __init__(self, conn, candles, funding):
        self.conn = conn
        self.bars = {c: candles.get(c) or [] for c in MARKETS}
        self.fund = {c: funding.get(c) or {} for c in MARKETS}
        self.ind = {c: indicators(self.bars[c]) if self.bars[c] else None for c in MARKETS}
        self.idx = {c: {b["t"]: i for i, b in enumerate(self.bars[c])} for c in MARKETS}

    # positions
    def open_positions(self):
        rows = self.conn.execute("SELECT * FROM hip3_shadow_positions WHERE status='OPEN' ORDER BY id").fetchall()
        return {r["symbol"]: dict(r) for r in rows}

    def entered_on(self, t):
        return {r[0] for r in self.conn.execute("SELECT symbol FROM hip3_shadow_positions WHERE entry_ms=?", (t,))}

    def _funding(self, p, t):
        if p.get("funded_through_ms") is not None and p["funded_through_ms"] >= t:
            return
        p["funded_through_ms"] = t
        self.conn.execute("UPDATE hip3_shadow_positions SET funded_through_ms=? WHERE id=?", (t, p["id"]))
        fr = self.fund.get(p["symbol"], {}).get(t // HOUR_MS, 0.0)
        side = 1 if p["side"] == "LONG" else -1
        p["funding_usd"] = (p["funding_usd"] or 0.0) + (-side * fr * NOTIONAL)
        self.conn.execute("UPDATE hip3_shadow_positions SET funding_usd=? WHERE id=?", (p["funding_usd"], p["id"]))

    def _close(self, p, t, px, reason, now_ms):
        side = 1 if p["side"] == "LONG" else -1
        gross = side * (px / p["entry_price"] - 1.0) * NOTIONAL
        fees, slip = trade_costs(p["symbol"], p["entry_price"], px)
        net = gross - fees - slip + (p["funding_usd"] or 0.0)
        self.conn.execute("""UPDATE hip3_shadow_positions SET status='CLOSED', exit_time=?, exit_ms=?, exit_price=?,
            gross_pnl_usd=?, fees_usd=?, slippage_usd=?, net_pnl_usd=?, exit_reason=? WHERE id=?""",
                          (fmt(t), t, px, gross, fees, slip, net, reason, p["id"]))
        self.log_event(now_ms, "EXIT", "%s %s exit %.8g at %s reason=%s net=%.4f" % (
            p["symbol"], p["side"], px, fmt(t), reason, net))

    def _open(self, c, s, t, px, atr, now_ms):
        stop = px - INIT_STOP_ATR * atr if s == 1 else px + INIT_STOP_ATR * atr
        cur = self.conn.execute("""INSERT INTO hip3_shadow_positions (symbol, side, entry_time, entry_ms, entry_price,
            size_usd, qty, funding_usd, status, stop_price, ext_price, atr_entry, shadow_only, created_at)
            VALUES (?,?,?,?,?,?,?,?, 'OPEN', ?, ?, ?, 1, ?)""",
                                (c, "LONG" if s == 1 else "SHORT", fmt(t), t, px, NOTIONAL, NOTIONAL / px, 0.0,
                                 stop, px, atr, fmt(now_ms)))
        self.log_event(now_ms, "ENTRY", "%s %s entry %.8g at %s stop %.8g size $%.0f" % (
            c, "LONG" if s == 1 else "SHORT", px, fmt(t), stop, NOTIONAL))
        return dict(self.conn.execute("SELECT * FROM hip3_shadow_positions WHERE id=?", (cur.lastrowid,)).fetchone())

    def log_event(self, now_ms, kind, detail):
        self.conn.execute("""INSERT INTO hip3_shadow_log (created_at, created_ms, kind, test_phase, detail)
            VALUES (?,?,?,?,?)""", (fmt(now_ms), now_ms, kind, None, detail))

    def _save_state(self, p):
        self.conn.execute("UPDATE hip3_shadow_positions SET stop_price=?, ext_price=?, exit_next_open=? WHERE id=?",
                          (p["stop_price"], p["ext_price"], p["exit_next_open"], p["id"]))

    def manage_bar(self, c, p, i, t, now_ms, partial=False):
        """Manage open position p of coin c on bar i (open t). partial=True: bar still forming, only
        open-price exits and stop touches so far; no funding/trailing/close-based signals. Returns True if closed."""
        b = self.bars[c][i]
        I = self.ind[c]
        side = 1 if p["side"] == "LONG" else -1
        self._funding(p, t)
        exit_px = None
        reason = None
        if side == 1 and b["l"] <= p["stop_price"]:
            exit_px = min(b["o"], p["stop_price"])
            reason = "stop"
        elif side == -1 and b["h"] >= p["stop_price"]:
            exit_px = max(b["o"], p["stop_price"])
            reason = "stop"
        if exit_px is None and p["exit_next_open"]:
            exit_px = b["o"]
            reason = p["exit_next_open"]
        if exit_px is None and session_close_bar(t):
            exit_px = b["o"]
            reason = "session_close"
        if exit_px is not None:
            self._close(p, t, exit_px, reason, now_ms)
            return True
        if partial:
            return False
        atr = I["atr"][i]
        if atr is not None:
            if side == 1:
                p["ext_price"] = max(p["ext_price"], b["h"])
                p["stop_price"] = max(p["stop_price"], p["ext_price"] - TRAIL_ATR * atr)
            else:
                p["ext_price"] = min(p["ext_price"], b["l"])
                p["stop_price"] = min(p["stop_price"], p["ext_price"] + TRAIL_ATR * atr)
        if i >= M_EXIT:
            if side == 1 and b["c"] < min(x["l"] for x in self.bars[c][i - M_EXIT:i]):
                p["exit_next_open"] = "donchian_exit"
            if side == -1 and b["c"] > max(x["h"] for x in self.bars[c][i - M_EXIT:i]):
                p["exit_next_open"] = "donchian_exit"
        self._save_state(p)
        return False

    def entry_bar_check(self, c, p, i, now_ms, partial=False):
        """Entry bar itself: stop checked intrabar after entry; trailing updated on the bar close."""
        b = self.bars[c][i]
        side = 1 if p["side"] == "LONG" else -1
        atr = p["atr_entry"]
        exit_px = None
        if side == 1 and b["l"] <= p["stop_price"]:
            exit_px = p["stop_price"]
        if side == -1 and b["h"] >= p["stop_price"]:
            exit_px = p["stop_price"]
        if exit_px is not None:
            self._close(p, b["t"], exit_px, "stop", now_ms)
            return True
        if partial:
            return False
        if side == 1:
            p["ext_price"] = b["h"]
            p["stop_price"] = max(p["stop_price"], p["ext_price"] - TRAIL_ATR * atr)
        else:
            p["ext_price"] = b["l"]
            p["stop_price"] = min(p["stop_price"], p["ext_price"] + TRAIL_ATR * atr)
        self._save_state(p)
        return False

    def entries(self, t, now_ms, partial=False):
        if not entries_allowed(t):
            return
        pos = self.open_positions()
        already = self.entered_on(t)
        cands = []
        for c in MARKETS:
            if c in pos or c in already:
                continue
            i = self.idx[c].get(t)
            if i is None or i == 0:
                continue
            s = sig_trend(self.bars[c], self.ind[c], i - 1)
            if s != 0:
                cands.append((c, s, i))
        for c, s, i in cands:
            if len(self.open_positions()) >= MAX_POS:
                break
            b = self.bars[c][i]
            atr = self.ind[c]["atr"][i - 1]
            if atr is None:
                continue
            p = self._open(c, s, t, b["o"], atr, now_ms)
            self._funding(p, t)
            self.entry_bar_check(c, p, i, now_ms, partial=partial)

    def process_closed_bar(self, t, now_ms):
        pos = self.open_positions()
        for c in MARKETS:
            p = pos.get(c)
            if p is None:
                continue
            i = self.idx[c].get(t)
            if i is None:
                continue
            if p["entry_ms"] == t:
                # opened earlier at this bar's open: funding already applied, finish the entry-bar close update
                self.entry_bar_check(c, p, i, now_ms, partial=False)
                continue
            if p["entry_ms"] > t:
                continue
            self.manage_bar(c, p, i, t, now_ms, partial=False)
        self.entries(t, now_ms, partial=False)

    def process_forming_bar(self, t, now_ms):
        pos = self.open_positions()
        for c in MARKETS:
            p = pos.get(c)
            if p is None:
                continue
            i = self.idx[c].get(t)
            if i is None:
                continue
            if p["entry_ms"] == t:
                self.entry_bar_check(c, p, i, now_ms, partial=True)
                continue
            if p["entry_ms"] > t:
                continue
            self.manage_bar(c, p, i, t, now_ms, partial=True)
        self.entries(t, now_ms, partial=True)

    def flatten_all(self, now_ms, marks, reason):
        for c, p in self.open_positions().items():
            px = marks.get(c)
            if px is None and self.bars[c]:
                px = self.bars[c][-1]["c"]
            if px is None:
                px = p["last_mark"] or p["entry_price"]
            self._close(p, now_ms, float(px), reason, now_ms)


def _row_factory(conn):
    import sqlite3
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row


def step(conn, data, now_ms):
    """Advance the shadow engine using already-fetched data. Returns summary dict."""
    global _complete_flag
    _row_factory(conn)
    ensure_tables(conn)
    eng = Engine(conn, data.get("candles") or {}, data.get("funding") or {})
    # common closed-bar timeline: bars whose close time <= now, present for the reference market set
    closed = set()
    forming = None
    for c in MARKETS:
        for b in eng.bars[c]:
            if b["t"] + HOUR_MS <= now_ms:
                closed.add(b["t"])
            elif b["t"] <= now_ms:
                forming = b["t"] if forming is None else min(forming, b["t"])
    cursor = _get(conn, "last_closed_bar_ms")
    if cursor is None:
        # first run: start from the latest closed bar; never replay history as shadow trades
        cursor = max(closed) if closed else None
        if cursor is not None:
            _set(conn, "last_closed_bar_ms", cursor)
    else:
        cursor = int(cursor)
    if cursor is not None:
        for t in sorted(x for x in closed if x > cursor):
            eng.process_closed_bar(t, now_ms)
            _set(conn, "last_closed_bar_ms", t)
            cursor = t
    if forming is not None and cursor is not None and forming > cursor:
        eng.process_forming_bar(forming, now_ms)
    marks = dict(data.get("mids") or {})
    for k, v in (data.get("marks") or {}).items():
        marks.setdefault(k, v)
    for c, p in eng.open_positions().items():
        if c in marks:
            conn.execute("UPDATE hip3_shadow_positions SET last_mark=?, last_mark_ms=? WHERE id=?", (marks[c], now_ms, p["id"]))
    if past_test_end(now_ms):
        if eng.open_positions():
            eng.flatten_all(now_ms, marks, "test_end_flatten")
        if _get(conn, "test_complete") != "1":
            _set(conn, "test_complete", "1")
            _set(conn, "test_complete_at", fmt(now_ms))
    _complete_flag = _get(conn, "test_complete") == "1"
    opens = eng.open_positions()
    n_closed, net = conn.execute("SELECT COUNT(*), COALESCE(SUM(net_pnl_usd),0) FROM hip3_shadow_positions WHERE status='CLOSED'").fetchone()
    return dict(open=len(opens), closed=n_closed, net=net, last_closed=cursor, phase=_phase(now_ms))


_last_tick = 0.0


def tick(conn, now_ms=None, fetch=None, force=False):
    """Rate-limited shadow tick. Never raises. Returns a small status dict."""
    global _last_tick
    try:
        now = time.time()
        if not force and now - _last_tick < TICK_SECONDS:
            return {"skipped": "rate_limited"}
        _last_tick = now
        now_ms = int(now * 1000) if now_ms is None else int(now_ms)
        _row_factory(conn)
        ensure_tables(conn)
        data = (fetch or fetch_market_data)(now_ms)
        errors = list(data.get("errors") or [])
        have = [c for c in MARKETS if data.get("candles", {}).get(c)]
        if not have:
            conn.execute("""INSERT INTO hip3_shadow_log (created_at, created_ms, kind, test_phase, feed_ok, symbols_ok, detail)
                VALUES (?,?,?,?,?,?,?)""", (fmt(now_ms), now_ms, "SCAN", None, 0, ",".join(data.get("symbols_ok") or []),
                                            "feed unavailable: " + "; ".join(errors)))
            return {"ok": False, "errors": errors}
        summary = step(conn, data, now_ms)
        conn.execute("""INSERT INTO hip3_shadow_log (created_at, created_ms, kind, test_phase, feed_ok, symbols_ok,
            last_closed_bar, open_positions, closed_positions, net_pnl_usd, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                     (fmt(now_ms), now_ms, "SCAN", summary["phase"], 1 if len(have) == len(MARKETS) else 0,
                      ",".join(data.get("symbols_ok") or []),
                      fmt(summary["last_closed"]) if summary["last_closed"] else None,
                      summary["open"], summary["closed"], summary["net"],
                      ("errors: " + "; ".join(errors)) if errors else "ok"))
        summary["ok"] = True
        return summary
    except Exception as e:
        try:
            ensure_tables(conn)
            ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
            conn.execute("""INSERT INTO hip3_shadow_log (created_at, created_ms, kind, feed_ok, detail) VALUES (?,?,?,?,?)""",
                         (fmt(ms), ms, "ERROR", 0, "%s: %s" % (type(e).__name__, str(e)[:200])))
        except Exception:
            pass
        return {"ok": False, "error": type(e).__name__}
