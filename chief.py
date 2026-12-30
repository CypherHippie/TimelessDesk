"""CHIEF: Telegram reporting and owner commands ONLY.
This module never imports market/exchange/wallet code and never connects to any
exchange. It only talks to the Telegram Bot API and to db.sqlite.

Reports are sent as Telegram HTML (<b>/<i>/<code>) with every dynamic value
passed through html.escape, so market questions or reasons containing <, > or &
can never break the formatting.
"""
import html
import os
import re
import sqlite3
import threading
import time
import traceback
from datetime import datetime

import requests

import db
import killswitch
import macro_calendar
import scorecard
import risk

BASE = os.path.dirname(os.path.abspath(__file__))
BTN_KILL = "KILL_SWITCH"
BTN_REFRESH = "REFRESH_STATUS"
BTN_POSITIONS = "SHOW_POSITIONS"
BTN_POLY = "SHOW_POLYMARKET"
BTN_TRADES = "SHOW_TRADES"
BTN_SCORECARD = "SHOW_SCORECARD"
BTN_MODE = "SHOW_MODE"

RETIRED_AGENTS = ("PREDICT_FAST",)  # retired Polymarket 5m/15m scanner; ignore its old heartbeat row
AGENT_ORDER = ["HOUND", "VAULT", "FLASH", "SHADOW", "ALARM", "CASHOUT", "ECHO", "CHIEF", "BRAIN", "PREDICT"]
AGENT_STALE_SECONDS = 180       # a heartbeat older than this is reported as stale
TG_LIMIT = 4096
SAFE_LEN = 3900                 # keep a margin under Telegram's limit
SLEEVES = ("PERPS", "MEMES", "PREDICTION")


def _load_env():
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


# ------------------------------------------------------------------ formatting
def e(v):
    """Escape any dynamic value for Telegram HTML."""
    return html.escape("" if v is None else str(v), quote=False)


def _f(v):
    try:
        return None if v is None else float(v)
    except Exception:
        return None


def money(v, signed=False):
    v = _f(v)
    if v is None:
        return "unknown"
    if signed:
        return ("+$" if v >= 0 else "-$") + "{:,.2f}".format(abs(v))
    return ("-$" if v < 0 else "$") + "{:,.2f}".format(abs(v))


def pct(v, digits=2):
    v = _f(v)
    if v is None:
        return "unknown"
    return ("%+." + str(digits) + "f%%") % v


def price(v):
    v = _f(v)
    if v is None:
        return "unknown"
    a = abs(v)
    if a >= 1000:
        return "$" + "{:,.2f}".format(v)
    if a >= 1:
        return "$" + "{:,.4f}".format(v).rstrip("0").rstrip(".")
    return "$%.6f" % v


def cents(v):
    v = _f(v)
    return "—" if v is None else "%.1f¢" % (v * 100)


def big(v):
    v = _f(v)
    if v is None:
        return "—"
    if abs(v) >= 1_000_000:
        return "$%.1fM" % (v / 1_000_000)
    if abs(v) >= 1000:
        return "$%.1fk" % (v / 1000)
    return "$%.0f" % v


def short(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: max(0, n - 1)].rstrip() + "…"


def parse_local(s):
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
    except Exception:
        return None


def pause_active(pause_until, now=None):
    """True only if pause_until is set AND strictly in the future."""
    pu = parse_local(pause_until)
    if pu is None:
        return False
    return (now or db.now_local()) < pu


def hhmm(s):
    s = str(s or "")
    return s[11:19] if len(s) >= 19 else s


