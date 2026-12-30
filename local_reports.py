"""GB-97: autonomous local reports for Timeless Desk. No AI calls; never places orders."""
import argparse
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
CST = timezone(timedelta(hours=-6))
NAMES = {
    "pulse_4h": "4-Hour Operative & Loss Pulse",
    "daily_post_mortem": "Daily Operative & Loss Post-Mortem",
    "morning_research": "Morning Research Brief",
}
SLEEVES = ["Perps", "Poly 15M", "Poly 1H", "Poly 4H"]
LIMIT = 3800
_tick_lock = threading.Lock()
_last_tick = 0.0
_workers = {}


def db_path():
    return os.environ.get("TIMELESS_DESK_DB", os.path.join(BASE, "db.sqlite"))


def now_cst():
    return datetime.now(CST)


def local(dt):
    return dt.replace(tzinfo=CST) if dt.tzinfo is None else dt.astimezone(CST)


def parse(s):
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
    except ValueError:
        return None


def stamp(dt):
    return local(dt).strftime("%Y-%m-%d %H:%M:%S UTC-6")


def connect(path=None):
    c = sqlite3.connect(path or db_path(), timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=15000")
    return c


def log(msg):
    try:
        os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
        with open(os.path.join(BASE, "logs", "local_reports.log"), "a", encoding="utf-8") as f:
            f.write(stamp(now_cst()) + " " + msg + "\n")
    except OSError:
        pass


def num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def money(v):
    v = num(v)
    return ("-$%.2f" % abs(v)) if v < 0 else ("+$%.2f" % v)


def dur(sec):
    if sec is None:
        return "n/a"
    sec = max(0, int(round(sec)))
    if sec >= 3600:
        return "%dh%02dm" % (sec // 3600, sec % 3600 // 60)
    if sec >= 60:
        return "%dm" % (sec // 60)
    return "%ds" % sec


def avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def clean(s, n=100):
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def fit(text, limit=LIMIT):
    text = str(text).strip()
    if len(text.encode("utf-16-le")) // 2 <= limit:
        return text
    # Preserve the final takeaway line when shortening a daily report.
    lines = text.splitlines()
    tail = lines[-1] if lines and lines[-1].startswith("5.") else ""
    budget = limit - len(tail.encode("utf-16-le")) // 2 - 40
    out = []
    used = 0
    for line in lines:
        size = len(line.encode("utf-16-le")) // 2 + 1
        if used + size > budget:
            break
        out.append(line)
        used += size
    out.append("(Shortened to fit Telegram.)")
    if tail:
        out.append(tail)
    return "\n".join(out)


def window_label(start, end):
    return "%s -> %s CST" % (start.strftime("%Y-%m-%d %H:%M"), end.strftime("%Y-%m-%d %H:%M"))


def tables(c):
    return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}


def load(c, mode, start, end):
    """Load one ledger only. Mode is taken from the position, with legacy NULLs as PAPER."""
    assert mode in ("LIVE", "PAPER")
    a, b = stamp(start), stamp(end)
    ts = tables(c)
    positions = {}
    for r in c.execute(
        "SELECT p.* FROM positions p WHERE COALESCE(p.mode, 'PAPER') = ? "
        "AND NOT EXISTS (SELECT 1 FROM excluded_bug_positions x WHERE x.position_id = p.id) "
        "AND (p.status = 'OPEN' OR (p.closed_at >= ? AND p.closed_at < ?) "
        "OR (COALESCE(p.filled_at, p.opened_at) >= ? AND COALESCE(p.filled_at, p.opened_at) < ?))",
        (mode, a, b, a, b),
    ):
        positions[r["id"]] = dict(r)
    meta = {}
    marks = {}
    if positions:
        for t in ("prediction_fast_positions", "prediction_poly_positions"):
            if t in ts:
                for r in c.execute(
                    "SELECT m.* FROM " + t + " m JOIN positions p ON p.id=m.position_id "
                    "WHERE COALESCE(p.mode, 'PAPER') = ?", (mode,)):
                    if r["position_id"] in positions:
                        meta[r["position_id"]] = dict(r)
        if "fill_markouts" in ts:
            for r in c.execute(
                "SELECT m.* FROM fill_markouts m JOIN positions p ON p.id=m.position_id "
                "WHERE COALESCE(p.mode, 'PAPER') = ?", (mode,)):
                if r["position_id"] in positions:
                    marks[r["position_id"]] = dict(r)
    excluded = {r[0] for r in c.execute("SELECT position_id FROM excluded_bug_positions")}
    speeds = {}
    orders = []
    if "prediction_poly_orders" in ts:
        for r in c.execute(
            "SELECT * FROM prediction_poly_orders WHERE COALESCE(mode, 'PAPER') = ? "
            "AND ((created_at >= ? AND created_at < ?) OR (status_epoch >= ? AND status_epoch < ?))",
            (mode, stamp(start - timedelta(days=1)), b, start.timestamp(), end.timestamp()),
        ):
            o = dict(r)
            m = re.search(r"position #(\d+)", o.get("note") or "")
            pid = int(m.group(1)) if m else None
            if pid in excluded:
                continue
            if pid is not None:
                owner = c.execute("SELECT COALESCE(mode, 'PAPER') FROM positions WHERE id=?", (pid,)).fetchone()
                if owner and owner[0] != mode:
                    continue
                if o.get("status") == "FILLED" and o.get("status_epoch") and o.get("created_epoch"):
                    speeds[pid] = max(0.0, num(o["status_epoch"]) - num(o["created_epoch"]))
            if a <= (o.get("created_at") or "") < b:
                orders.append(o)
    if "alo_entry_telemetry" in ts:
        for r in c.execute(
            "SELECT a.* FROM alo_entry_telemetry a JOIN positions p ON p.id=a.position_id "
            "WHERE COALESCE(a.mode, 'PAPER') = ? AND COALESCE(p.mode, 'PAPER') = ? "
            "AND a.outcome='FILLED' AND NOT EXISTS "
            "(SELECT 1 FROM excluded_bug_positions x WHERE x.position_id=p.id)", (mode, mode)):
            if r["position_id"] in positions and r["outcome_epoch"] and r["quote_epoch"]:
                speeds[r["position_id"]] = max(0.0, num(r["outcome_epoch"]) - num(r["quote_epoch"]))
    for pid, p in positions.items():
        m = meta.get(pid, {})
        sym = str(p.get("symbol") or "")
        parts = sym.split("-")
        p["poly"] = p.get("sleeve") in ("PREDICTION", "PREDICT_FAST") or sym.lower().startswith("poly-")
        if p["poly"]:
            offset = 1 if parts[0].lower() == "poly" else 0
            p["coin"] = str(m.get("coin") or (parts[offset] if len(parts) >= offset + 3 else sym)).upper()
            tf = str(m.get("timeframe") or (parts[offset + 1] if len(parts) >= offset + 3 else "")).upper()
            p["group"] = "Poly " + tf if tf else "Poly other"
            p["direction"] = str(m.get("direction") or (parts[offset + 2] if len(parts) >= offset + 3 else p["side"])).upper()
            p["label"] = p["direction"] + ("/" + tf if tf else "")
        else:
            p["coin"] = sym.upper()
            p["group"] = "Perps" if p.get("sleeve") == "PERPS" else str(p.get("sleeve") or "Other")
            p["direction"] = str(p.get("side") or "")
            p["label"] = p["direction"]
        p["pnl"] = num(p.get("pnl_usd"))
        p["entry_dt"] = parse(p.get("filled_at") or p.get("opened_at"))
        p["close_dt"] = parse(p.get("closed_at"))
        p["hold"] = (p["close_dt"] - p["entry_dt"]).total_seconds() if p["close_dt"] and p["entry_dt"] else None
        p["meta"] = m
        p["mark"] = marks.get(pid, {})
        p["speed"] = speeds.get(pid)
    vals = list(positions.values())
    closed = sorted([p for p in vals if p["status"] == "CLOSED" and a <= (p.get("closed_at") or "") < b],
                    key=lambda p: p["closed_at"])
    opened = [p for p in vals if a <= (p.get("filled_at") or p.get("opened_at") or "") < b]
    opens = [p for p in vals if p["status"] == "OPEN"]
    fees = c.execute(
        "SELECT COALESCE(SUM(t.fee_usd),0), COUNT(*) FROM trades t "
        "LEFT JOIN positions p ON p.id=t.position_id "
        "WHERE COALESCE(t.mode, 'PAPER') = ? AND (p.id IS NULL OR COALESCE(p.mode, 'PAPER') = ?) "
        "AND t.created_at >= ? AND t.created_at < ? "
        "AND NOT EXISTS (SELECT 1 FROM excluded_bug_positions x WHERE x.position_id=t.position_id)",
        (mode, mode, a, b)).fetchone()
    return {"mode": mode, "closed": closed, "opened": opened, "open": opens,
            "fees": num(fees[0]), "trades": fees[1], "orders": orders}


def stats(ps):
    w = sum(p["pnl"] > 0 for p in ps)
    l = sum(p["pnl"] < 0 for p in ps)
    return "%d closed %dW/%dL %s" % (len(ps), w, l, money(sum(p["pnl"] for p in ps)))


def grouped(ps, fn):
    g = defaultdict(list)
    for p in ps:
        g[fn(p)].append(p)
    return g


def sleeve_line(ps, compact=False):
    g = grouped(ps, lambda p: p["group"])
    keys = SLEEVES + sorted(k for k in g if k not in SLEEVES)
    out = []
    for k in keys:
        rows = g.get(k, [])
        if compact:
            out.append("%s %dW/%dL %s" % (k, sum(p["pnl"] > 0 for p in rows),
                                         sum(p["pnl"] < 0 for p in rows), money(sum(p["pnl"] for p in rows))))
        else:
            out.append("%s: %s" % (k, stats(rows)))
    return " | ".join(out)


def price(p):
    return ("%.0fc" % (num(p["entry_price"]) * 100)) if p["poly"] else ("%.6g" % num(p["entry_price"]))


def loser(p):
    return "[%s] #%s %s %s @ %s | %s | %s | %s" % (
        p["mode"] or "PAPER", p["id"], clean(p["coin"], 24), p["label"], price(p),
        money(p["pnl"]), dur(p["hold"]), clean(p.get("exit_reason") or "unknown", 85))


def adverse(p):
    m = p.get("mark") or {}
    for k in ("markout_10s_cents", "markout_60s_cents"):
        v = m.get(k)
        if v is not None:
            # Polymarket: at least 1 cent adverse. Perps: at least 3 bps adverse.
            if p["poly"] and num(v) <= -1:
                return True
            if not p["poly"]:
                bps = m.get(k.replace("cents", "bps"))
                if bps is not None and num(bps) <= -3:
                    return True
    return False


def exposure(ps):
    return sum(num(p.get("size_usd")) * (1.0 if p.get("remaining_frac") is None else num(p["remaining_frac"]))
               for p in ps)


def open_line(ps):
    if not ps:
        return "Open: 0"
    items = ["%s %s $%.2f" % (clean(p["coin"], 20), p["label"], exposure([p])) for p in ps[:8]]
    if len(ps) > 8:
        items.append("+%d more" % (len(ps) - 8))
    return "Open: %d, exposure $%.2f (%s)" % (len(ps), exposure(ps), ", ".join(items))


def has_activity(d):
    return bool(d["closed"] or d["opened"] or d["open"] or d["trades"])


def clusters(ps):
    losses = [p for p in ps if p["pnl"] < 0]
    g = grouped(losses, lambda p: "%s %s" % (p["coin"], p["label"]))
    return sorted([(k, v) for k, v in g.items() if len(v) >= 2],
                  key=lambda kv: (-len(kv[1]), sum(p["pnl"] for p in kv[1])))


def build_pulse(c, start, end, recovered=False):
    data = {m: load(c, m, start, end) for m in ("LIVE", "PAPER")}
    losses = [p for m in ("LIVE", "PAPER") for p in data[m]["closed"] if p["pnl"] < 0]
    lines = [NAMES["pulse_4h"] + (" (recovered)" if recovered else ""), "Window: " + window_label(start, end)]
    live, paper = data["LIVE"], data["PAPER"]
    if has_activity(live):
        lines += ["", "LIVE - real money: " + stats(live["closed"]) + " | fees $%.2f" % live["fees"],
                  sleeve_line(live["closed"], True), open_line(live["open"])]
    else:
        lines += ["", "LIVE - real money: no activity"]
    lines += ["", "PAPER - simulated: " + stats(paper["closed"]) + " | fees $%.2f" % paper["fees"],
              sleeve_line(paper["closed"], True)]
    if losses:
        lines += ["", "Losing trades (%d):" % len(losses)]
        for p in losses[:12]:
            lines.append(loser(p))
        if len(losses) > 12:
            rest = losses[12:]
            lines.append("+%d more losses (%s)" % (len(rest), money(sum(p["pnl"] for p in rest))))
    else:
        lines += ["", "No losing trades in LIVE or PAPER."]
    flagged = [p for p in losses if adverse(p)]
    cl = []
    for m in ("LIVE", "PAPER"):
        cl += ["[%s] %s x%d" % (m, k, len(v)) for k, v in clusters(data[m]["closed"])]
    if flagged:
        flag = "Pickoff watch: %d/%d losses moved adversely within 10-60s of entry." % (len(flagged), len(losses))
    elif cl:
        flag = "Variance watch: repeated losses, no recorded immediate pickoff."
    elif losses:
        flag = "Variance: no recorded immediate pickoff or repeated loss cluster."
    else:
        flag = "Pickoff/variance: no losses to flag."
    if cl:
        flag += " Clusters: " + ", ".join(cl[:3]) + "."
    body = fit("\n".join(lines), LIMIT - len(flag) - 5)
    return body + "\n\n" + flag, metrics(data)


def metrics(data):
    out = {"shared_ledgers": True}
    for m, d in data.items():
        ps = d["closed"]
        out[m.lower()] = {"closed": len(ps), "wins": sum(p["pnl"] > 0 for p in ps),
                          "losses": sum(p["pnl"] < 0 for p in ps),
                          "net_pnl": round(sum(p["pnl"] for p in ps), 4),
                          "fees": round(d["fees"], 4), "open": len(d["open"])}
    return out


def band(p):
    if not p["poly"]:
        return "Perps"
    x = round(num(p["entry_price"]) * 100)
    if x < 70:
        return "<70c"
    if x > 78:
        return ">78c"
    return "%dc" % x


def block(p):
    t = p["entry_dt"]
    if not t:
        return "?"
    h = t.hour // 4 * 4
    return "%02d-%02d" % (h, h + 4)


def dist(ps, fn, limit=12):
    g = grouped(ps, fn)
    items = sorted(g.items(), key=lambda kv: str(kv[0]))
    out = ["%s %dW/%dL %s" % (k, sum(p["pnl"] > 0 for p in v), sum(p["pnl"] < 0 for p in v),
                              money(sum(p["pnl"] for p in v))) for k, v in items[:limit]]
    if len(items) > limit:
        out.append("+%d groups" % (len(items) - limit))
    return " | ".join(out) or "none"


def timing(ps):
    hs = [p["hold"] for p in ps if p["hold"] is not None]
    return ("avg %s, median %s" % (dur(avg(hs)), dur(statistics.median(hs)))) if hs else "n/a"


def edge(ps):
    poly = [p for p in ps if p["poly"]]
    parts = []
    if poly:
        qty = sum(num(p.get("qty")) for p in poly)
        expected = [num(p["meta"]["p_est"]) - num(p["entry_price"]) for p in poly
                    if p["meta"].get("p_est") is not None]
        s = "Poly realized edge %s" % (("%+.2fc/share" % (100 * sum(p["pnl"] for p in poly) / qty)) if qty else "n/a")
        if expected:
            s += " vs expected %+.2fc" % (100 * avg(expected))
        parts.append(s)
    perps = [p for p in ps if not p["poly"]]
    if perps:
        parts.append("Perps net %s" % money(sum(p["pnl"] for p in perps)))
    for label, rows, field, unit in (("Poly", poly, "markout_%ss_cents", "c"), ("Perps", perps, "markout_%ss_bps", "bps")):
        vals = []
        for sec in (10, 60, 300):
            v = avg([p["mark"].get(field % sec) for p in rows])
            vals.append("n/a" if v is None else "%+.2f" % v)
        if rows and any(v != "n/a" for v in vals):
            parts.append("%s markout 10s/60s/5m %s %s" % (label, "/".join(vals), unit))
    return "; ".join(parts) or "no closed fills"


def pickoff(d):
    ps = d["closed"]
    losses = [p for p in ps if p["pnl"] < 0]
    measured = [p for p in ps if p["mark"].get("markout_10s_cents") is not None
                or p["mark"].get("markout_60s_cents") is not None]
    bad = [p for p in measured if adverse(p)]
    parts = ["early adverse moves %d/%d measured fills" % (len(bad), len(measured)),
             "%d of those closed at a loss" % sum(p["pnl"] < 0 for p in bad)]
    fast = [p for p in ps if p["speed"] is not None and p["speed"] <= 10]
    slow = [p for p in ps if p["speed"] is not None and p["speed"] > 10]
    if fast or slow:
        parts.append("fills <=10s: %s; >10s: %s" % (stats(fast), stats(slow)))
    cl = clusters(ps)
    if cl:
        parts.append("loss clusters: " + ", ".join("%s (%d, %s)" % (k, len(v), money(sum(p["pnl"] for p in v)))
                                                  for k, v in cl[:3]))
    elif losses:
        parts.append("no repeated loss cluster")
    alarms = [p for p in losses if re.search(r"blind|stale|alarm", str(p.get("exit_reason") or ""), re.I)]
    if alarms:
        parts.append("alarm/stale exits %d (%s)" % (len(alarms), money(sum(p["pnl"] for p in alarms))))
    return "; ".join(parts)


def build_daily(c, start, end):
    data = {m: load(c, m, start, end) for m in ("LIVE", "PAPER")}
    live, paper = data["LIVE"], data["PAPER"]
    row = c.execute("SELECT * FROM desk_state WHERE id=1").fetchone()
    st = dict(row) if row else {}
    active = []
    if st.get("mode") == "LIVE":
        active.append("Perps LIVE %s cap $%.2f" % (st.get("live_level") or "", num(st.get("live_max_usd"))))
    if st.get("poly_mode") == "LIVE":
        active.append("Polymarket LIVE cap $%.2f" % num(st.get("poly_live_max_usd")))
    lines = [NAMES["daily_post_mortem"], "Window: " + window_label(start, end),
             "", "0. LIVE - REAL MONEY",
             "Active: " + ("; ".join(active) or "none") + ("; entries paused" if st.get("live_paused") else ""),
             stats(live["closed"]) + " net realized | fees $%.2f" % live["fees"],
             sleeve_line(live["closed"], True), open_line(live["open"])]
    ll = [p for p in live["closed"] if p["pnl"] < 0]
    lines += [loser(p) for p in ll[:5]] or ["LIVE losers: none"]
    if len(ll) > 5:
        lines.append("+%d more LIVE losses (%s)" % (len(ll) - 5, money(sum(p["pnl"] for p in ll[5:]))))
    ps = paper["closed"]
    lines += ["", "1. PAPER - SIMULATED FILL DISTRIBUTION",
              "%d opened | %s | fees $%.2f" % (len(paper["opened"]), stats(ps), paper["fees"]),
              "Sleeves: " + sleeve_line(ps, True),
              "Coins: " + dist(ps, lambda p: p["coin"]),
              "Poly entry prices: " + dist([p for p in ps if p["poly"]], band),
              "Entry blocks CST: " + dist(ps, block),
              "", "2. HOLDING TIME & FILL SPEED"]
    for m, d in data.items():
        groups = grouped(d["closed"], lambda p: p["group"])
        hold = "; ".join("%s %s" % (k, timing(v)) for k, v in sorted(groups.items())) or "no closes"
        sp = [p["speed"] for p in d["opened"] if p["speed"] is not None]
        speed = ("avg %s, median %s (%d fills)" % (dur(avg(sp)), dur(statistics.median(sp)), len(sp))) if sp else "n/a"
        expired = sum(o.get("status") == "EXPIRED" for o in d["orders"])
        lines.append("[%s] Hold: %s. Time to fill: %s. Expired Poly orders: %d." % (m, hold, speed, expired))
    lines += ["", "3. REALIZED SPREAD/EDGE & FEES"]
    for m, d in data.items():
        lines.append("[%s] %s; fees $%.2f." % (m, edge(d["closed"]), d["fees"]))
    lines += ["Posted bid/ask spread at fill is not recorded; markouts show movement after entry.",
              "", "4. PICKOFF / ADVERSE SELECTION"]
    for m, d in data.items():
        lines.append("[%s] %s." % (m, pickoff(d)))
    # Only call out a leak when a repeated cluster has supporting adverse-selection evidence.
    leaks = []
    for m, d in data.items():
        for k, v in clusters(d["closed"]):
            if len(v) >= 3 and sum(adverse(p) for p in v) >= 2:
                leaks.append((sum(p["pnl"] for p in v), m, k, len(v)))
        bad = [p for p in d["closed"] if p["pnl"] < 0 and adverse(p)]
        if not leaks and len(bad) >= 3:
            leaks.append((sum(p["pnl"] for p in bad), m, "early adverse fills", len(bad)))
    if leaks:
        loss, m, k, n = min(leaks)
        takeaway = "Review [%s] %s: %d losses totaling %s with early adverse price moves; keep current rules until confirmed." % (
            m, k, n, money(loss))
    else:
        takeaway = "Hold steady - no clear unfixed leak."
    lines += ["", "5. Takeaway: " + takeaway]
    return fit("\n".join(lines)), metrics(data)


def fmt(v, spec):
    try:
        return format(float(v), spec) if v is not None else "n/a"
    except (TypeError, ValueError):
        return "n/a"


def format_research(b, recovered=False):
    lines = [NAMES["morning_research"] + (" (recovered)" if recovered else ""),
             "Research run: " + str(b.get("run_at") or b.get("date") or "unknown"),
             "Ideas tested: %s | Cumulative trials: %s" % (b.get("ideas_tested", "n/a"), b.get("n_trials_to_date", "n/a")),
             "Strategies passing all 7 gates: %s" % b.get("approved_count", 0)]
    for a in (b.get("approved") or [])[:5]:
        lines.append("- %s on %s: %s return at 2x costs" % (
            clean(a.get("strategy"), 60), clean(a.get("coin"), 20), fmt(a.get("return_2x_costs"), "+.2%")))
    top = b.get("top_reject")
    if top:
        lines.append("Top rejection gate: %s (%s of %s ideas)" % (
            str(top.get("gate", "")).replace("_", " "), top.get("count"), top.get("total")))
    else:
        lines.append("Top rejection gate: none")
    best = b.get("best_candidate")
    if best:
        lines += ["", "Strongest candidate: %s on %s (%s)" % (
            clean(best.get("strategy"), 80), clean(best.get("coin"), 20), best.get("verdict") or "unknown"),
            "Return at 2x costs: %s | Max drawdown: %s | t-stat: %s | DSR: %s" % (
                fmt(best.get("return_2x_costs"), "+.2%"), fmt(best.get("max_drawdown_2x"), ".2%"),
                fmt(best.get("t_stat"), ".2f"), fmt(best.get("dsr"), ".3f"))]
    else:
        lines.append("Strongest candidate: none")
    lines += ["", "Research only; no trading settings were changed."]
    return fit("\n".join(lines))


def hidden():
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}


def run_research():
    py = sys.executable
    if os.name == "nt" and os.path.basename(py).lower() == "pythonw.exe":
        candidate = os.path.join(os.path.dirname(py), "python.exe")
        if os.path.exists(candidate):
            py = candidate
    os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
    started = time.time()
    with open(os.path.join(BASE, "logs", "local_research.log"), "a", encoding="utf-8") as out:
        subprocess.run([py, os.path.join(BASE, "nightly_research.py")], cwd=BASE,
                       stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                       timeout=3600, check=True, **hidden())
    return read_research(started)


def read_research(since=None):
    path = os.path.join(BASE, "journal", "latest_brief.json")
    with open(path, encoding="utf-8") as f:
        b = json.load(f)
    if since is not None:
        run = datetime.fromisoformat(str(b.get("run_at")))
        if local(run).timestamp() < since - 5:
            raise RuntimeError("research brief is stale")
    return b


def send_telegram(text):
    """Send plain text to the owner's Chief chat. Never expose credentials or request URLs."""
    import requests
    env = {}
    try:
        with open(os.path.join(BASE, ".env"), encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    token = env.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = env.get("TELEGRAM_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        log("telegram not configured")
        return False
    for attempt in range(3):
        try:
            r = requests.post("https://api.telegram.org/bot" + token + "/sendMessage",
                              json={"chat_id": str(chat).strip(), "text": fit(text)}, timeout=(5, 15))
            d = r.json()
            if d.get("ok"):
                return True
            log("telegram send failed: HTTP %s" % r.status_code)
            return False
        except requests.exceptions.ConnectTimeout:
            # No connection was established, so retrying cannot duplicate the message.
            log("telegram send failed: ConnectTimeout")
            if attempt < 2:
                time.sleep(2)
        except Exception as ex:
            log("telegram send failed: " + type(ex).__name__)
            return False
    return False


@contextmanager
def lock(key, path=None):
    """Cross-process lock, released automatically if the process exits."""
    path = os.path.abspath(path or db_path())
    directory = os.path.join(os.path.dirname(path), "logs")
    os.makedirs(directory, exist_ok=True)
    f = open(os.path.join(directory, "local_report_%s.lock" % key), "a+b")
    acquired = False
    try:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0, 2)
                if f.tell() == 0:
                    f.write(b"0")
                    f.flush()
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()


def ensure(c):
    from log_report_run import SCHEMA
    c.execute(SCHEMA)
    c.execute("""CREATE TABLE IF NOT EXISTS local_report_slots (
        report_key TEXT NOT NULL, slot TEXT NOT NULL, status TEXT NOT NULL,
        report_id INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
        retry_at REAL NOT NULL DEFAULT 0, updated_at TEXT,
        PRIMARY KEY (report_key, slot))""")
    c.commit()


def due(now=None):
    """Latest due slot for each report; allows same-period catch-up after a restart."""
    now = local(now or now_cst())
    out = []
    hours = [h for h in (8, 12, 16, 20) if now.hour >= h]
    if hours:
        end = now.replace(hour=hours[-1], minute=0, second=0, microsecond=0)
        if now < end + timedelta(hours=4):
            out.append(("pulse_4h", end.strftime("%Y-%m-%d %H"), end))
    if now.hour >= 21:
        end = now.replace(hour=21, minute=0, second=0, microsecond=0)
        out.append(("daily_post_mortem", end.strftime("%Y-%m-%d"), end))
    if now.weekday() < 5 and now.hour >= 8:
        end = now.replace(hour=8, minute=0, second=0, microsecond=0)
        out.append(("morning_research", end.strftime("%Y-%m-%d"), end))
    return out


def execute(key, slot, end, path=None, recovered=False, reuse_research=False, sender=None):
    path = path or db_path()
    sender = sender or send_telegram
    with lock(key, path) as acquired:
        if not acquired:
            return {"key": key, "slot": slot, "status": "BUSY"}
        c = connect(path)
        try:
            ensure(c)
            row = c.execute("SELECT * FROM local_report_slots WHERE report_key=? AND slot=?", (key, slot)).fetchone()
            if row and row["status"] in ("DONE", "QUIET"):
                return {"key": key, "slot": slot, "status": "ALREADY_DONE", "id": row["report_id"]}
            if row and not recovered and num(row["retry_at"]) > time.time():
                return {"key": key, "slot": slot, "status": "WAIT"}
            attempts = (row["attempts"] if row else 0) + 1
            rid = row["report_id"] if row else None
            try:
                if rid is None:
                    start = end - timedelta(hours=24 if key == "daily_post_mortem" else 4)
                    label = window_label(start, end)
                    if key == "pulse_4h":
                        text, met = build_pulse(c, start, end, recovered)
                    elif key == "daily_post_mortem":
                        text, met = build_daily(c, start, end)
                    elif key == "morning_research":
                        if reuse_research:
                            b = read_research()
                            if str(b.get("date")) != slot:
                                raise RuntimeError("research brief is not from requested day")
                        else:
                            b = run_research()
                        text = format_research(b, recovered)
                        met = {"shared_ledgers": True, "ideas_tested": b.get("ideas_tested"),
                               "approved_count": b.get("approved_count"),
                               "n_trials_to_date": b.get("n_trials_to_date")}
                        label = "Research " + slot + " CST"
                    else:
                        raise ValueError("unknown report")
                    met.update(slot=slot, source="local_reports", recovered=bool(recovered))
                    quiet = key == "pulse_4h" and not (met["live"]["losses"] + met["paper"]["losses"])
                    if quiet and not recovered:
                        c.execute("INSERT OR REPLACE INTO local_report_slots VALUES (?,?,?,?,?,?,?)",
                                  (key, slot, "QUIET", None, attempts, 0, stamp(now_cst())))
                        c.commit()
                        return {"key": key, "slot": slot, "status": "QUIET"}
                    # Persist before delivery so a restart cannot create a second report row.
                    cur = c.execute(
                        "INSERT INTO report_runs (report_key, report_name, generated_at, window_label, status,"
                        " delivery_channels, summary_text, metrics_json) VALUES (?,?,?,?,?,?,?,?)",
                        (key, NAMES[key], stamp(now_cst()), label, "OK",
                         "Reports tab" if quiet else "Chief Telegram", text, json.dumps(met)))
                    rid = cur.lastrowid
                    c.execute("INSERT OR REPLACE INTO local_report_slots VALUES (?,?,?,?,?,?,?)",
                              (key, slot, "QUIET" if quiet else "PENDING", rid, attempts, 0, stamp(now_cst())))
                    c.commit()
                    if quiet:
                        return {"key": key, "slot": slot, "status": "QUIET", "id": rid}
                text = c.execute("SELECT summary_text FROM report_runs WHERE id=?", (rid,)).fetchone()[0]
                sent = bool(sender(text))
                if sent:
                    c.execute("UPDATE local_report_slots SET status='DONE', attempts=?, retry_at=0, updated_at=? "
                              "WHERE report_key=? AND slot=?", (attempts, stamp(now_cst()), key, slot))
                    c.execute("UPDATE report_runs SET delivery_channels='Chief Telegram' WHERE id=?", (rid,))
                else:
                    c.execute("UPDATE local_report_slots SET status='PENDING', attempts=?, retry_at=?, updated_at=? "
                              "WHERE report_key=? AND slot=?", (attempts, time.time() + 300, stamp(now_cst()), key, slot))
                    c.execute("UPDATE report_runs SET delivery_channels='Reports tab (Telegram failed)' WHERE id=?", (rid,))
                c.commit()
                return {"key": key, "slot": slot, "status": "SENT" if sent else "DELIVERY_FAILED", "id": rid}
            except Exception as ex:
                c.rollback()
                log("%s %s failed: %s" % (key, slot, type(ex).__name__))
                c.execute("INSERT OR REPLACE INTO local_report_slots VALUES (?,?,?,?,?,?,?)",
                          (key, slot, "FAILED", rid, attempts, time.time() + 600, stamp(now_cst())))
                c.commit()
                return {"key": key, "slot": slot, "status": "FAILED", "error": type(ex).__name__, "id": rid}
        finally:
            c.close()


def _check(path=None):
    path = path or db_path()
    now = now_cst()
    jobs = due(now)
    c = connect(path)
    try:
        ensure(c)
        # Retry pending deliveries from earlier slots as well, without regenerating reports.
        pending = c.execute("SELECT report_key, slot FROM local_report_slots WHERE status='PENDING' "
                            "AND attempts < 4 AND retry_at <= ?", (time.time(),)).fetchall()
        known = {(k, s) for k, s, _ in jobs}
        for r in pending:
            k, s = r["report_key"], r["slot"]
            if (k, s) not in known:
                fmt_ = "%Y-%m-%d %H" if k == "pulse_4h" else "%Y-%m-%d"
                end = datetime.strptime(s, fmt_).replace(tzinfo=CST)
                jobs.append((k, s, end))
        for key, slot, end in jobs:
            row = c.execute("SELECT * FROM local_report_slots WHERE report_key=? AND slot=?", (key, slot)).fetchone()
            if row and (row["status"] in ("DONE", "QUIET") or row["attempts"] >= 4
                        or num(row["retry_at"]) > time.time()):
                continue
            w = _workers.get(key)
            if w is not None and w.is_alive():
                continue
            w = threading.Thread(target=_safe_execute, args=(key, slot, end, path),
                                 name="REPORT-" + key, daemon=True)
            _workers[key] = w
            w.start()
    finally:
        c.close()


def _safe_execute(*args):
    try:
        execute(*args)
    except Exception as ex:
        log("worker failed: " + type(ex).__name__)


def _safe_check():
    try:
        _check()
    except Exception as ex:
        log("scheduler failed: " + type(ex).__name__)
    finally:
        _tick_lock.release()


def tick():
    """Non-blocking scheduler check for Chief's periodic loop."""
    global _last_tick
    t = time.monotonic()
    if _last_tick and t - _last_tick < 30:
        return
    if not _tick_lock.acquire(blocking=False):
        return
    _last_tick = t
    try:
        threading.Thread(target=_safe_check, name="REPORT-SCHEDULER", daemon=True).start()
    except Exception:
        _tick_lock.release()
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("report", choices=list(NAMES))
    ap.add_argument("--db", default=None)
    ap.add_argument("--end", help="Window end, YYYY-MM-DD HH:MM CST")
    ap.add_argument("--preview", action="store_true", help="Print only; do not save or send")
    ap.add_argument("--recover", action="store_true")
    ap.add_argument("--reuse-research", action="store_true", help="Use today's already completed research run")
    a = ap.parse_args(argv)
    end = datetime.strptime(a.end, "%Y-%m-%d %H:%M").replace(tzinfo=CST) if a.end else now_cst()
    slot = end.strftime("%Y-%m-%d %H" if a.report == "pulse_4h" else "%Y-%m-%d")
    if a.preview:
        c = connect(a.db)
        try:
            if a.report == "pulse_4h":
                text, _ = build_pulse(c, end - timedelta(hours=4), end, a.recover)
            elif a.report == "daily_post_mortem":
                text, _ = build_daily(c, end - timedelta(hours=24), end)
            else:
                text = format_research(read_research(), a.recover)
        finally:
            c.close()
        print(text)
        return 0
    result = execute(a.report, slot, end, path=a.db, recovered=a.recover, reuse_research=a.reuse_research)
    print(json.dumps(result))
    return 0 if result["status"] in ("SENT", "QUIET", "ALREADY_DONE") else 1


if __name__ == "__main__":
    sys.exit(main())