def age_txt(seconds):
    if seconds is None:
        return "unknown"
    seconds = max(0, int(seconds))
    if seconds < 90:
        return "%ds ago" % seconds
    if seconds < 5400:
        return "%dm ago" % (seconds // 60)
    return "%dh ago" % (seconds // 3600)


def poly_hold_to_expiry():
    """GB-41: Polymarket HOLD_TO_EXPIRY flag, read from prediction_poly.py source (no import,
    so CHIEF still never loads exchange/wallet code)."""
    try:
        with open(os.path.join(BASE, "prediction_poly.py"), encoding="utf-8") as f:
            m = re.search(r"^HOLD_TO_EXPIRY\s*=\s*(True|False)", f.read(), re.M)
        if m:
            return m.group(1) == "True"
    except Exception:
        pass
    return False


def migrate_chief_cursors(conn):
    """GB-41: split the legacy shared 'CHIEF' queue cursor into 'CHIEF_ALERTS' and
    'CHIEF_APPROVALS', then delete the legacy row so it cannot pin queue pruning.
    New cursors start where a new consumer would (5-minute lookback) but never behind
    what the legacy cursor had already delivered."""
    old = conn.execute("SELECT last_id FROM queue_cursors WHERE consumer='CHIEF'").fetchone()
    tail = conn.execute("SELECT COALESCE(MAX(id),0) AS m FROM queue_messages WHERE created_epoch < ?",
                        (time.time() - 300,)).fetchone()["m"]
    start = tail if old is None else max(tail, int(old["last_id"]))
    for name in ("CHIEF_ALERTS", "CHIEF_APPROVALS"):
        conn.execute("INSERT OR IGNORE INTO queue_cursors (consumer, last_id) VALUES (?,?)", (name, start))
    if old is not None:
        conn.execute("DELETE FROM queue_cursors WHERE consumer='CHIEF'")
    # GB-56: hourly daytime status report slot ("YYYY-MM-DD HH"); additive column, nothing else changes
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(desk_state)")}
        if "last_hourly_report" not in cols:
            conn.execute("ALTER TABLE desk_state ADD COLUMN last_hourly_report TEXT")
    except sqlite3.OperationalError:
        pass  # another process added it at the same moment


def norm_sleeve(s):
    s = (s or "").upper()
    if s in ("MEME", "MEMES"):
        return "MEMES"
    return s


def sleeve_label(s):
    return "MEME" if s == "MEMES" else s


def frac(p):
    f = p.get("remaining_frac")
    return 1.0 if f is None else f


def unrealized(p):
    """Mark-to-market PnL of an open position from DB fields (last_price)."""
    try:
        if p.get("last_price") is None or not p.get("entry_price"):
            return None
        sgn = 1 if p["side"] == "LONG" else -1
        gross = sgn * (p["last_price"] / p["entry_price"] - 1.0) * (p["size_usd"] or 0) * frac(p)
        return (p.get("realized_usd") or 0.0) + gross
    except Exception:
        return None


FAST_SYMBOL_RE = re.compile(r"^[A-Z0-9]+-(5M|15M)-(UP|DOWN)$")


def is_fast(p):
    return bool(FAST_SYMBOL_RE.match(str(p.get("symbol") or "")))


def pred_outcome(p):
    sym = p.get("symbol") or ""
    fm = FAST_SYMBOL_RE.match(sym)
    if fm:
        return "Up" if fm.group(2) == "UP" else "Down"
    if sym.endswith("]") and "[" in sym:
        return sym[sym.rfind("[") + 1:-1]
    return p.get("side") or ""


# ------------------------------------------------------------------ read-only DB snapshot
def ro_connect(path=None):
    """Read-only connection (WAL-safe) with a short timeout."""
    from urllib.parse import quote
    p = os.path.abspath(path or db.DB_PATH).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p  # Windows drive path -> file:///C:/...
    conn = sqlite3.connect("file:" + quote(p) + "?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=3000")
    return conn


def _table(conn, name):
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
    except Exception:
        return False


def _rows(conn, sql, args=()):
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except sqlite3.Error:
        return []


def _one(conn, sql, args=(), default=None):
    try:
        r = conn.execute(sql, args).fetchone()
        return default if r is None else r[0]
    except sqlite3.Error:
        return default


def snapshot(path=None):
    """One read-only snapshot of everything the reports need. Missing optional
    tables (prediction_markets / prediction_scan) are handled gracefully."""
    conn = ro_connect(path)
    try:
        now = time.time()
        today = db.now_local().strftime("%Y-%m-%d")
        st_row = conn.execute("SELECT * FROM desk_state WHERE id=1").fetchone()
        st = dict(st_row) if st_row else {}
        opens = _rows(conn, "SELECT * FROM positions WHERE status='OPEN' ORDER BY id")
        for p in opens:
            p["unrealized_usd"] = unrealized(p)
            if p.get("sleeve") == "PREDICTION":
                q = None
                note = _one(conn, "SELECT note FROM trades WHERE position_id=? AND kind='LIMIT_FILL' ORDER BY id LIMIT 1",
                            (p["id"],))
                if note and " | " in note:
                    parts = note.split(" | ")
                    if len(parts) >= 2:
                        q = parts[1].strip()
                if not q and _table(conn, "prediction_markets") and p.get("entry_mint_sig"):
                    q = _one(conn, "SELECT question FROM prediction_markets WHERE condition_id=? LIMIT 1",
                             (p["entry_mint_sig"],))
                p["question"] = q
        closed = _rows(conn, "SELECT * FROM positions WHERE status='CLOSED'" + db.excluded_bug_clause(conn)
                       + " ORDER BY COALESCE(closed_at,'') DESC, id DESC")  # GB-71
        closed_today = [p for p in closed if str(p.get("closed_at") or "").startswith(today)]
        wins_total = sum(1 for p in closed if (p.get("pnl_usd") or 0) > 0)
        wins_today = sum(1 for p in closed_today if (p.get("pnl_usd") or 0) > 0)
        recent_closed = []
        for p in closed[:8]:
            ex = _rows(conn, "SELECT price, kind FROM trades WHERE position_id=? AND kind!='LIMIT_FILL' ORDER BY id DESC LIMIT 1",
                       (p["id"],))
            p["exit_price"] = ex[0]["price"] if ex else p.get("last_price")
            p["exit_kind"] = ex[0]["kind"] if ex else None
            if p.get("sleeve") == "PREDICTION":
                note = _one(conn, "SELECT note FROM trades WHERE position_id=? AND kind='LIMIT_FILL' ORDER BY id LIMIT 1",
                            (p["id"],))
                p["question"] = note.split(" | ")[1].strip() if note and " | " in note and len(note.split(" | ")) >= 2 else None
            recent_closed.append(p)
        beats = {r["agent"]: r for r in _rows(conn, "SELECT * FROM agent_heartbeats")}
        agents = []
        for name in AGENT_ORDER + sorted(a for a in beats if a not in AGENT_ORDER and a not in RETIRED_AGENTS):
            r = beats.get(name)
            if r is None:
                agents.append({"agent": name, "ok": False, "why": "no heartbeat yet", "age": None})
                continue
            age = now - r["last_beat_epoch"] if r.get("last_beat_epoch") else None
            ok = age is not None and age <= AGENT_STALE_SECONDS and (r.get("status") or "OK") == "OK"
            why = ""
            if not ok:
                if (r.get("status") or "OK") != "OK":
                    why = "%s%s" % (r.get("status"), (" " + short(r.get("detail"), 40)) if r.get("detail") else "")
                else:
                    why = "stale, last beat " + age_txt(age)
            agents.append({"agent": name, "ok": ok, "why": why, "age": age, "status": r.get("status")})
        pm, scan = [], None
        if _table(conn, "prediction_markets"):
            pm = _rows(conn, "SELECT * FROM prediction_markets ORDER BY rank")
        if _table(conn, "prediction_scan"):
            s = _rows(conn, "SELECT * FROM prediction_scan WHERE id=1")
            if s:
                scan = s[0]
                scan["age_s"] = now - scan["scanned_epoch"] if scan.get("scanned_epoch") else None
        try:
            _sc = scorecard.compute_scorecard(conn, mode="active")
        except Exception:
            _sc = None
        nights = _rows(conn, "SELECT * FROM paper_nights ORDER BY night") if _table(conn, "paper_nights") else []
        orders_open = _one(conn, "SELECT COUNT(*) FROM orders WHERE status='OPEN'", default=0) if _table(conn, "orders") else 0
        snap = {
            "st": st, "today": today, "opens": opens, "closed": closed, "closed_today": closed_today,
            "wins_total": wins_total, "wins_today": wins_today, "recent_closed": recent_closed,
            "agents": agents, "pm": pm, "scan": scan, "nights": nights, "orders_open": orders_open,
            "now": now, "scorecard": _sc,
            "runtime_mode": db.get_runtime_mode(conn),
            "entries_paused": db.get_entries_paused(conn),
            "weekly_pnl": db.weekly_realized_pnl_pct(conn),
            "macro_blackout": macro_calendar.in_macro_blackout(),
        }
        try:
            _gb92_attach(conn, snap)
        except Exception:
            snap["gb92"] = {"active": False}
        return snap
    finally:
        conn.close()


# ------------------------------------------------------------------ GB-92: LIVE (real money) vs PAPER (simulated) split
def _gb92_is_live(p):
    return str(p.get("mode") or "PAPER").strip().upper() == "LIVE"


def _gb92_poly_wallet():
    """Read-only pUSD balance from the local dashboard's cached ledger. Never raises, never blocks long."""
    import json as _json
    import urllib.request
    try:
        with urllib.request.urlopen(GB59_DASH_URL, timeout=3) as r:
            led = (_json.loads(r.read().decode("utf-8")) or {}).get("poly_live_ledger") or {}
        v = led.get("wallet_pusd")
        return None if v is None else float(v)
    except Exception:
        return None


def _gb92_attach(conn, snap):
    """Split positions into LIVE and PAPER ledgers. When LIVE is armed or has any LIVE
    activity, the legacy lists (opens/closed/...) become PAPER-only so no report mixes
    real-money and simulated numbers; otherwise nothing changes."""
    st = snap["st"]
    opens_all = snap["opens"]
    closed_all = snap["closed"]
    live_open = [p for p in opens_all if _gb92_is_live(p)]
    live_closed = [p for p in closed_all if _gb92_is_live(p)]
    perps_live = (st.get("mode") or "").upper() == "LIVE"
    poly_live = (st.get("poly_mode") or "").upper() == "LIVE"
    orders = []
    if _table(conn, "prediction_poly_orders"):
        cols = {r[1] for r in conn.execute("PRAGMA table_info(prediction_poly_orders)")}
        conds = []
        if "live_order_id" in cols:
            conds.append("(live_order_id IS NOT NULL AND TRIM(live_order_id) <> '')")
        if "mode" in cols:
            conds.append("UPPER(COALESCE(mode,''))='LIVE'")
        if conds:
            orders = _rows(conn, "SELECT * FROM prediction_poly_orders WHERE " + " OR ".join(conds) + " ORDER BY id DESC")
    appr = []
    if perps_live and _table(conn, "pending_approvals"):
        nows = db.now_local()
        for a in _rows(conn, "SELECT * FROM pending_approvals WHERE status='PENDING' ORDER BY id"):
            ex = parse_local(a.get("expires_at"))
            if ex is None or ex > nows:
                appr.append(a)
    active = perps_live or poly_live or bool(live_open) or bool(live_closed) or bool(orders)
    g = {"active": active, "perps_live": perps_live, "poly_live": poly_live,
         "live_open": live_open, "live_closed": live_closed, "poly_orders": orders, "approvals": appr,
         "wallet_pusd": None}
    snap["gb92"] = g
    if not active:
        return
    if poly_live:
        g["wallet_pusd"] = _gb92_poly_wallet()
    today = snap["today"]
    paper_open = [p for p in opens_all if not _gb92_is_live(p)]
    paper_closed = [p for p in closed_all if not _gb92_is_live(p)]
    pct_ = [p for p in paper_closed if str(p.get("closed_at") or "").startswith(today)]
    snap["opens"] = paper_open
    snap["closed"] = paper_closed
    snap["closed_today"] = pct_
    snap["wins_total"] = sum(1 for p in paper_closed if (p.get("pnl_usd") or 0) > 0)
    snap["wins_today"] = sum(1 for p in pct_ if (p.get("pnl_usd") or 0) > 0)
    snap["recent_closed"] = [p for p in snap["recent_closed"] if not _gb92_is_live(p)]


def _gb92_on(snap):
    return bool((snap.get("gb92") or {}).get("active"))


def _gb92_pnl_sum(ps, key):
    vals = [p.get(key) for p in ps if p.get(key) is not None]
    return sum(vals) if vals or not ps else None


def _gb92_pos_short(p):
    if p.get("sleeve") == "PREDICTION":
        return "#%s %s" % (p.get("id"), short(p.get("symbol") or "", 40))
    return "#%s %s %s" % (p.get("id"), p.get("symbol"), p.get("side"))


def gb92_live_block(snap, detail=False):
    """Compact LIVE (real-money) section: Hyperliquid Perps LIVE and Polymarket LIVE."""
    g = snap.get("gb92") or {}
    if not g.get("active"):
        return []
    st = snap["st"]
    today = snap.get("today") or ""
    L = ["🔴 <b>LIVE · real money</b>"]
    # --- Hyperliquid Perps LIVE
    lo = [p for p in g["live_open"] if norm_sleeve(p.get("sleeve")) != "PREDICTION"]
    lc = [p for p in g["live_closed"] if norm_sleeve(p.get("sleeve")) != "PREDICTION"]
    lct = [p for p in lc if str(p.get("closed_at") or "").startswith(today)]
    state = "ARMED" if g["perps_live"] else "OFF"
    if g["perps_live"] and st.get("live_paused"):
        state = "ARMED · ⏸ PAUSED"
    leq = _f(st.get("live_equity_usd"))
    L.append("⚡ <b>Hyperliquid Perps LIVE</b>: <b>%s</b> · max %s · equity <b>%s</b> · %s" % (
        state, money(_f(st.get("live_max_usd")) or 0.0), money(leq) if leq is not None else "unknown",
        e(st.get("live_level") or "L1")))
    if not lo and not lc:
        L.append("  No LIVE Perps positions or trades yet.")
    else:
        u = _gb92_pnl_sum(lo, "unrealized_usd")
        L.append("  Open <b>%d</b> · unrealized <b>%s</b> · closed today %d (realized %s) · realized total %s" % (
            len(lo), "unknown" if u is None else money(u, True), len(lct),
            money(sum((p.get("pnl_usd") or 0) for p in lct), True),
            money(sum((p.get("pnl_usd") or 0) for p in lc), True)))
        for p in lo[:6]:
            u1 = p.get("unrealized_usd")
            L.append("  • <b>%s</b> · %s · %s → %s · <b>%s</b>" % (
                e(_gb92_pos_short(p)), money((p.get("size_usd") or 0) * frac(p)), price(p.get("entry_price")),
                price(p.get("last_price")), "PnL unknown" if u1 is None else money(u1, True)))
        if detail:
            for p in lc[:3]:
                pnl = p.get("pnl_usd") or 0
                L.append("  %s closed <b>%s</b> · <b>%s</b> · %s" % (
                    "✅" if pnl > 0 else "🔻", e(_gb92_pos_short(p)), money(pnl, True), e(hhmm(p.get("closed_at"))[:5])))
    ap = g.get("approvals") or []
    if ap:
        L.append("  ⏳ L1 approvals waiting for your tap: <b>%d</b> (%s)" % (
            len(ap), e(", ".join("%s %s %s" % (a.get("side"), a.get("symbol"), money(a.get("size_usd"))) for a in ap[:4]))
            + (" …" if len(ap) > 4 else "")))
    # --- Polymarket LIVE
    po = [p for p in g["live_open"] if norm_sleeve(p.get("sleeve")) == "PREDICTION"]
    pc = [p for p in g["live_closed"] if norm_sleeve(p.get("sleeve")) == "PREDICTION"]
    pct_ = [p for p in pc if str(p.get("closed_at") or "").startswith(today)]
    orders = g.get("poly_orders") or []
    pend = [o for o in orders if str(o.get("status") or "").upper() in ("PENDING", "OPEN", "LIVE", "PARTIAL")]
    pstate = "ARMED" if g["poly_live"] else "OFF"
    if g["poly_live"] and st.get("live_paused"):
        pstate = "ARMED · ⏸ PAUSED"
    w = g.get("wallet_pusd")
    L.append("🎯 <b>Polymarket LIVE</b>: <b>%s</b> · max %s · per bet %s · wallet <b>%s</b>" % (
        pstate, money(_f(st.get("poly_live_max_usd")) or 0.0), money(_f(st.get("poly_live_max_bet_usd")) or 0.0),
        ("%s pUSD" % money(w)) if w is not None else "unavailable"))
    if not po and not pc and not orders:
        L.append("  No LIVE Polymarket positions or orders yet.")
    else:
        u = _gb92_pnl_sum(po, "unrealized_usd")
        L.append("  Open <b>%d</b> · unrealized <b>%s</b> · resting orders %d · closed today %d (realized %s) · realized total %s" % (
            len(po), "unknown" if u is None else money(u, True), len(pend), len(pct_),
            money(sum((p.get("pnl_usd") or 0) for p in pct_), True),
            money(sum((p.get("pnl_usd") or 0) for p in pc), True)))
        for p in po[:6]:
            u1 = p.get("unrealized_usd")
            L.append("  • <b>%s</b> · %s · %s → %s · <b>%s</b>" % (
                e(_gb92_pos_short(p)), money((p.get("size_usd") or 0) * frac(p)), cents(p.get("entry_price")),
                cents(p.get("last_price")), "PnL unknown" if u1 is None else money(u1, True)))
        if detail:
            for o in orders[:3]:
                L.append("  🧾 order #%s %s %s @ %s · %s · %s" % (
                    e(o.get("id")), e(o.get("coin") or ""), e(o.get("direction") or ""), cents(o.get("limit_px")),
                    money(o.get("size_usd")), e(o.get("status") or "")))
            for p in pc[:3]:
                pnl = p.get("pnl_usd") or 0
                L.append("  %s closed <b>%s</b> · <b>%s</b> · %s" % (
                    "✅" if pnl > 0 else "🔻", e(_gb92_pos_short(p)), money(pnl, True), e(hhmm(p.get("closed_at"))[:5])))
    return L


def _gb92_paper_header(snap):
    st = snap["st"]
    return "🟢 <b>PAPER · simulated</b>%s" % (" · ⏸ PAUSED" if st.get("paper_paused") else "")


def _gb92_inject(text, snap, detail=False, paper_label=True):
    """Put the LIVE block right after the title line and label the rest as PAPER."""
    if not _gb92_on(snap):
        return text
    parts = text.split("\n", 1)
    head, rest = parts[0], (parts[1] if len(parts) > 1 else "")
    block = gb92_live_block(snap, detail=detail)
    mid = ([""] + block + [""] + ([_gb92_paper_header(snap)] if paper_label else [])) if block else []
    return _fit("\n".join([head] + mid + ([rest] if rest else [])))


# ------------------------------------------------------------------ message builders
def _night_count(snap):
    st = snap["st"]
    nights = set(n["night"] for n in snap["nights"] if n.get("night"))
    started = parse_local(st.get("started_at"))
    if started:
        nights.add(started.strftime("%Y-%m-%d"))
    return len(nights)


def _pos_line(p, indent="  "):
    u = p.get("unrealized_usd")
    size = (p.get("size_usd") or 0) * frac(p)
    base = size if p.get("sleeve") == "PREDICTION" else (p.get("margin_usd") or size)
    upct = (u / base * 100) if (u is not None and base) else None
    if p.get("sleeve") == "PREDICTION":
        name = short(p.get("question") or (p.get("symbol") or "").rsplit(" [", 1)[0], 70)
        head = "%s🎯 %s · <b>%s</b>" % (indent, e(name), e(pred_outcome(p)))
    else:
        head = "%s• <b>%s</b> %s" % (indent, e(p.get("symbol")), e(p.get("side")))
    pnl = "PnL unknown" if u is None else "%s (%s)" % (money(u, True), pct(upct, 1) if upct is not None else "—")
    fmt = cents if p.get("sleeve") == "PREDICTION" else price
    body = "%s%s · %s → %s · %s" % (indent + "   ", money(size), fmt(p.get("entry_price")),
                                     fmt(p.get("last_price")), pnl)
    return head + "\n" + body


def build_status(snap):
    st = snap["st"]
    mode = st.get("mode") or "unknown"
    lines = []
    lines.append("🖥 <b>Timeless Desk Status</b> · %s" % e(db.now_local().strftime("%H:%M:%S")))
    hdr = "%s <b>%s</b> · Market <b>%s</b> · Kill switch <b>%s</b>" % (
        "Perps mode" if _gb92_on(snap) else "Mode",
        e(mode), e(st.get("market_mode") or "unknown"), "ON 🚨" if st.get("kill_switch") else "OFF ✅")
    lines.append(hdr)
    if st.get("kill_switch") and st.get("kill_reason"):
        lines.append("🚨 Killed: %s%s" % (e(short(st.get("kill_reason"), 80)),
                                        (" at " + e(hhmm(st.get("killed_at")))) if st.get("killed_at") else ""))
    if pause_active(st.get("pause_until")):
        lines.append("⏸ <b>Paused until %s</b> (loss-streak cooldown)" % e(hhmm(st.get("pause_until"))))

    eq = _f(st.get("equity_usd"))
    dse = _f(st.get("day_start_equity"))
    lines.append("")
    lines.append("💰 <b>Account</b> (%s)" % ("simulated" if (mode == "PAPER" or _gb92_on(snap)) else e(mode)))
    lines.append("Equity: <b>%s</b>" % money(eq))
    if eq is not None and dse:
        d = eq - dse
        lines.append("Today: <b>%s</b> (%s)" % (money(d, True), pct(d / dse * 100)))
    else:
        lines.append("Today: unknown")
    ups = [p["unrealized_usd"] for p in snap["opens"] if p.get("unrealized_usd") is not None]
    lines.append("Open unrealized: <b>%s</b> across %d position%s" % (
        money(sum(ups), True) if ups or not snap["opens"] else "unknown", len(snap["opens"]),
        "" if len(snap["opens"]) == 1 else "s"))
    ct, nt = snap["closed_today"], snap["closed"]
    if ct:
        wr_t = " · win rate %.0f%% (%d/%d)" % (snap["wins_today"] / len(ct) * 100, snap["wins_today"], len(ct))
    else:
        wr_t = ""
    wr_all = (" · overall %.0f%% (%d/%d)" % (snap["wins_total"] / len(nt) * 100, snap["wins_total"], len(nt))) if nt else ""
    lines.append("Closed today: <b>%d</b>%s%s" % (len(ct), wr_t, wr_all))
    realized_today = sum((p.get("pnl_usd") or 0) for p in ct)
    if ct:
        lines.append("Realized today: %s · loss streak %d/%d" % (
            money(realized_today, True), st.get("consecutive_losses") or 0, risk.CONSECUTIVE_LOSSES_PAUSE))
    else:
        lines.append("Loss streak: %d/%d (pause at %d)" % (
            st.get("consecutive_losses") or 0, risk.CONSECUTIVE_LOSSES_PAUSE, risk.CONSECUTIVE_LOSSES_PAUSE))
    lines.append("Paper nights: <b>%d</b> recorded" % _night_count(snap))

    lines.append("")
    lines.append("📈 <b>Market pulse</b>")
    lines.append("BTC <b>%s</b> (%s 1h) · SOL <b>%s</b> (%s 1h)" % (
        price(st.get("btc_px")), pct(st.get("btc_1h_pct")), price(st.get("sol_px")), pct(st.get("sol_1h_pct"))))

    lines.append("")
    lines.append("📂 <b>Sleeves &amp; open positions</b>")
    groups = {s: [] for s in SLEEVES}
    for p in snap["opens"]:
        groups.setdefault(norm_sleeve(p.get("sleeve")), []).append(p)
    for s in list(SLEEVES) + [k for k in groups if k not in SLEEVES]:
        ps = groups.get(s, [])
        expo = sum((p.get("size_usd") or 0) * frac(p) for p in ps)
        icon = {"PERPS": "⚡", "MEMES": "🐸", "PREDICTION": "🎯"}.get(s, "•")
        extra = " · PAPER only" if s == "PREDICTION" else ""
        if not ps:
            lines.append("%s <b>%s</b>: no open positions%s" % (icon, sleeve_label(s), extra))
            continue
        su = [p["unrealized_usd"] for p in ps if p.get("unrealized_usd") is not None]
        lines.append("%s <b>%s</b>: %d open · exposure <b>%s</b> · PnL %s%s" % (
            icon, sleeve_label(s), len(ps), money(expo), money(sum(su), True) if su else "unknown", extra))
        for p in ps[:4]:
            lines.append(_pos_line(p))
        if len(ps) > 4:
            lines.append("   … +%d more (see /positions)" % (len(ps) - 4))

    lines.append("")
    lines.append("🔮 <b>Polymarket 15m/1h Crypto scanner</b>")
    scan = snap["scan"]
    if scan:
        lines.append("Last scan %s (%s) · scanned <b>%s</b> · passed <b>%s</b> · edges <b>%s</b>" % (
            e(hhmm(scan.get("scanned_at"))), age_txt(scan.get("age_s")), e(scan.get("fetched")),
            e(scan.get("passed")), e(scan.get("candidates"))))
        if scan.get("note"):
            lines.append("<i>%s</i>" % e(short(scan.get("note"), 100)))
    else:
        lines.append("No scan recorded yet.")
    if snap["pm"]:
        m = snap["pm"][0]
        lines.append("Top watched: %s" % e(short(m.get("question"), 90)))
        book = ""
        if m.get("best_bid") is not None or m.get("best_ask") is not None:
            book = " · bid/ask %s/%s · spread %s" % (
                cents(m.get("best_bid")), cents(m.get("best_ask")), cents(m.get("spread")))
        lines.append("Up %s · Down %s · watching <b>%s</b>%s · %s" % (
            cents(m.get("yes_price")), cents(m.get("no_price")), e(m.get("outcome") or "—"),
            book, _status_word(m.get("status"))))


    lines.append("")
    ag = snap["agents"]
    ok = sum(1 for a in ag if a["ok"])
    bad = [a for a in ag if not a["ok"]]
    lines.append("🫀 <b>Agents</b>: <b>%d/%d</b> OK%s" % (ok, len(ag), "" if not bad else " ⚠️"))
    for a in bad[:6]:
        lines.append("  ⚠️ <b>%s</b>: %s" % (e(a["agent"]), e(a["why"])))
    return _gb92_inject(_fit("\n".join(lines)), snap, detail=False, paper_label=True)


def _status_word(s):
    s = s or ""
    if s == "EDGE":
        return "✅ EDGE"
    if s in ("NO_EDGE",):
        return "no edge"
    return e(s.replace("_", " ").lower() or "—")


def build_positions(snap):
    lines = ["📂 <b>Open positions</b> · %s" % e(db.now_local().strftime("%H:%M:%S"))]
    if not snap["opens"]:
        lines.append("No open positions right now. The desk is scanning for setups.")
        return _gb92_inject("\n".join(lines), snap, detail=True, paper_label=True)
    groups = {}
    for p in snap["opens"]:
        groups.setdefault(norm_sleeve(p.get("sleeve")), []).append(p)
    total_u = 0.0
    for s in list(SLEEVES) + [k for k in groups if k not in SLEEVES]:
        ps = groups.get(s)
        if not ps:
            continue
        expo = sum((p.get("size_usd") or 0) * frac(p) for p in ps)
        lines.append("")
        lines.append("<b>%s</b> · %d open · exposure %s" % (sleeve_label(s), len(ps), money(expo)))
        for p in ps:
            u = p.get("unrealized_usd")
            if u is not None:
                total_u += u
            size = (p.get("size_usd") or 0) * frac(p)
            base = size if s == "PREDICTION" else (p.get("margin_usd") or size)
            upct = (u / base * 100) if (u is not None and base) else None
            if s == "PREDICTION":
                lines.append("🎯 %s" % e(short(p.get("question") or (p.get("symbol") or "").rsplit(" [", 1)[0], 110)))
                lines.append("   Outcome <b>%s</b> · size %s · opened %s" % (
                    e(pred_outcome(p)), money(size), e(hhmm(p.get("opened_at")))))
                if poly_hold_to_expiry():
                    # GB-41: Polymarket Pure Hold-to-Expiry (no routine TP / SL)
                    lines.append("   Entry %s → now %s · HOLD TO EXPIRY ($1.00 / $0.00)" % (
                        cents(p.get("entry_price")), cents(p.get("last_price"))))
                else:
                    tp = (p.get("entry_price") or 0) * 1.25
                    lines.append("   Entry %s → now %s · stop %s · take-profit ≈ %s" % (
                        cents(p.get("entry_price")), cents(p.get("last_price")), cents(p.get("stop_price")), cents(min(tp, 0.999))))
            else:
                lines.append("• <b>%s</b> %s · size %s · opened %s" % (
                    e(p.get("symbol")), e(p.get("side")), money(size), e(hhmm(p.get("opened_at")))))
                entry = p.get("entry_price") or 0
                sgn = 1 if p.get("side") == "LONG" else -1
                tiers = " / ".join(price(entry * (1 + sgn * t)) for t in risk.TAKE_PROFIT_TIERS)
                left = "" if frac(p) >= 0.999 else " · %.0f%% still open" % (frac(p) * 100)
                lines.append("   Entry %s → now %s · stop %s · TP tiers hit %s/3%s" % (
                    price(entry), price(p.get("last_price")), price(p.get("stop_price")), p.get("tier_hit") or 0, left))
                lines.append("   Targets: %s" % tiers)
            lines.append("   Unrealized PnL: <b>%s</b>" % (
                "unknown" if u is None else "%s (%s)" % (money(u, True), pct(upct, 1) if upct is not None else "—")))
    lines.append("")
    lines.append("Total unrealized: <b>%s</b>" % money(total_u, True))
    return _gb92_inject(_fit("\n".join(lines)), snap, detail=True, paper_label=True)


def build_polymarket(snap):
    _pm = (snap["st"].get("poly_mode") or "PAPER").upper()
    lines = ["🔮 <b>Polymarket 15m/1h Crypto · ORACLE watchlist</b>%s" % ("" if _pm == "LIVE" else " (PAPER only)")]
    scan = snap["scan"]
    if scan:
        lines.append("Last scan %s (%s) · scanned <b>%s</b> · books checked <b>%s</b> · passed <b>%s</b> · edges <b>%s</b> · opened <b>%s</b>" % (
            e(hhmm(scan.get("scanned_at"))), age_txt(scan.get("age_s")), e(scan.get("fetched")),
            e(scan.get("books_checked")), e(scan.get("passed")), e(scan.get("candidates")), e(scan.get("opened"))))
        if scan.get("note"):
            lines.append("<i>%s</i>" % e(short(scan.get("note"), 120)))
    else:
        lines.append("No scan recorded yet (ORACLE scans about every few seconds).")
    pm = snap["pm"][:5]
    if not pm:
        lines.append("No watched markets saved yet.")
    for i, m in enumerate(pm, 1):
        lines.append("")
        lines.append("<b>%d.</b> %s" % (i, e(short(m.get("question"), 120))))
        ed = m.get("stressed_edge")
        eds = "" if ed is None else " · edge after 2x costs %+.2f¢" % (ed * 100)
        book = ""
        if m.get("best_bid") is not None or m.get("best_ask") is not None:
            book = " · bid/ask %s/%s · spread %s" % (
                cents(m.get("best_bid")), cents(m.get("best_ask")), cents(m.get("spread")))
        lines.append("   Watching <b>%s</b>%s%s" % (e(m.get("outcome") or "—"), book, eds))
        lines.append("   Up %s · Down %s · 24h vol %s · %s" % (
            cents(m.get("yes_price")), cents(m.get("no_price")), big(m.get("volume_24h")), _status_word(m.get("status"))))
        if m.get("reason") and m.get("status") != "EDGE":
            lines.append("   <i>%s</i>" % e(short(m.get("reason"), 90)))
    held = [p for p in snap["opens"] if p.get("sleeve") == "PREDICTION"]
    if held:
        lines.append("")
        lines.append("<b>Held PREDICTION positions:</b> %d · exposure %s" % (
            len(held), money(sum((p.get("size_usd") or 0) * frac(p) for p in held))))
    return _gb92_inject(_fit("\n".join(lines)), snap, detail=True, paper_label=True)


def build_trades(snap):
    rc = snap["recent_closed"]
    lines = ["🧾 <b>Recent closed trades</b>"]
    if not rc:
        lines.append("No closed trades yet.")
        return _gb92_inject("\n".join(lines), snap, detail=True, paper_label=True)
    wins = sum(1 for p in rc if (p.get("pnl_usd") or 0) > 0)
    tot = sum((p.get("pnl_usd") or 0) for p in rc)
    lines.append("Last %d: %d win%s · total %s" % (len(rc), wins, "" if wins == 1 else "s", money(tot, True)))
    for p in rc:
        pnl = p.get("pnl_usd") or 0
        icon = "✅" if pnl > 0 else "🔻"
        s = norm_sleeve(p.get("sleeve"))
        if s == "PREDICTION":
            name = "%s [%s]" % (short(p.get("question") or (p.get("symbol") or "").rsplit(" [", 1)[0], 55), pred_outcome(p))
            ep, xp = cents(p.get("entry_price")), cents(p.get("exit_price"))
        else:
            name = "%s %s" % (p.get("symbol"), p.get("side"))
            ep, xp = price(p.get("entry_price")), price(p.get("exit_price"))
        size = p.get("size_usd") or 0
        ppct = (pnl / size * 100) if size else None
        lines.append("")
        lines.append("%s <b>%s</b> · %s" % (icon, e(sleeve_label(s)), e(name)))
        lines.append("   %s → %s · size %s · <b>%s</b>%s" % (
            ep, xp, money(size), money(pnl, True), (" (%s)" % pct(ppct, 1)) if ppct is not None else ""))
        why = short(p.get("exit_reason") or p.get("exit_kind") or "", 70)
        lines.append("   closed %s%s" % (e(str(p.get("closed_at") or "")[:16]), (" · " + e(why)) if why else ""))
    return _gb92_inject(_fit("\n".join(lines)), snap, detail=True, paper_label=True)


def _pf(v):
    if v is None:
        return "—"
    if v == "inf":
        return "∞"
    return "%.2f" % v


def _wr(v):
    return "—" if v is None else "%.0f%%" % v


def _score_lines(sc, compact=False):
    icon = {"PERPS": "⚡", "MEMES": "🐸", "PREDICTION": "🎯"}
    lines = []
    for r in sc.get("by_sleeve", []):
        s = norm_sleeve(r["sleeve"])
        if compact:
            lines.append("%s <b>%s</b>: %d closed · win %s · fees %s · net %s" % (
                icon.get(s, "•"), e(sleeve_label(s)), r["closed"], _wr(r["win_rate"]), money(r["fees"]),
                money(r["net_pnl"], True)))
        else:
            lines.append("%s <b>%s</b>: %d closed (%dW/%dL) · win %s · PF %s" % (
                icon.get(s, "•"), e(sleeve_label(s)), r["closed"], r["wins"], r["losses"], _wr(r["win_rate"]),
                _pf(r["profit_factor"])))
            lines.append("   avg win %s · avg loss %s · fees %s · net %s" % (
                money(r["avg_win"], True) if r["avg_win"] is not None else "—",
                money(r["avg_loss"], True) if r["avg_loss"] is not None else "—",
                money(r["fees"]), money(r["net_pnl"], True)))
    return lines


def build_scorecard(snap):
    sc = snap.get("scorecard")
    if not sc:
        return "📈 <b>Scorecard</b>\nScorecard unavailable right now."
    lines = ["📈 <b>Performance scorecard</b> <i>(Active Strategy · closed PAPER trades)</i>", "", "<b>By sleeve</b>"]
    lines += _score_lines(sc)
    t = sc.get("totals") or {}
    lines.append("<b>Total</b>: %d closed · win %s · PF %s · fees %s · net %s" % (
        t.get("closed", 0), _wr(t.get("win_rate")), _pf(t.get("profit_factor")), money(t.get("fees")),
        money(t.get("net_pnl"), True)))
    syms = [r for r in sc.get("by_symbol", []) if r["closed"] > 0]
    lines.append("")
    if not syms:
        lines.append("<b>By symbol</b>: no closed trades yet")
    else:
        def row(r):
            return "  %s <i>%s</i> · %d trades · win %s · fees %s · net %s" % (
                e(short(r["symbol"], 42)), e(sleeve_label(norm_sleeve(r["sleeve"]))), r["closed"],
                _wr(r["win_rate"]), money(r["fees"]), money(r["net_pnl"], True))
        if len(syms) <= 6:
            lines.append("<b>By symbol</b> (best → worst net PnL)")
            lines += [row(r) for r in syms]
        else:
            lines.append("<b>Top symbols</b>")
            lines += [row(r) for r in syms[:3]]
            lines.append("<b>Bottom symbols</b>")
            lines += [row(r) for r in syms[-3:]]
    lines.append("")
    lines.append("<i>Net = closed positions after simulated fees. Fees = all simulated fills.</i>")
    lines.append("<i>Active Strategy view: retired Polymarket trades and kill-switch drill closes are excluded (full history stays in the dashboard's All History view).</i>")
    return _gb92_inject(_fit("\n".join(lines)), snap, detail=False, paper_label=True)


HELP_TEXT = (
    "🤖 <b>Timeless Desk commands</b>\n"
    "/status — full desk overview (account, sleeves, Polymarket 15m/1h crypto markets, agents)\n"
    "/positions — every open position with live PnL, stops and targets\n"
    "/outcomes — top 5 Polymarket 15m/1h crypto markets ORACLE is watching (/polymarket still works)\n"
    "/trades — last 8 closed trades with PnL\n"
    "/scorecard — per-sleeve and per-symbol performance (win rate, fees, net PnL)\n"
    "/stop — ⏸ Pause new entries (open stops stay active)\n"
    "/resume — ▶ Resume new entries\n"
    "/flat — ⏹ Close all open positions now (keeps bot running)\n"
    "/approve &lt;id&gt; / /reject &lt;id&gt; — Decide an L1 live entry request\n"
    "/kill — 🚨 KILL SWITCH: close everything and stop trading\n"
    "restart — resume the desk after a kill (send the word <code>restart</code>)\n"
    "/help — this list"
)


def build_mode(snap):
    st = snap.get("state") or snap["st"]
    mode = (st.get("mode") or "PAPER").upper()
    mx = _f(st.get("live_max_usd")) or 0.0
    rd = None
    raw_rd = st.get("live_readiness_json")
    if raw_rd:
        try:
            import json as _json
            rd = _json.loads(raw_rd)
        except Exception:
            rd = None
    badge = "🔴 <b>LIVE</b> (max %s)" % e(money(mx)) if mode == "LIVE" else "🟢 <b>PAPER</b> (simulated · $0 live risk)"
    lines = ["⚙️ <b>Timeless Desk Mode &amp; Readiness</b>", "Mode: %s" % badge]
    if st.get("mode_changed_at"):
        lines.append("Last changed: <code>%s</code> by %s" % (e(st.get("mode_changed_at")), e(st.get("mode_changed_by") or "system")))
    if rd:
        acct = rd.get("account_summary") or {}
        ag = acct.get("api_agent") or {}
        lines.append("")
        lines.append("<b>Hyperliquid Live Account</b>")
        lines.append("• Live equity: <b>%s</b> (Perps %s · Spot USDC %s)" % (
            e(money(acct.get("total_equity_usd"))),
            e(money(acct.get("perp_equity_usd"))),
            e(money(acct.get("spot_usdc"))),
        ))
        if ag.get("valid_until_local"):
            lines.append("• API agent <code>%s</code> expires: <code>%s</code> (%.1fh left)" % (
                e(ag.get("name") or "agent"), e(ag.get("valid_until_local")), _f(ag.get("hours_left")) or 0.0
            ))
        lines.append("")
        lines.append("<b>Readiness Checklist</b>")
        for c in (rd.get("checks") or []):
            icon = "✅" if c.get("severity") == "ok" else ("⚠️" if c.get("severity") == "warn" else "❌")
            lines.append("%s <b>%s:</b> %s" % (icon, e(c.get("label") or c.get("id")), e(c.get("detail") or "")))
        lines.append("<i>Checked %s</i>" % e(rd.get("checked_at") or ""))
    else:
        lines.append("<i>Readiness snapshot pending (refreshes every 60s).</i>")
    lines.append("")
    rm = snap.get("runtime_mode") or {}
    wk = snap.get("weekly_pnl") or {}
    mb = snap.get("macro_blackout") or (False, None)
    lines.append("")
    lines.append("<b>Controls &amp; Guardrails</b>")
    lines.append("• Entries: <b>%s</b> (%s)" % ("PAUSED" if snap.get("entries_paused") else "ACTIVE", "/resume" if snap.get("entries_paused") else "/stop"))
    lines.append("• Live Stage: <b>%s</b>%s" % (e(rm.get("live_level", "L1")),
                 (" (Pilot 25%% · %.1fd left)" % rm.get("pilot_days_remaining", 0.0)) if rm.get("pilot_active") else ""))
    lines.append("• 7d Realized PnL [%s]: <b>%s</b> (%.2f%%, limit -6%%)" % (e(wk.get("window_mode") or rm.get("mode") or "PAPER"), money(wk.get("pnl_usd", 0.0), signed=True), (wk.get("pnl_pct", 0.0) or 0.0) * 100.0))
    lines.append("• Macro Blackout: <b>%s</b>" % (("ACTIVE — " + e(mb[1])) if mb[0] else "Clear"))
    if _gb92_on(snap):
        lines.append("")
        lines.extend(gb92_live_block(snap, detail=True))
        lines.append("")
        lines.append("%s · entries <b>%s</b>" % (_gb92_paper_header(snap), "PAUSED" if snap["st"].get("paper_paused") else "ACTIVE"))
    lines.append("")
    lines.append("<i>Use /paper for instant fallback to PAPER. Switching to LIVE requires two-step confirmation in the Dashboard.</i>")
    return _fit("\n".join(lines))


def _fit(text):
    if len(text) <= SAFE_LEN:
        return text
    cut = text[:SAFE_LEN]
    nl = cut.rfind("\n")
    if nl > SAFE_LEN // 2:
        cut = cut[:nl]
    # never cut inside a tag or entity
    if cut.rfind("<") > cut.rfind(">"):
        cut = cut[:cut.rfind("<")]
    if cut.rfind("&") > cut.rfind(";"):
        cut = cut[:cut.rfind("&")]
    stack = []
    for m in re.finditer(r"<(/?)(b|strong|i|em|u|s|code|pre|a|blockquote)(?:\s[^>]*)?>", cut):
        closing, tag = m.group(1), m.group(2)
        if not closing:
            stack.append(tag)
        elif tag in stack:
            while stack:
                if stack.pop() == tag:
                    break
    return cut + "".join("</%s>" % t for t in reversed(stack)) + "\n… (shortened)"


def status_keyboard():
    return {"inline_keyboard": [
        [{"text": "🔄 Refresh", "callback_data": BTN_REFRESH},
         {"text": "📊 Positions", "callback_data": BTN_POSITIONS},
         {"text": "🎯 Polymarket 15m/1h", "callback_data": BTN_POLY}],
        [{"text": "🧾 Recent Trades", "callback_data": BTN_TRADES},
         {"text": "📈 Scorecard", "callback_data": BTN_SCORECARD},
         {"text": "⚙️ Mode", "callback_data": BTN_MODE}],
        [{"text": "🚨 KILL SWITCH", "callback_data": BTN_KILL}],
    ]}


def kill_keyboard():
    return {"inline_keyboard": [[{"text": "\U0001F6D1 KILL SWITCH", "callback_data": BTN_KILL}]]}


# ------------------------------------------------------------------ GB-56 hourly daytime status report
HOURLY_RETRY_COOLDOWN_S = 60.0   # after a failed Telegram send, wait this long before retrying


def _cfg(name, default):
    """Config value: process environment first, then .env, then the default."""
    v = os.environ.get(name)
    if v is None or str(v).strip() == "":
        v = _load_env().get(name)
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip()


def hourly_settings():
    """(enabled, start_hour, end_hour) from CHIEF_HOURLY_ENABLED / _START_HOUR / _END_HOUR."""
    enabled = _cfg("CHIEF_HOURLY_ENABLED", "1").lower() not in ("0", "false", "no", "off")

    def _h(name, default):
        try:
            return max(0, min(23, int(_cfg(name, str(default)))))
        except Exception:
            return default
    return enabled, _h("CHIEF_HOURLY_START_HOUR", 8), _h("CHIEF_HOURLY_END_HOUR", 22)


def hourly_slot(now):
    """Slot key 'YYYY-MM-DD HH' in desk local time (CST)."""
    return now.strftime("%Y-%m-%d %H")


def hourly_due(now, last_slot, enabled=True, start_h=8, end_h=22):
    """True when the hourly report should be sent for this hour: enabled, inside the
    inclusive [start_h, end_h] window, and this hour's slot not sent yet."""
    if not enabled:
        return False
    if not (start_h <= now.hour <= end_h):
        return False
    return (last_slot or "") != hourly_slot(now)


def _poly_scan_summary():
    """Polymarket 15M/1H/4H live market count from poly_intel_snapshot.json (read-only file)."""
    import json
    path = os.environ.get("TIMELESS_POLY_INTEL_SNAPSHOT") or os.path.join(BASE, "poly_intel_snapshot.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        mk = d.get("markets") or []
        by_tf = {}
        for m in mk:
            tf = str(m.get("tf") or "?").upper()
            by_tf[tf] = by_tf.get(tf, 0) + 1
        n = d.get("markets_count")
        if n is None:
            n = len(mk)
        age = time.time() - float(d.get("ts")) if d.get("ts") else None
        return {"count": int(n), "by_tf": by_tf, "age_s": age, "live": d.get("live_count"),
                "aligned": d.get("aligned_count"), "vetoed": d.get("vetoed_count")}
    except Exception:
        return None


def build_hourly_mode(conn, ledger_mode, now=None):
    """GB-98: Build a strictly separated LIVE or PAPER hourly status report."""
    now = now or db.now_local()
    m = "LIVE" if str(ledger_mode or "").upper() == "LIVE" else "PAPER"
    _st_rows = _rows(conn, "SELECT * FROM desk_state WHERE id=1"); st = _st_rows[0] if _st_rows else {}
    today = now.strftime("%Y-%m-%d")
    pos_all = _rows(conn,
                    "SELECT * FROM positions WHERE UPPER(COALESCE(mode,'PAPER'))=?"
                    " AND id NOT IN (SELECT position_id FROM excluded_bug_positions)",
                    (m,))
    opens = [p for p in pos_all if p.get("status") == "OPEN"]
    closed_today = [p for p in pos_all if p.get("status") == "CLOSED" and str(p.get("closed_at") or "")[:10] == today]
    lines = []
    lines.append("[%s] ⏱ <b>TIMELESS DESK · %s HOURLY STATUS</b> · %s CST" % (m, m, e(now.strftime("%H:%M"))))
    lines.append("")
    paused = bool(st.get("live_paused") if m == "LIVE" else st.get("paper_paused")) or bool(st.get("paused"))
    lines.append("🛡 <b>%s safety</b> · Kill switch <b>%s</b> · Entries <b>%s</b>" % (
        m, "ON 🚨" if st.get("kill_switch") else "OFF ✅", "PAUSED" if paused else "ACTIVE"))
    if m == "LIVE":
        hl_eq = _f(st.get("live_equity_usd"))
        poly_val = None
        try:
            import poly_live_exec
            addr = poly_live_exec.wallet_public_address()
            if addr:
                poly_val = float(poly_live_exec.erc20_balance(poly_live_exec.PUSD, addr))
        except Exception:
            poly_val = None
        parts = []
        total = 0.0
        if hl_eq is not None:
            parts.append("HL %s" % money(hl_eq))
            total += hl_eq
        if poly_val is not None:
            parts.append("Poly %s" % money(poly_val))
            total += poly_val
        eq_str = "%s (%s)" % (money(total), " · ".join(parts)) if parts else "unknown"
        lines.append("💰 <b>LIVE Equity</b>: <b>%s</b>" % eq_str)
    else:
        eq = _f(st.get("equity_usd"))
        dse = _f(st.get("day_start_equity"))
        if eq is not None and dse:
            d = eq - dse
            lines.append("💰 <b>PAPER Equity</b>: <b>%s</b> · Today <b>%s</b> (%s)" % (money(eq), money(d, True), pct(d / dse * 100)))
        else:
            lines.append("💰 <b>PAPER Equity</b>: <b>%s</b>" % money(eq))

    def _tally(ps):
        w = sum(1 for p in ps if (p.get("pnl_usd") or 0) > 0)
        net = sum((p.get("pnl_usd") or 0) for p in ps)
        wr = (" · %.0f%% WR" % (w / len(ps) * 100)) if ps else ""
        return "%dW / %dL%s · %s" % (w, len(ps) - w, wr, money(net, True))

    lines.append("Closed today (%s): <b>%d</b> · %s" % (m, len(closed_today), _tally(closed_today)))
    for s, icon, label in (("PERPS", "⚡", "Perps"), ("PREDICTION", "🎯", "Polymarket")):
        ps = [p for p in closed_today if norm_sleeve(p.get("sleeve")) == s]
        lines.append("  %s %s: %s" % (icon, label, _tally(ps) if ps else "no closed trades"))
    lines.append("")
    if not opens:
        lines.append("📂 <b>Open %s positions</b>: none" % m)
    else:
        ups = [unrealized(p) for p in opens if unrealized(p) is not None]
        lines.append("📂 <b>Open %s positions (%d)</b> · Unrealized <b>%s</b>" % (
            m, len(opens), money(sum(ups), True) if ups else "n/a"))
        for p in opens[:8]:
            u = unrealized(p)
            lines.append("  • %s %s %s · size %s · margin %s · uPnL %s" % (
                e(p.get("symbol") or ""), e(p.get("side") or ""), sleeve_label(p.get("sleeve")),
                money(p.get("size_usd")), money(p.get("margin_usd") or p.get("size_usd")),
                money(u, True) if u is not None else "n/a"))
    return chr(10).join(lines)


def build_hourly(snap, now=None):
    now = now or db.now_local()
    st = snap["st"]
    mode = (st.get("mode") or "unknown").upper()
    live_max = _f(st.get("live_max_usd")) or 0.0
    lines = []
    lines.append("⏱ <b>TIMELESS DESK · HOURLY STATUS</b> · %s CST" % e(now.strftime("%H:%M")))
    lines.append("")
    # --- mode & safety
    ag = snap["agents"]
    ok = sum(1 for a in ag if a["ok"])
    bad = [a for a in ag if not a["ok"]]
    lines.append("🛡 <b>Mode &amp; safety</b>")
    lines.append("%s <b>%s</b> · LIVE_MAX_USD <b>%s</b> · Kill switch <b>%s</b>" % (
        "Perps mode" if _gb92_on(snap) else "Mode", e(mode), money(live_max), "ON 🚨" if st.get("kill_switch") else "OFF ✅"))
    lines.append("Agents: <b>%d/%d</b> OK%s · Entries <b>%s</b>" % (
        ok, len(ag), " ✅" if not bad else " ⚠️", "PAUSED" if snap.get("entries_paused") else "ACTIVE"))
    for a in bad[:6]:
        lines.append("  ⚠️ <b>%s</b>: %s" % (e(a["agent"]), e(a["why"])))
    if st.get("kill_switch") and st.get("kill_reason"):
        lines.append("🚨 Killed: %s" % e(short(st.get("kill_reason"), 80)))
    if pause_active(st.get("pause_until")):
        lines.append("⏸ Paused until %s (loss-streak cooldown)" % e(hhmm(st.get("pause_until"))))

    # --- equity & today's tally
    eq = _f(st.get("equity_usd"))
    dse = _f(st.get("day_start_equity"))
    lines.append("")
    lines.append("💰 <b>Equity &amp; today</b>")
    if eq is not None and dse:
        d = eq - dse
        lines.append("Equity <b>%s</b> · Today <b>%s</b> (%s)" % (money(eq), money(d, True), pct(d / dse * 100)))
    else:
        lines.append("Equity <b>%s</b> · Today unknown" % money(eq))
    ct = snap["closed_today"]

    def tally(ps):
        w = sum(1 for p in ps if (p.get("pnl_usd") or 0) > 0)
        net = sum((p.get("pnl_usd") or 0) for p in ps)
        wr = (" · %.0f%% WR" % (w / len(ps) * 100)) if ps else ""
        return "%dW / %dL%s · %s" % (w, len(ps) - w, wr, money(net, True))
    lines.append("Closed today: <b>%d</b> · %s" % (len(ct), tally(ct)))
    for s, icon, label in (("PERPS", "⚡", "Perps"), ("PREDICTION", "🎯", "Polymarket"), ("MEMES", "🐸", "Memes")):
        ps = [p for p in ct if norm_sleeve(p.get("sleeve")) == s]
        if s == "MEMES" and not ps:
            continue
        lines.append("  %s %s: %s" % (icon, label, tally(ps) if ps else "no closed trades"))
    lines.append("Loss streak: %d/%d" % (st.get("consecutive_losses") or 0, risk.CONSECUTIVE_LOSSES_PAUSE))
    clean = sum(1 for n in snap.get("nights") or [] if n.get("clean") == 1)
    lines.append("Clean PAPER nights: <b>%d/3</b>" % min(clean, 3))

    # --- open positions
    opens = snap["opens"]
    ups = [p["unrealized_usd"] for p in opens if p.get("unrealized_usd") is not None]
    lines.append("")
    lines.append("📂 <b>Open positions</b>: %d%s" % (
        len(opens), (" · unrealized <b>%s</b>" % money(sum(ups), True)) if ups else ""))
    if not opens:
        lines.append("  Flat — no open positions.")
    for p in opens[:8]:
        u = p.get("unrealized_usd")
        if p.get("sleeve") == "PREDICTION":
            name = short(p.get("symbol") or "", 48)
            px = "%s → %s" % (cents(p.get("entry_price")), cents(p.get("last_price")))
        else:
            name = "%s %s" % (p.get("symbol"), p.get("side"))
            px = "%s → %s" % (price(p.get("entry_price")), price(p.get("last_price")))
        lines.append("  • <b>#%s %s</b> · %s · %s · <b>%s</b>" % (
            e(p.get("id")), e(name), e(sleeve_label(norm_sleeve(p.get("sleeve")))), px,
            "PnL unknown" if u is None else money(u, True)))
    if len(opens) > 8:
        lines.append("  … +%d more (see Positions)" % (len(opens) - 8))

    # --- recent settlements
    rc = snap["recent_closed"][:3]
    lines.append("")
    lines.append("🧾 <b>Last %d closed</b>" % len(rc) if rc else "🧾 <b>Last closed</b>")
    if not rc:
        lines.append("  No closed trades yet.")
    for p in rc:
        pnl = p.get("pnl_usd") or 0
        s = norm_sleeve(p.get("sleeve"))
        if s == "PREDICTION":
            name = short(p.get("symbol") or "", 48)
        else:
            name = "%s %s" % (p.get("symbol"), p.get("side"))
        lines.append("  %s <b>#%s %s</b> · <b>%s</b> · %s" % (
            "✅" if pnl > 0 else "🔻", e(p.get("id")), e(name), money(pnl, True),
            e(hhmm(p.get("closed_at"))[:5])))

    # --- Polymarket scan
    lines.append("")
    ps_ = _poly_scan_summary()
    scan = snap.get("scan")
    if ps_:
        tfs = " / ".join("%s %d" % (t, ps_["by_tf"].get(t, 0)) for t in ("15M", "1H", "4H"))
        extra = ""
        if ps_.get("aligned") is not None or ps_.get("vetoed") is not None:
            extra = " · aligned %s · CLOB vetoed %s" % (e(ps_.get("aligned") if ps_.get("aligned") is not None else "—"),
                                                     e(ps_.get("vetoed") if ps_.get("vetoed") is not None else "—"))
        lines.append("🔮 <b>Polymarket 15M/1H/4H</b>: <b>%d</b> live markets (%s)%s · %s" % (
            ps_["count"], tfs, extra, age_txt(ps_["age_s"])))
    elif scan:
        lines.append("🔮 <b>Polymarket 15M/1H/4H</b>: <b>%s</b> markets scanned (%s)" % (
            e(scan.get("fetched")), age_txt(scan.get("age_s"))))
    else:
        lines.append("🔮 <b>Polymarket 15M/1H/4H</b>: no scan recorded yet.")
    if scan:
        lines.append("  Last scan %s · passed <b>%s</b> · edges <b>%s</b>" % (
            e(hhmm(scan.get("scanned_at"))[:5]), e(scan.get("passed")), e(scan.get("candidates"))))
    lines.append("")
    # GB-59: system health & bug-watch checks (each isolated; never blocks the report)
    try:
        lines.extend(gb59_lines(snap))
    except Exception as ex:
        lines.append("🩺 Health checks: err (%s)" % e(type(ex).__name__))
    _enabled, _start, _end = hourly_settings()
    _live_hours = (mode == "LIVE" or str(st.get("poly_mode") or "").upper() == "LIVE") and (
        _cfg("CHIEF_HOURLY_START_HOUR", None) is None and _cfg("CHIEF_HOURLY_END_HOUR", None) is None)
    if not _enabled:
        _schedule = "Hourly reports disabled"
    elif _live_hours:
        _schedule = "Hourly report every hour while LIVE (24h CST)"
    else:
        _schedule = "Hourly report %02d:00–%02d:00 CST" % (_start, _end)
    lines.append("<i>%s · /hourly for this report on demand</i>" % _schedule)
    return _gb92_inject(_fit("\n".join(lines)), snap, detail=False, paper_label=True)




# ------------------------------------------------------------------ GB-73: log hourly reports for the dashboard [5] REPORTS tab
REPORT_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS report_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_key TEXT NOT NULL,
    report_name TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    window_label TEXT DEFAULT '',
    status TEXT DEFAULT 'OK',
    delivery_channels TEXT DEFAULT '',
    summary_text TEXT NOT NULL,
    metrics_json TEXT DEFAULT '{}'
)
"""


def log_report_run(conn, report_key, report_name, summary_text, window_label="", status="OK",
                   delivery_channels="", metrics=None, generated_at=None):
    """GB-73: insert one row into report_runs (creates the table if needed). Returns the new row id."""
    import json as _json
    conn.execute(REPORT_RUNS_SCHEMA)
    cur = conn.execute(
        "INSERT INTO report_runs (report_key, report_name, generated_at, window_label, status,"
        " delivery_channels, summary_text, metrics_json) VALUES (?,?,?,?,?,?,?,?)",
        (report_key, report_name, generated_at or db.ts(), window_label or "", status or "OK",
         delivery_channels or "", summary_text or "", _json.dumps(metrics or {}, default=str)))
    conn.commit()
    return cur.lastrowid


# ------------------------------------------------------------------ GB-59 hourly health & bug-watch checks
# Every check is isolated: a failure returns None and the report prints "unknown"/"err"
# for that one field. Nothing here writes to the DB, risk.py or .env.
GB59_RISK_SHA256 = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"
GB59_DASH_URL = "http://127.0.0.1:8787/api/state"
GB59_DASH_TIMEOUT_S = 2.0
GB59_GAP_FLAG_S = 15 * 60
GB59_SETTLE_LAG_FLAG_S = 120
GB59_DISK_FLAG_GB = 15.0
GB59_EXPIRY_SHOW_H = 72.0
GB59_LOW_BATTERY_PCT = 30


def _gb59(fn, *a, **k):
    try:
        return fn(*a, **k)
    except Exception:
        return None


def _gb59_epoch(s):
    d = parse_local(s)
    return d.timestamp() if d else None


def _gb59_dur(sec):
    sec = int(max(0, round(float(sec))))
    h, rem = divmod(sec, 3600)
    m = rem // 60
    if h:
        return "%dh%02dm" % (h, m)
    if m:
        return "%dm" % m
    return "%ds" % sec


def _gb59_hm(epoch):
    try:
        return datetime.fromtimestamp(epoch, db.TZ).strftime("%H:%M")
    except Exception:
        return "?"


def _gb59_src_const(fname, name, default):
    """Numeric constant read from a source file (no import)."""
    try:
        with open(os.path.join(BASE, fname), encoding="utf-8") as f:
            m = re.search(r"^%s\s*=\s*(-?[0-9.]+)" % re.escape(name), f.read(), re.M)
        return float(m.group(1)) if m else default
    except Exception:
        return default


def _gb59_risk_sha():
    import hashlib
    with open(os.path.join(BASE, "risk.py"), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _gb59_quick_check(conn):
    return conn.execute("PRAGMA quick_check").fetchone()[0]


def _gb59_dashboard(url=None, timeout=None):
    import urllib.request
    t0 = time.time()
    try:
        with urllib.request.urlopen(url or GB59_DASH_URL, timeout=timeout or GB59_DASH_TIMEOUT_S) as r:
            code = r.getcode()
            r.read(1)
        return {"code": int(code), "ms": int(round((time.time() - t0) * 1000))}
    except Exception as ex:
        code = getattr(ex, "code", None)
        return {"code": int(code) if isinstance(code, int) else None, "ms": int(round((time.time() - t0) * 1000)),
                "err": type(ex).__name__}


def _gb59_power():
    """Windows battery/AC via ctypes GetSystemPowerStatus. N/A off Windows."""
    if os.name != "nt":
        return {"na": True}
    import ctypes

    class SPS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_byte), ("BatteryFlag", ctypes.c_byte),
                    ("BatteryLifePercent", ctypes.c_byte), ("SystemStatusFlag", ctypes.c_byte),
                    ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
    s = SPS()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
        raise OSError("GetSystemPowerStatus failed")
    ac = int(s.ACLineStatus) & 0xFF
    pct_ = int(s.BatteryLifePercent) & 0xFF
    flag = int(s.BatteryFlag) & 0xFF
    return {"na": False, "ac": ac, "pct": None if pct_ == 255 else pct_, "no_battery": bool(flag & 128)}


def _gb59_gap(conn, now_epoch, hours=24.0):
    since = datetime.fromtimestamp(now_epoch - hours * 3600, db.TZ).strftime("%Y-%m-%d %H:%M:%S")
    ts = []
    prev = conn.execute("SELECT created_at FROM decisions WHERE created_at < ? ORDER BY created_at DESC, id DESC LIMIT 1",
                        (since,)).fetchone()
    if prev:
        t = _gb59_epoch(prev[0])
        if t is not None:
            ts.append(t)  # decision just before the window: catches a gap straddling the 24h boundary
    n_in = 0
    for (c,) in conn.execute("SELECT created_at FROM decisions WHERE created_at >= ? ORDER BY created_at, id", (since,)):
        t = _gb59_epoch(c)
        if t is not None:
            ts.append(t)
            n_in += 1
    if not ts:
        return {"n": 0, "gap_s": None}
    if n_in == 0:
        return {"n": 0, "gap_s": now_epoch - ts[0], "from": ts[0], "to": None}
    best, a0, b0 = 0.0, None, None
    for a, b in zip(ts, ts[1:]):
        if b - a > best:
            best, a0, b0 = b - a, a, b
    tail = now_epoch - ts[-1]
    if tail > best:
        best, a0, b0 = tail, ts[-1], None
    return {"n": len(ts), "gap_s": best, "from": a0, "to": b0}


def _gb59_soak(conn, snap, now_epoch):
    nights = snap.get("nights") or []
    clean = sum(1 for n in nights if n.get("clean") == 1)
    since = datetime.fromtimestamp(now_epoch - 86400, db.TZ).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute("SELECT detail FROM events WHERE kind='RESTART_AFTER_CRASH' AND created_at >= ?", (since,)).fetchall()
    desk = sum(1 for r in rows if str(r[0] or "").startswith("desk.py"))
    dash = sum(1 for r in rows if str(r[0] or "").startswith("dashboard.py"))
    planned = conn.execute("SELECT COUNT(*) FROM events WHERE kind='RESTART_PLANNED' AND created_at >= ?", (since,)).fetchone()[0]
    last = nights[-1] if nights else None
    return {"clean": clean, "total": len(nights), "crash_24h": len(rows), "desk": desk, "dash": dash,
            "planned_24h": planned, "last_night": (last.get("night"), last.get("clean")) if last else None}


def _gb59_paper_peak(conn, eq):
    """Realized PAPER equity peak, same accounting as dashboard.equity_curve."""
    ev = []
    _gb71_excl = db.excluded_bug_ids(conn)
    if _table(conn, "trades"):
        for t in conn.execute("SELECT t.id, t.created_at, t.kind, t.price, t.size_usd, t.fee_usd,"
                              " p.entry_price AS pe, p.side AS ps, t.position_id AS pid FROM trades t LEFT JOIN positions p ON p.id=t.position_id"):
            if t["pid"] is not None and t["pid"] in _gb71_excl:
                continue  # GB-71: fixed-bug losses cleaned out of the equity path
            ev.append((str(t["created_at"] or "")[:19], 0, t["id"], dict(t)))
    if _table(conn, "events"):
        for e_ in conn.execute("SELECT id, created_at, detail FROM events WHERE kind='PAPER_FAUCET'"):
            m = re.search(r"PAPER FAUCET: \+\$([0-9.]+)", e_["detail"] or "")
            if m:
                ev.append((str(e_["created_at"] or "")[:19], 1, e_["id"], float(m.group(1))))
    ev.sort(key=lambda x: (x[0], x[1], x[2]))
    cur = peak = float(risk.PAPER_STARTING_EQUITY_USD)
    for _, kind, _, t in ev:
        if kind == 1:
            cur += t
        elif t["kind"] == "LIMIT_FILL":
            cur -= t["fee_usd"] or 0.0
        else:
            if t["pe"] in (None, 0) or t["price"] is None or t["size_usd"] is None:
                continue
            sgn = 1 if t["ps"] == "LONG" else -1
            cur += sgn * (t["price"] / t["pe"] - 1.0) * t["size_usd"] - (t["fee_usd"] or 0.0)
        peak = max(peak, cur)
    if eq:
        peak = max(peak, eq)
    return peak


def _gb59_guardrails(conn, snap):
    st = snap["st"]
    eq = _f(st.get("equity_usd"))
    mode = (st.get("mode") or "PAPER").upper()
    out = {"tripped": []}
    dse = _f(st.get("day_start_equity"))
    out["daily"] = (eq / dse - 1.0) * 100 if (eq is not None and dse) else None
    dlim = risk.DAILY_LOSS_KILL_PCT * 100
    if out["daily"] is not None and out["daily"] <= dlim:
        out["tripped"].append("Daily loss")
    wk = _gb59(db.weekly_realized_pnl_pct, conn) or snap.get("weekly_pnl") or {}
    out["weekly"] = float(wk["pnl_pct"]) * 100 if wk.get("pnl_pct") is not None else None
    wlim = _gb59_src_const("desk.py", "WEEKLY_LOSS_LIMIT_PCT", -0.06) * 100
    if out["weekly"] is not None and out["weekly"] <= wlim:
        out["tripped"].append("7-day loss")
    dd = None
    if mode == "LIVE" and st.get("live_equity_usd"):
        leq = float(st["live_equity_usd"])
        pk = max(float(st.get("live_peak_equity") or leq), leq)
        dd = (leq - pk) / pk * 100 if pk > 0 else 0.0
    elif eq:
        pk = _gb59_paper_peak(conn, eq)
        dd = (eq - pk) / pk * 100 if pk > 0 else 0.0
    out["dd"] = dd
    ddlim = _gb59_src_const("desk.py", "AUTO_DEMOTE_DRAWDOWN_PCT", -0.12) * 100
    if dd is not None and dd <= ddlim:
        out["tripped"].append("Drawdown")
    cl = int(st.get("consecutive_losses") or 0)
    out["streak"] = cl
    out["streak_lim"] = risk.CONSECUTIVE_LOSSES_PAUSE
    if cl >= risk.CONSECUTIVE_LOSSES_PAUSE or pause_active(st.get("pause_until")):
        out["tripped"].append("Loss streak")
    biggest = max([float(p.get("size_usd") or 0.0) for p in snap.get("opens") or []] or [0.0])
    cap = risk.max_fraction_for_mode(st.get("market_mode"))
    out["largest"] = biggest / eq * 100 if eq else None
    out["cap"] = cap * 100
    if out["largest"] is not None and out["largest"] > cap * 100 + 1e-7:
        out["tripped"].append("Largest position")
    if st.get("kill_switch"):
        out["tripped"].append("Kill switch")
    return out


def _gb59_poly_cd_cfg():
    coins, secs = ("BTC", "ETH", "SOL", "XRP"), 3600.0
    try:
        with open(os.path.join(BASE, "prediction_poly.py"), encoding="utf-8") as f:
            txt = f.read()
        m = re.search(r"^COINS\s*=\s*\(([^)]*)\)", txt, re.M)
        if m:
            got = tuple(c.upper() for c in re.findall(r"['\"]([A-Za-z0-9]+)['\"]", m.group(1)))
            if got:
                coins = got
        m = re.search(r"^LOSS_COOLDOWN_SECONDS\s*=\s*([0-9.]+)", txt, re.M)
        if m:
            secs = float(m.group(1))
    except Exception:
        pass
    return coins, secs


def _gb59_cooldowns(conn, now_epoch):
    """Active cooldowns: Perps directional (lessons check_rule) + Polymarket 1h per-coin loss
    (same rule as prediction_poly.coin_loss_cooldown / dashboard GB-57)."""
    out = []
    st = db.state(conn)
    perps_live = st is not None and str(st["mode"] or "").upper() == "LIVE"
    poly_live = st is not None and "poly_mode" in st.keys() and str(st["poly_mode"] or "").upper() == "LIVE"
    show_mode = perps_live or poly_live
    if _table(conn, "lessons"):
        seen = set()
        for l in conn.execute("SELECT * FROM lessons WHERE sleeve='PERPS' ORDER BY id DESC"):
            pc = db.parse_perps_cooldown(l["check_rule"])
            lm = db.lesson_mode(l)
            if pc and pc[2] > now_epoch and (pc[0], pc[1], lm) not in seen:
                seen.add((pc[0], pc[1], lm))
                out.append({"sleeve": "PERPS", "label": "%s %s%s" % (pc[0], pc[1], " [%s]" % lm if show_mode else ""),
                            "left_s": pc[2] - now_epoch})
    coins, secs = _gb59_poly_cd_cfg()
    has_mode = "mode" in {r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
    for coin in coins:
        for lm in (("PAPER", "LIVE") if has_mode else ("PAPER",)):
            cond = ""
            args = ["poly-%s-%%" % coin]
            if has_mode:
                cond = " AND (CASE WHEN UPPER(COALESCE(mode,'PAPER'))='LIVE' THEN 'LIVE' ELSE 'PAPER' END)=?"
                args.append(lm)
            r = conn.execute(
                "SELECT id, closed_at FROM positions WHERE sleeve='PREDICTION' AND status='CLOSED' AND symbol LIKE ?"
                " AND pnl_usd < 0 AND closed_at IS NOT NULL" + cond + " ORDER BY closed_at DESC, id DESC LIMIT 1",
                tuple(args)).fetchone()
            if not r:
                continue
            ct = _gb59_epoch(r["closed_at"])
            if ct is not None and ct + secs > now_epoch:
                out.append({"sleeve": "POLY", "label": "%s loss%s" % (coin, " [%s]" % lm if show_mode else ""),
                            "left_s": ct + secs - now_epoch})
    out.sort(key=lambda c: c["left_s"])
    return out


def _gb59_protection(conn, today, now_epoch):
    since = datetime.fromtimestamp(now_epoch - 86400, db.TZ).strftime("%Y-%m-%d %H:%M:%S")
    day = today + " 00:00:00"

    def cnt(sql, arg):
        return conn.execute(sql, (arg,)).fetchone()[0]
    cd = "SELECT COUNT(*) FROM decisions WHERE action='SKIP' AND LOWER(reason) LIKE '%cooldown%' AND created_at >= ?"
    vt = "SELECT COUNT(*) FROM decisions WHERE reason LIKE '%CLOB pressure veto%' AND created_at >= ?"
    bf = "SELECT COUNT(*) FROM positions WHERE exit_reason LIKE 'ALARM: blind%' AND closed_at >= ?"
    return {"cd_today": cnt(cd, day), "cd_24h": cnt(cd, since),
            "veto_today": cnt(vt, day), "veto_24h": cnt(vt, since),
            "blind_today": cnt(bf, day), "blind_24h": cnt(bf, since)}


_GB59_TF_RE = re.compile(r"^poly-[A-Z0-9]+-(15M|1H|4H)-", re.I)


def _gb59_poly_tf(snap, conn, today):
    res = {}
    for tf in ("15M", "1H", "4H"):
        res[tf] = {"n": 0, "w": 0, "pnl": 0.0}
    for p in snap.get("closed_today") or []:
        if norm_sleeve(p.get("sleeve")) != "PREDICTION":
            continue
        m = _GB59_TF_RE.match(str(p.get("symbol") or ""))
        if not m:
            continue
        d = res[m.group(1).upper()]
        d["n"] += 1
        d["pnl"] += p.get("pnl_usd") or 0.0
        if (p.get("pnl_usd") or 0) > 0:
            d["w"] += 1
    h4 = {"scans_today": None, "orders": None, "fills": None, "open": 0}
    h4["scans_today"] = conn.execute(
        "SELECT COUNT(*) FROM decisions WHERE sleeve='PREDICTION' AND action='SCAN' AND created_at >= ?",
        (today + " 00:00:00",)).fetchone()[0]
    if _table(conn, "prediction_poly_orders"):
        h4["orders"] = conn.execute("SELECT COUNT(*) FROM prediction_poly_orders WHERE LOWER(timeframe)='4h'").fetchone()[0]
    if _table(conn, "prediction_poly_positions"):
        h4["fills"] = conn.execute("SELECT COUNT(*) FROM prediction_poly_positions WHERE LOWER(timeframe)='4h'").fetchone()[0]
    else:
        h4["fills"] = conn.execute("SELECT COUNT(*) FROM positions WHERE symbol LIKE 'poly-%-4H-%'").fetchone()[0]
    h4["open"] = sum(1 for p in snap.get("opens") or [] if "-4H-" in str(p.get("symbol") or "").upper())
    res["4H_status"] = h4
    return res


def _gb59_settle_lag(conn, now_epoch):
    if not _table(conn, "prediction_poly_positions"):
        return None
    lags = []
    for r in conn.execute(
            "SELECT p.id, p.closed_at, pp.end_ts FROM positions p JOIN prediction_poly_positions pp ON pp.position_id=p.id"
            " WHERE p.sleeve='PREDICTION' AND p.status='CLOSED' AND p.closed_at IS NOT NULL"
            " AND p.exit_reason LIKE '%settled%'"):
        ct = _gb59_epoch(r["closed_at"])
        if ct is None or r["end_ts"] is None or ct < now_epoch - 86400:
            continue
        lags.append((ct - float(r["end_ts"]), r["id"]))
    if not lags:
        return {"n": 0, "max": None, "over": 0}
    mx = max(lags)
    return {"n": len(lags), "max": mx[0], "max_id": mx[1], "over": sum(1 for l, _ in lags if l > GB59_SETTLE_LAG_FLAG_S)}


def _gb59_stuck(conn, now_epoch):
    bad = []
    for r in conn.execute("SELECT id, status, closed_at FROM positions WHERE"
                          " (status='OPEN' AND closed_at IS NOT NULL AND closed_at != '')"
                          " OR (status='CLOSED' AND (closed_at IS NULL OR closed_at=''))"
                          " OR status NOT IN ('OPEN','CLOSED')"):
        bad.append("#%s %s" % (r["id"], r["status"]))
    if _table(conn, "prediction_poly_positions"):
        for r in conn.execute("SELECT p.id, p.symbol, pp.end_ts FROM positions p"
                              " JOIN prediction_poly_positions pp ON pp.position_id=p.id"
                              " WHERE p.status='OPEN' AND p.sleeve='PREDICTION'"):
            if r["end_ts"] is not None and now_epoch - float(r["end_ts"]) > 300:
                bad.append("#%s expired %s ago" % (r["id"], _gb59_dur(now_epoch - float(r["end_ts"]))))
    return bad


def _gb59_brief():
    import glob
    import json
    jp = os.path.join(BASE, "journal", "latest_brief.json")
    out = {"date": None, "approved": None, "sharpe": False, "sharpe_today": False}
    with open(jp, encoding="utf-8") as f:
        d = json.load(f)
    out["date"] = d.get("date")
    out["approved"] = d.get("approved_count")
    files = glob.glob(os.path.join(BASE, "journal", "backtest_compare_*.json"))
    out["sharpe"] = bool(files)
    if files and out["date"]:
        latest = max(files, key=os.path.getmtime)
        out["sharpe_today"] = os.path.basename(latest).startswith("backtest_compare_" + str(out["date"]).replace("-", ""))
    return out


def _gb59_disk():
    import shutil
    root = os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else "/"
    u = shutil.disk_usage(root)
    return {"free_gb": u.free / 1e9, "root": root[:2] if os.name == "nt" else "/"}


def _gb59_api_expiry(st, now_epoch):
    import json
    raw = st.get("live_readiness_json")
    if not raw:
        return None
    rd = json.loads(raw)
    ag = ((rd.get("account_summary") or {}).get("api_agent") or {})
    vu = ag.get("valid_until_ms")
    if vu:
        exp = float(vu) / 1000.0
    elif ag.get("valid_until_local"):
        exp = _gb59_epoch(ag.get("valid_until_local"))
    else:
        return None
    if exp is None:
        return None
    checked = rd.get("checked_epoch") or _gb59_epoch(rd.get("checked_at"))
    return {"name": ag.get("name") or "agent", "exp": exp, "hours_left": (exp - now_epoch) / 3600.0,
            "until": ag.get("valid_until_local") or datetime.fromtimestamp(exp, db.TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "checked_age_s": (now_epoch - float(checked)) if checked else None}


def gb59_health(snap):
    """Collect all GB-59 checks; each isolated. Returns dict of results (None = failed)."""
    h = {}
    now_epoch = time.time()
    st = snap.get("st") or {}
    h["risk_ok"] = _gb59(lambda: _gb59_risk_sha() == GB59_RISK_SHA256)
    h["dash"] = _gb59(_gb59_dashboard)
    h["power"] = _gb59(_gb59_power)
    h["brief"] = _gb59(_gb59_brief)
    h["disk"] = _gb59(_gb59_disk)
    h["expiry"] = _gb59(_gb59_api_expiry, st, now_epoch)
    h["poly_live"] = _gb59(lambda: str(_cfg("POLYMARKET_LIVE_ENABLED", "0")).strip())
    conn = None
    try:
        conn = ro_connect()
    except Exception:
        conn = None
    today = snap.get("today") or db.now_local().strftime("%Y-%m-%d")
    if conn is None:
        for k in ("quick", "gap", "soak", "guard", "cool", "prot", "tf", "lag", "stuck"):
            h[k] = None
        return h
    try:
        h["quick"] = _gb59(_gb59_quick_check, conn)
        h["gap"] = _gb59(_gb59_gap, conn, now_epoch)
        h["soak"] = _gb59(_gb59_soak, conn, snap, now_epoch)
        h["guard"] = _gb59(_gb59_guardrails, conn, snap)
        h["cool"] = _gb59(_gb59_cooldowns, conn, now_epoch)
        h["prot"] = _gb59(_gb59_protection, conn, today, now_epoch)
        h["tf"] = _gb59(_gb59_poly_tf, snap, conn, today)
        h["lag"] = _gb59(_gb59_settle_lag, conn, now_epoch)
        h["stuck"] = _gb59(_gb59_stuck, conn, now_epoch)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return h


def _gb59_p(v, digits=2):
    return "unknown" if v is None else ("%+." + str(digits) + "f%%") % v


def gb59_lines(snap, h=None):
    """Formatted GB-59 sections (list of lines). Never raises."""
    try:
        return _gb59_lines(snap, h if h is not None else gb59_health(snap))
    except Exception as ex:
        return ["", "🩺 <b>Health checks</b>: err (%s)" % e(type(ex).__name__)]


def _gb59_lines(snap, h):
    L = []
    st = snap.get("st") or {}
    # ---- health & locks
    L.append("🩺 <b>Health &amp; locks</b>")
    rk = h.get("risk_ok")
    q = h.get("quick")
    L.append("risk.py <b>%s</b> · DB <b>%s</b>" % (
        "unknown" if rk is None else ("OK ✅" if rk else "MISMATCH 🚨"),
        "unknown" if q is None else ("OK ✅" if str(q).lower() == "ok" else e(short(q, 30)) + " ⚠️")))
    d = h.get("dash")
    if not d:
        L.append("Dashboard: unknown")
    elif d.get("code") == 200:
        L.append("Dashboard: <b>200</b> · %d ms ✅" % d.get("ms", 0))
    else:
        L.append("Dashboard: <b>%s</b> ⚠️ (%s)" % (e(d.get("code") if d.get("code") is not None else "no reply"),
                                                 e(d.get("err") or "HTTP")))
    lm = _f(st.get("live_max_usd")) or 0.0
    pl = h.get("poly_live")
    locks_ok = (st.get("mode") or "").upper() == "PAPER" and lm == 0.0 and pl in ("0", "", None) and not st.get("kill_switch")
    L.append("Locks: LIVE_MAX_USD %s · Poly live %s %s" % (
        money(lm), "unknown" if pl is None else ("OFF" if pl != "1" else "ON 🚨"), "✅" if locks_ok else "⚠️"))

    # ---- power, sleep & soak
    L.append("")
    L.append("🔋 <b>Power, sleep &amp; soak</b>")
    pw = h.get("power")
    if not pw:
        L.append("Power: unknown")
    elif pw.get("na"):
        L.append("Power: N/A (not Windows)")
    else:
        ac, pc = pw.get("ac"), pw.get("pct")
        if ac == 1:
            txt = "AC" + (" · battery %d%%" % pc if pc is not None and not pw.get("no_battery") else "")
            low = pc is not None and pc < GB59_LOW_BATTERY_PCT and not pw.get("no_battery")
        elif ac == 0:
            txt = "BATTERY" + (" %d%%" % pc if pc is not None else "")
            low = True
        else:
            txt = "unknown AC" + (" · battery %d%%" % pc if pc is not None else "")
            low = pc is not None and pc < GB59_LOW_BATTERY_PCT
        L.append("Power: <b>%s</b>%s" % (e(txt), " ⚠️ LOW BATTERY" if low else " ✅"))
    g = h.get("gap")
    if not g or g.get("gap_s") is None:
        L.append("Gap 24h: unknown")
    elif g["gap_s"] > GB59_GAP_FLAG_S:
        span = "%s→%s" % (_gb59_hm(g["from"]), _gb59_hm(g["to"]) if g.get("to") else "now")
        L.append("Gap 24h: <b>%s</b> ⚠️ (%s CST)" % (_gb59_dur(g["gap_s"]), span))
    else:
        L.append("Gap 24h: No gaps ✅ (max %s)" % _gb59_dur(g["gap_s"]))
    s = h.get("soak")
    if not s:
        L.append("Soak: unknown")
    else:
        ln = ""
        if s.get("last_night"):
            ln = " · last night %s %s" % (e(str(s["last_night"][0])[5:]), "clean" if s["last_night"][1] == 1 else "not clean")
        L.append("Clean PAPER nights: <b>%d/3</b>%s" % (min(s["clean"], 3), ln))
        L.append("Crash restarts 24h: <b>%d</b>%s%s" % (
            s["crash_24h"], (" (desk %d · dash %d)" % (s["desk"], s["dash"])) if s["crash_24h"] else "",
            " ⚠️" if s["crash_24h"] else " ✅"))

    # ---- guardrails, cooldowns, protection
    L.append("")
    L.append("🚦 <b>Guardrails &amp; cooldowns</b>")
    gd = h.get("guard")
    if not gd:
        L.append("Guardrails: unknown")
    else:
        if _gb92_on(snap) and (st.get("mode") or "").upper() == "LIVE":
            L.append("Daily %s [PAPER] · 7d %s [LIVE] · DD %s [LIVE]" % (
                _gb59_p(gd.get("daily")), _gb59_p(gd.get("weekly")), _gb59_p(gd.get("dd"))))
        else:
            L.append("Daily %s · 7d %s · DD %s" % (_gb59_p(gd.get("daily")), _gb59_p(gd.get("weekly")), _gb59_p(gd.get("dd"))))
        L.append("Losses %s/%s · Largest pos %s (cap %.0f%%)" % (
            e(gd.get("streak")), e(gd.get("streak_lim")),
            "unknown" if gd.get("largest") is None else "%.2f%%" % gd["largest"], gd.get("cap") or 0))
        L.append("Tripped: <b>%s</b>" % ("none ✅" if not gd["tripped"] else e(", ".join(gd["tripped"])) + " 🚨"))
    cd = h.get("cool")
    if cd is None:
        L.append("Cooldowns: unknown")
    elif not cd:
        L.append("Cooldowns: None active ✅")
    else:
        L.append("Cooldowns: <b>%d active</b> ⏸" % len(cd))
        for c in cd[:5]:
            L.append("  • %s %s · %s left" % (e(c["sleeve"]), e(c["label"]), _gb59_dur(c["left_s"])))
    pr = h.get("prot")
    if not pr:
        L.append("Protection: unknown")
    else:
        L.append("Protection today / 24h:")
        L.append("  Cooldown skips %d / %d · CLOB vetoes %d / %d" % (
            pr["cd_today"], pr["cd_24h"], pr["veto_today"], pr["veto_24h"]))
        L.append("  Blind-feed exits %d / %d%s" % (pr["blind_today"], pr["blind_24h"], " ⚠️" if pr["blind_24h"] else ""))

    # ---- Polymarket 4H & settlement
    L.append("")
    L.append("🎯 <b>Polymarket by timeframe (today)</b>")
    tf = h.get("tf")
    if not tf:
        L.append("Timeframes: unknown")
    else:
        for t in ("15M", "1H", "4H"):
            d = tf[t]
            L.append("  %s: %s" % (t, ("%d closed · %dW/%dL · %s" % (d["n"], d["w"], d["n"] - d["w"], money(d["pnl"], True)))
                                   if d["n"] else "no closed trades"))
        h4 = tf["4H_status"]
        fills = h4.get("fills")
        L.append("  4H status: scans today %s · all-time orders %s · all-time fills %s · open %s%s" % (
            e(h4.get("scans_today") if h4.get("scans_today") is not None else "?"),
            e(h4.get("orders") if h4.get("orders") is not None else "?"),
            e(fills if fills is not None else "?"), e(h4.get("open")),
            " · <i>4H still 0 fills</i>" if fills == 0 else ""))
    lg = h.get("lag")
    if lg is None:
        L.append("Settlement lag 24h: unknown")
    elif not lg.get("n"):
        L.append("Settlement lag 24h: no settlements")
    else:
        L.append("Settlement lag 24h: max <b>%ds</b> (#%s) · %d settled · &gt;120s: <b>%d</b>%s" % (
            int(round(lg["max"])), e(lg.get("max_id")), lg["n"], lg["over"], " ⚠️" if lg["over"] else " ✅"))
    sk = h.get("stuck")
    if sk is None:
        L.append("Stuck/orphan: unknown")
    elif not sk:
        L.append("Stuck/orphan: OK ✅")
    else:
        L.append("Stuck/orphan: <b>%d</b> ⚠️ %s" % (len(sk), e(short(", ".join(sk), 80))))

    # ---- sync, disk, expiry
    L.append("")
    L.append("🗂 <b>Sync, disk &amp; expiry</b>")
    b = h.get("brief")
    if not b:
        L.append("Brief: unknown")
    else:
        today = snap.get("today") or db.now_local().strftime("%Y-%m-%d")
        L.append("Brief: <b>%s</b>%s · Sharpe file %s" % (
            e(b.get("date") or "missing"), "" if b.get("date") == today else " ⚠️ not today",
            ("present ✅" if b.get("sharpe_today") else "present (older) ⚠️") if b.get("sharpe") else "missing ⚠️"))
    dk = h.get("disk")
    if not dk:
        L.append("Disk: unknown")
    else:
        L.append("Disk %s free: <b>%.1f GB</b>%s" % (e(dk["root"]), dk["free_gb"], " ⚠️ LOW" if dk["free_gb"] < GB59_DISK_FLAG_GB else " ✅"))
    ex = h.get("expiry")
    if not ex:
        L.append("HL API agent expiry: unknown")
    else:
        hl = ex["hours_left"]
        if hl <= 0:
            L.append("HL API <code>%s</code>: <b>EXPIRED</b> 🚨 (%s)" % (e(ex["name"]), e(str(ex["until"])[:16])))
        elif hl < GB59_EXPIRY_SHOW_H:
            L.append("HL API <code>%s</code>: <b>%.1fh left</b> %s (until %s)" % (
                e(ex["name"]), hl, "⚠️" if hl < 48 else "", e(str(ex["until"])[:16])))
        else:
            L.append("HL API <code>%s</code>: until %s ✅" % (e(ex["name"]), e(str(ex["until"])[:16])))
    return L



class Chief(threading.Thread):
    def __init__(self, stop_event):
        super().__init__(name="CHIEF", daemon=True)
        self.stop_event = stop_event
        env = _load_env()
        self._token = env.get("TELEGRAM_BOT_TOKEN", "")
        self.owner = str(env.get("TELEGRAM_CHAT_ID", "")).strip()
        self._api = "https://api.telegram.org/bot" + self._token
        self.offset = None
        self.s = requests.Session()
        self._last_desc = ""

    # --- telegram helpers (never log URLs: they contain the token) ---
    def _log(self, msg):
        try:
            os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
            with open(os.path.join(BASE, "logs", "chief.log"), "a", encoding="utf-8") as lf:
                lf.write(f"{db.ts()} {msg}\n")
        except Exception:
            pass

    # GB-26: relaxed Telegram polling timeouts + exponential backoff on network errors.
    POLL_LONG_POLL_SECONDS = 15          # Telegram holds getUpdates open up to this long
    POLL_HTTP_TIMEOUT = (10, 30)         # (connect, read) seconds; read > long-poll + margin
    POLL_BACKOFF_SECONDS = (2, 5, 10, 15)

    def _call(self, method, payload=None, timeout=(5, 10), errors=None):
        if not self._token:
            return None
        try:
            r = requests.post(
                self._api + "/" + method,
                json=payload or {},
                headers={"Connection": "close"},
                timeout=timeout,
            )
            d = r.json()
            if not d.get("ok"):
                self._last_desc = str(d.get("description", "unknown"))
                self._log(f"{method} not ok: {self._last_desc}")
                return None
            return d
        except Exception as e:
            if errors is None:
                self._log(f"{method} error: {type(e).__name__}")
            else:
                errors.append(type(e).__name__)
            return None

    def send(self, text, keyboard=False, html_mode=False, markup=None):
        payload = {"chat_id": self.owner, "text": text}
        if html_mode:
            payload["parse_mode"] = "HTML"
            payload["link_preview_options"] = {"is_disabled": True}
        if markup is not None:
            payload["reply_markup"] = markup
        elif keyboard:
            payload["reply_markup"] = kill_keyboard()
        text = str(text or "")
        if len(text.encode("utf-16-le")) // 2 > TG_LIMIT:
            text = _fit(text[:SAFE_LEN]) if html_mode else text[:SAFE_LEN]
            payload["text"] = text
            while len(payload["text"].encode("utf-16-le")) // 2 > TG_LIMIT:
                payload["text"] = payload["text"][:len(payload["text"]) - 200]
        self._last_desc = ""
        if self._call("sendMessage", payload, timeout=15) is not None:
            return True
        desc = str(getattr(self, "_last_desc", "") or "").lower()
        if html_mode and ("parse" in desc or "can't find end" in desc or "unsupported start tag" in desc):
            # Telegram definitively rejected the formatting; deliver the same content as plain text.
            import html as _html
            plain = dict(payload)
            plain.pop("parse_mode", None)
            plain["text"] = _html.unescape(re.sub(r"<[^>]+>", "", payload["text"]))
            while len(plain["text"].encode("utf-16-le")) // 2 > TG_LIMIT:
                plain["text"] = plain["text"][:-200]
            self._log("sendMessage: HTML rejected; retrying as plain text")
            return self._call("sendMessage", plain, timeout=15) is not None
        return False

    def _report(self, builder):
        try:
            return builder(snapshot())
        except Exception as ex:
            self._log("report error: %s" % type(ex).__name__)
            return "⚠️ Could not read the desk database right now (%s). Try again in a few seconds." % e(type(ex).__name__)

    def status_text(self, conn=None):
        return self._report(build_status)

    def morning_report(self, conn=None):
        try:
            sc = snapshot().get("scorecard")
            tail = ("\n\n📈 <b>Scorecard</b>\n" + "\n".join(_score_lines(sc, compact=True))) if sc else ""
        except Exception:
            tail = ""
        return _fit("☀️ <b>Good morning.</b>\n" + self.status_text(conn) + tail)

    def hourly_report(self, conn=None):
        return self._report(build_hourly)

    def maybe_send_hourly(self, conn, now=None):
        """GB-56: send the hourly daytime status report once per hour slot. Returns True if sent."""
        now = now or db.now_local()
        enabled, start_h, end_h = hourly_settings()
        # GB-96: real-money trading runs overnight; keep hourly reports going while either
        # sleeve is LIVE. Explicit custom hours and the disable switch still take precedence.
        if enabled:
            try:
                _st = db.state(conn)
                _live = _st is not None and (
                    str(_st["mode"] or "").upper() == "LIVE" or
                    ("poly_mode" in _st.keys() and str(_st["poly_mode"] or "").upper() == "LIVE"))
                if (_live and _cfg("CHIEF_HOURLY_START_HOUR", None) is None
                        and _cfg("CHIEF_HOURLY_END_HOUR", None) is None):
                    start_h, end_h = 0, 23
            except sqlite3.OperationalError:
                pass
        if not enabled or not (start_h <= now.hour <= end_h):
            return False
        if time.time() < getattr(self, "_hourly_retry_until", 0.0):
            return False
        slot = hourly_slot(now)
        try:
            row = conn.execute("SELECT last_hourly_report FROM desk_state WHERE id=1").fetchone()
        except sqlite3.OperationalError:
            migrate_chief_cursors(conn)
            row = conn.execute("SELECT last_hourly_report FROM desk_state WHERE id=1").fetchone()
        last = row[0] if row is not None else None
        if not hourly_due(now, last, enabled, start_h, end_h):
            return False
        live_text = build_hourly_mode(conn, "LIVE", now=now)
        paper_text = build_hourly_mode(conn, "PAPER", now=now)
        sep = chr(10) + chr(10) + ("─" * 24) + chr(10) + chr(10)
        combined = live_text + sep + paper_text
        if self.send(combined, html_mode=True, markup=status_keyboard()):
            conn.execute("UPDATE desk_state SET last_hourly_report=? WHERE id=1", (slot,))
            db.event(conn, "HOURLY_REPORT", "sent " + slot)
            for _m, _txt in (("LIVE", live_text), ("PAPER", paper_text)):
                try:
                    log_report_run(conn, "hourly_chief", "Hourly Chief Status Report (%s)" % _m, _txt,
                                   window_label="slot " + slot + " CST", status="SENT",
                                   delivery_channels="Chief Telegram",
                                   metrics={"slot": slot, "mode": _m, "ledger_mode": _m})
                except Exception as ex:
                    self._log("report_runs (%s) log failed: %s" % (_m, type(ex).__name__))
            self._hourly_retry_until = 0.0
            return True
        self._hourly_retry_until = time.time() + HOURLY_RETRY_COOLDOWN_S
        self._log("hourly report send failed for slot %s; retrying in %ds" % (slot, int(HOURLY_RETRY_COOLDOWN_S)))
        return False

    def _send_view(self, view):
        builders = {"status": build_status, "positions": build_positions, "polymarket": build_polymarket,
                    "trades": build_trades, "scorecard": build_scorecard, "mode": build_mode}
        if view == "help":
            return self.send(HELP_TEXT, html_mode=True, markup=status_keyboard())
        return self.send(self._report(builders[view]), html_mode=True, markup=status_keyboard())

    def handle_text(self, conn, text):
        t = (text or "").strip()
        low = t.lower()
        cmd = low.split()[0].split("@")[0] if low else ""
        st = db.state(conn)
        if low in ("/kill", "kill") or low.startswith("/kill@"):
            killswitch.trigger(conn, "/kill from owner Telegram")
            self.send("KILL SWITCH activated from your /kill. Waiting for 'restart'.", keyboard=True)
        elif t == "restart":
            if st["kill_switch"]:
                conn.execute("UPDATE desk_state SET kill_switch=0, kill_reason=NULL, killed_at=NULL,"
                             " day_start_equity=equity_usd, updated_at=? WHERE id=1", (db.ts(),))
                db.event(conn, "RESTART", "owner sent restart")
                self.send("Desk restarted in %s mode." % st["mode"])
            else:
                self.send("Desk is not killed; nothing to restart.")
        elif cmd in ("/status", "/start") or low in ("status", "hi"):
            self._send_view("status")
        elif cmd == "/positions" or low == "positions":
            self._send_view("positions")
        elif cmd in ("/outcomes", "/polymarket") or low in ("outcomes", "polymarket"):
            self._send_view("polymarket")
        elif cmd == "/mode" or low == "mode":
            self._send_view("mode")
        elif cmd == "/paper" or low == "paper":
            db.set_runtime_mode(conn, "PAPER", 0.0, "telegram")
            self.send("🟢 Switched to PAPER mode (LIVE budget reset to $0). No live orders will be placed.", markup=status_keyboard())
        elif cmd == "/stop" or low == "stop":
            db.set_entries_paused(conn, True, by="telegram")
            self.send("⏸ New entries PAUSED (/stop). Open positions and stops remain active. Send /resume to continue.", markup=status_keyboard())
        elif cmd == "/resume" or low == "resume":
            db.set_entries_paused(conn, False, by="telegram")
            self.send("▶ New entries RESUMED.", markup=status_keyboard())
        elif cmd == "/flat" or low == "flat":
            res = killswitch.flatten_all(conn, reason="/flat from owner Telegram", by="telegram")
            self.send("⏹ FLAT complete: closed %d position(s), cancelled %d order(s), realized $%+.2f (bot still running)."
                      % (len(res.get("closed") or []), res.get("cancelled", 0), res.get("total_pnl_usd", 0.0)),
                      markup=status_keyboard())
        elif cmd in ("/approve", "/reject"):
            parts = t.split()
            if len(parts) < 2 or not parts[1].isdigit():
                self.send("Usage: %s <approval_id>" % cmd, markup=status_keyboard())
            else:
                dec = "APPROVED" if cmd == "/approve" else "REJECTED"
                res = db.decide_pending_approval(conn, int(parts[1]), dec, decided_by="telegram")
                if res is None:
                    self.send("Approval #%s not found." % parts[1], markup=status_keyboard())
                elif not res.get("ok"):
                    self.send("Approval #%s: %s" % (parts[1], res.get("error")), markup=status_keyboard())
                else:
                    self.send("✅ Approval #%d (%s %s) marked %s." % (res["id"], res["side"], res["symbol"], res["status"]),
                              markup=status_keyboard())
        elif cmd == "/trades" or low == "trades":
            self._send_view("trades")
        elif cmd == "/scorecard" or low == "scorecard":
            self._send_view("scorecard")
        elif cmd == "/hourly" or low == "hourly":
            _htext = self.hourly_report(conn)
            if self.send(_htext, html_mode=True, markup=status_keyboard()):
                try:  # GB-73: on-demand /hourly also shows up in the dashboard [5] REPORTS tab
                    log_report_run(conn, "hourly_chief", "Hourly Chief Status Report", _htext,
                                   window_label="on-demand /hourly", status="SENT",
                                   delivery_channels="Chief Telegram", metrics={"on_demand": True})
                except Exception as ex:
                    self._log("report_runs log failed: %s" % type(ex).__name__)
        elif cmd == "/help" or low == "help":
            self._send_view("help")
        elif low.startswith("go live"):
            self.send("LIVE needs the exact phrase 'go live, max $X' confirmed twice, and is not enabled from here yet."
                      " Desk stays in PAPER.")
        elif t:
            self.send("Commands: /status, /positions, /outcomes, /trades, /scorecard, /help, /kill (or tap the button), restart.",
                      markup=status_keyboard())

    def _handle_callback(self, conn, cq):
        # Clear Telegram's loading spinner right away, before any work.
        self._call("answerCallbackQuery", {"callback_query_id": cq["id"]}, timeout=10)
        frm = str((cq.get("from") or {}).get("id", ""))
        if not self.owner or frm != self.owner:
            return  # owner-only lock
        data = cq.get("data")
        if isinstance(data, str) and (data.startswith("approve:") or data.startswith("reject:")):
            act, sid = data.split(":", 1)
            if sid.isdigit():
                dec = "APPROVED" if act == "approve" else "REJECTED"
                res = db.decide_pending_approval(conn, int(sid), dec, decided_by="telegram_btn")
                if res and res.get("ok"):
                    self.send("✅ L1 Approval #%d (%s %s) marked %s." % (res["id"], res["side"], res["symbol"], res["status"]),
                              markup=status_keyboard())
                else:
                    self.send("L1 Approval #%s: %s" % (sid, (res or {}).get("error", "not found")), markup=status_keyboard())
            return
        if data == BTN_KILL:
            t0 = time.time()
            res = killswitch.trigger(conn, "KILL button from owner Telegram")
            ms = (time.time() - t0) * 1000.0
            try:
                ms = float(res.get("elapsed_ms", ms))
            except Exception:
                pass
            self.send("KILL SWITCH activated from your KILL button in %.1f ms. Waiting for 'restart'." % ms,
                      keyboard=True)
            return
        view = {BTN_REFRESH: "status", BTN_POSITIONS: "positions", BTN_POLY: "polymarket",
                BTN_TRADES: "trades", BTN_SCORECARD: "scorecard", BTN_MODE: "mode"}.get(data)
        if not view:
            return
        msg = cq.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        if chat and chat != self.owner:
            return
        builders = {"status": build_status, "positions": build_positions, "polymarket": build_polymarket,
                    "trades": build_trades, "scorecard": build_scorecard, "mode": build_mode}
        text = self._report(builders[view])
        if view == "status":
            text += "\n<i>updated %s</i>" % e(db.now_local().strftime("%H:%M:%S"))
            text = _fit(text) if len(text) > TG_LIMIT else text
        mid = msg.get("message_id")
        if mid is not None:
            d = self._call("editMessageText", {"chat_id": self.owner, "message_id": mid, "text": text,
                                               "parse_mode": "HTML", "reply_markup": status_keyboard(),
                                               "link_preview_options": {"is_disabled": True}}, timeout=15)
            if d is not None:
                return
            if "not modified" in (self._last_desc or "").lower():
                return  # nothing changed since the last tap; don't send a duplicate
        self.send(text, html_mode=True, markup=status_keyboard())

    def poll(self, conn):
        now = time.time()
        if now < getattr(self, "_poll_backoff_until", 0.0):
            time.sleep(min(1.0, self._poll_backoff_until - now))
            return
        payload = {"timeout": self.POLL_LONG_POLL_SECONDS, "allowed_updates": ["message", "callback_query"]}
        if self.offset is not None:
            payload["offset"] = self.offset
        errs = []
        d = self._call("getUpdates", payload, timeout=self.POLL_HTTP_TIMEOUT, errors=errs)
        if errs:
            fails = getattr(self, "_poll_failures", 0) + 1
            self._poll_failures = fails
            delay = self.POLL_BACKOFF_SECONDS[min(fails, len(self.POLL_BACKOFF_SECONDS)) - 1]
            self._poll_backoff_until = time.time() + delay
            # log the first failure of a streak, then at most once a minute while it lasts
            last_log = getattr(self, "_poll_last_log", 0.0)
            if fails == 1 or time.time() - last_log >= 60.0:
                self._log("getUpdates error: %s (failure #%d, backing off %ds)" % (errs[0], fails, delay))
                self._poll_last_log = time.time()
            return
        if getattr(self, "_poll_failures", 0):
            self._log("getUpdates recovered after %d failure(s)" % self._poll_failures)
            self._poll_failures = 0
            self._poll_backoff_until = 0.0
        if not d:
            time.sleep(3)
            return
        for u in d.get("result", []):
            self.offset = u["update_id"] + 1
            if "callback_query" in u:
                self._handle_callback(conn, u["callback_query"])
                continue
            msg = u.get("message") or {}
            chat = str((msg.get("chat") or {}).get("id", ""))
            if chat != self.owner:
                continue  # ignore everyone except the owner
            self.handle_text(conn, msg.get("text"))

    def run(self):
        conn = db.connect()
        try:
            migrate_chief_cursors(conn)
        except Exception:
            pass
        while not self.stop_event.is_set():
            try:
                # deliver queued alerts (kill switch pings etc.)
                # GB-41: alerts and LIVE L1 approvals use separate cursors so one can never skip the other
                for m in db.consume(conn, "CHIEF_ALERTS", ["chief.alert"]):
                    self.send(m["payload"].get("text", "Timeless Desk alert"), keyboard=True)
                for m in db.consume(conn, "CHIEF_APPROVALS", ["chief.approval"]):
                    ap = m["payload"] or {}
                    aid = ap.get("approval_id")
                    if aid:
                        txt = ("🟡 <b>L1 Semi-Auto Approval #%d</b>\n"
                               "%s %s <b>%s</b>\n"
                               "Size: $%.2f · Entry: %.6g · Stop: %.6g\n"
                               "<i>Expires in 5 min. Stops execute automatically.</i>"
                               % (aid, e(ap.get("sleeve")), e(ap.get("side")), e(ap.get("symbol")),
                                  float(ap.get("size_usd") or 0), float(ap.get("entry_price") or 0),
                                  float(ap.get("stop_price") or 0)))
                        mk = {"inline_keyboard": [[
                            {"text": "✅ Approve #%d" % aid, "callback_data": "approve:%d" % aid},
                            {"text": "❌ Reject #%d" % aid, "callback_data": "reject:%d" % aid},
                        ]]}
                        self.send(txt, html_mode=True, markup=mk)
                now = db.now_local()
                st = db.state(conn)
                today = now.strftime("%Y-%m-%d")
                if now.hour == 7 and now.minute >= 30 and st["last_morning_report"] != today:
                    if self.send(self.morning_report(conn), html_mode=True, markup=status_keyboard()):
                        conn.execute("UPDATE desk_state SET last_morning_report=? WHERE id=1", (today,))
                        db.event(conn, "MORNING_REPORT", "sent " + today)
                self.maybe_send_hourly(conn, now)
                try:  # GB-97: autonomous local reports; background threads only
                    import local_reports
                    local_reports.tick()
                except Exception as ex:
                    self._log("local reports check failed: %s" % type(ex).__name__)
                db.heartbeat(conn, "CHIEF", "OK", "telegram only")
                self.poll(conn)
            except Exception as e:
                try:
                    import traceback
                    frames = traceback.extract_tb(e.__traceback__)
                    where = "%s:%d" % (os.path.basename(frames[-1].filename), frames[-1].lineno) if frames else "?"
                    self._log("chief loop error: %s at %s" % (type(e).__name__, where))
                    db.heartbeat(conn, "CHIEF", "ERROR", type(e).__name__)
                except Exception:
                    pass
                time.sleep(3)
        conn.close()
