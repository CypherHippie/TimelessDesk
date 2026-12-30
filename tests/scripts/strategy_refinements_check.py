"""Unit tests for the 4 strategy refinements (offline, temp DB, no orders)."""
import os, sys, tempfile, time, sqlite3, shutil
SRC = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp(prefix="gb9_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
sys.path.insert(0, SRC)
os.chdir(SRC)
import db, prediction, desk, scorecard, risk

results = []
def check(name, cond, info=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(info)) if info != "" else ""))

db.init_db()
conn = db.connect()

# ---------------- 1. HIP-4 entry gates
def book(bids, asks, ts=None):
    return {"bids": bids, "asks": asks, "ts": ts, "fetched": time.time()}

good = book([(0.45, 600), (0.44, 300)], [(0.46, 500), (0.47, 300)])
ok, why, st = prediction.book_quality(good)
check("good book passes", ok, why)
thin = book([(0.45, 100), (0.44, 50)], [(0.46, 5000)])
ok, why, st = prediction.book_quality(thin)
check("thin bid depth (<$200) rejected", (not ok) and "bid depth" in why, why)
dust = book([(0.45, 500), (0.001, 1e6)], [(0.46, 500)])
ok, why, st = prediction.book_quality(dust)
check("dust bids far from best bid not counted as depth", ok, (why, round(st.get("bid_depth", 0), 2)))
wide = book([(0.40, 1000)], [(0.44, 1000)])   # spread 0.04 / mid 0.42 = 9.5%
ok, why, st = prediction.book_quality(wide)
check("relative spread > 4% rejected", (not ok) and "spread" in why, why)
okpct = book([(0.445, 1000)], [(0.46, 1000)])  # 0.015/0.4525 = 3.3%
ok, why, st = prediction.book_quality(okpct)
check("relative spread <= 4% passes", ok, why)
check("MIN_BID_DEPTH_USD == 200", prediction.MIN_BID_DEPTH_USD == 200.0)
check("MIN_HOURS_TO_EXPIRY == 6", prediction.MIN_HOURS_TO_EXPIRY == 6.0)
check("HIP-4 max per event == 2%", prediction.MAX_WEIGHT_PER_EVENT == 0.02)
check("HIP-4 max total exposure == 6%", prediction.MAX_TOTAL_EXPOSURE == 0.06)
check("quarter-Kelly cap 2%", prediction.quarter_kelly_weight(0.99, 0.10, 0.5) <= 0.02 + 1e-12,
      prediction.quarter_kelly_weight(0.99, 0.10, 0.5))

from datetime import datetime, timedelta, timezone
now_utc = datetime.now(timezone.utc)
ctxs = {"#1000": {"dayNtlVlm": "5000"}, "#1001": {"dayNtlVlm": "5000"}}
c4 = {"outcome": 100, "kind": "price", "sports": False, "model": {"perp": "BTC"}, "end": now_utc + timedelta(hours=4)}
ok, why, _ = prediction.ctx_prefilter(c4, ctxs, now_utc)
check("expiry < 6h rejected", (not ok) and "expiry" in why, why)
c8 = dict(c4, end=now_utc + timedelta(hours=8))
ok, why, _ = prediction.ctx_prefilter(c8, ctxs, now_utc)
check("expiry 8h passes prefilter", ok, why)

# ---------------- 1b. empty-book protection on the hip4-73134 ghost bid 0.0033
def add_pos(sleeve, symbol, mint, entry, last, side="LONG", status="OPEN", closed_at=None, pnl=0.0, reason=None, opened=None):
    stop = entry * 0.8
    cur = conn.execute("INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, pnl_usd,"
                       " qty, mint, last_price, remaining_frac, realized_usd, mode, closed_at, exit_reason)"
                       " VALUES (?,?,?,?,?,?,?,'%s',?, ?,?,?,1.0,0,'PAPER',?,?)" % status,
                       (opened or db.ts(), sleeve, symbol, side, entry, stop, 27.5, pnl, 27.5 / entry, mint, last, closed_at, reason))
    return cur.lastrowid

pid = add_pos("PREDICTION", "hip4-73134 [Yes]", "#731340", 0.4604, 0.4604)
ghost = book([(0.0033, 100000)], [(0.99, 10)])
prediction.fetch_book = lambda coin: ghost
prediction.fetch_settled = lambda oid: ("unsettled", None)
prediction.active_catalogue = lambda force=False: ({73134: {"outcome": 73134, "end": None, "raw": {}}}, {})
note = prediction.manage_positions(conn)
row = conn.execute("SELECT status, last_price FROM positions WHERE id=?", (pid,)).fetchone()
check("ghost bid 0.0033 does NOT stop out position", row["status"] == "OPEN", (row["status"], note))
check("ghost bid not stored as last_price", abs(row["last_price"] - 0.4604) < 1e-9, row["last_price"])
ev = conn.execute("SELECT detail FROM events WHERE kind='PREDICT_EMPTY_BOOK'").fetchall()
check("empty-book warning event logged", len(ev) == 1 and "holding" in ev[0][0], ev[0][0] if ev else None)
prediction.manage_positions(conn)
ev2 = conn.execute("SELECT COUNT(*) FROM events WHERE kind='PREDICT_EMPTY_BOOK'").fetchone()[0]
check("empty-book warning throttled", ev2 == 1, ev2)
# no bids at all -> hold
prediction.fetch_book = lambda coin: book([], [(0.5, 10)])
prediction.manage_positions(conn)
check("no-bid book holds position", conn.execute("SELECT status FROM positions WHERE id=?", (pid,)).fetchone()[0] == "OPEN")
# settlement to 0 closes cleanly at official outcome
prediction.fetch_settled = lambda oid: ("settled", {"settleFraction": 0.0})
prediction.manage_positions(conn)
row = conn.execute("SELECT status, last_price, exit_reason FROM positions WHERE id=?", (pid,)).fetchone()
check("settled outcome closes cleanly at official payout", row["status"] == "CLOSED" and row["last_price"] == 0.0 and "settled" in row["exit_reason"], tuple(row))

# real stop on a healthy book still fires (bid -22.9%, book not vanished)
pid2 = add_pos("PREDICTION", "hip4-78462 [Yes]", "#784620", 0.2486, 0.24)
prediction.fetch_book = lambda coin: book([(0.1916, 5000)], [(0.195, 5000)])
prediction.fetch_settled = lambda oid: ("unsettled", None)
prediction.active_catalogue = lambda force=False: ({78462: {"outcome": 78462, "end": None, "raw": {}}}, {})
prediction.manage_positions(conn)
row = conn.execute("SELECT status, exit_reason FROM positions WHERE id=?", (pid2,)).fetchone()
check("normal -22.9% stop on healthy book still closes", row["status"] == "CLOSED" and "stop loss" in row["exit_reason"], tuple(row))

# open_paper INSERT works (regression: '24 values for 23 columns')
prediction.fetch_book = lambda coin: good
cand = {"weight": 0.02, "slug": "hip4-999", "market_id": "999", "outcome": "Yes", "token_id": "#9990",
        "condition_id": "999", "entry": 0.465, "fee_rate": 0.00035, "question": "test", "p_est": 0.6,
        "edge": 0.1, "stressed_edge": 0.1}
conn.execute("UPDATE desk_state SET equity_usd=1000 WHERE id=1")
ok, why = prediction.open_paper(conn, cand)
check("open_paper inserts HIP-4 position (column/value fix)", ok, why)
if ok:
    r = conn.execute("SELECT size_usd, remaining_frac, realized_usd, entry_mint_sig FROM positions WHERE mint='#9990'").fetchone()
    check("open_paper size capped at 2% of equity", r["size_usd"] <= 20.0 + 1e-9, tuple(r))
    check("open_paper remaining_frac=1.0 / realized=-fee", r["remaining_frac"] == 1.0 and r["realized_usd"] < 0, tuple(r))

# ---------------- 2. funding noise
f = desk.funding_flip_adverse
check("LONG noise +0.000004 -> -0.000006 no alarm", not f("LONG", 0.000004, -0.000006))
check("SHORT noise -0.000008 -> +0.000013 no alarm", not f("SHORT", -0.000008, 0.000013))
check("SHORT noise +0.000001 -> -0.000050 no alarm (exactly -0.00005 boundary?)", f("SHORT", 0.000001, -0.000050))
check("LONG real adverse flip -0.000010 -> +0.000060 alarm", f("LONG", -0.000010, 0.000060))
check("SHORT real adverse flip +0.000010 -> -0.000060 alarm", f("SHORT", 0.000010, -0.000060))
check("LONG favourable flip +0.00006 -> -0.00006 no alarm", not f("LONG", 0.00006, -0.00006))
check("SHORT favourable flip -0.00006 -> +0.00006 no alarm", not f("SHORT", -0.00006, 0.00006))
check("LONG adverse jump +0.00001 -> +0.00007 alarm", f("LONG", 0.00001, 0.00007))
check("LONG small rise +0.00006 -> +0.00007 no alarm", not f("LONG", 0.00006, 0.00007))

# ---------------- 3. price feed thread
pid3 = add_pos("PERPS", "BTC", None, 90000.0, 90000.0)
desk.market.hl_all_mids = lambda: {"BTC": "90123.5", "ETH": "3000"}
pf = desk.PriceFeed()
pf.daemon = True
pf.start()
time.sleep(0.5)
mids, ts = desk.mids_snapshot()
age1 = desk.mids_age()
r = conn.execute("SELECT last_price, alarm_seen_at FROM positions WHERE id=?", (pid3,)).fetchone()
check("price feed populated mids cache", mids.get("BTC") == "90123.5", mids)
check("price feed last_mids_ts fresh < 2.5s", age1 is not None and age1 < 2.5, age1)
check("price feed updated PERPS last_price + alarm_seen_at", abs(r["last_price"] - 90123.5) < 1e-9 and time.time() - r["alarm_seen_at"] < 2.5, tuple(r))
time.sleep(4.0)
age2 = desk.mids_age()
check("price feed keeps refreshing (age < 2.5s after 4.5s)", age2 is not None and age2 < 2.5, age2)
desk.STOP.set()
pf.join(5)

# ALARM: stale l2Book timestamp but fresh allMids -> not blind; dead feed -> blind
class FakeAlarm(desk.Alarm):
    def __init__(self):
        self.conn = conn
        self.last_meme_check = {}
        self.exits = []
    def exit(self, pos, why):
        self.exits.append(why)
al = FakeAlarm()
stale_book = {"levels": [[{"px": "90100", "sz": "1"}], [{"px": "90110", "sz": "1"}]], "time": (time.time() - 30) * 1000}
desk.market.hl_book = lambda coin: stale_book
desk.market.hl_meta_ctxs = lambda: {"BTC": {"funding": "-0.000006"}}
conn.execute("UPDATE positions SET entry_funding=0.000004, alarm_seen_at=? WHERE id=?", (time.time() - 30, pid3))
with desk._MIDS_LOCK:
    desk._MIDS["ts"] = time.time()
pos = conn.execute("SELECT * FROM positions WHERE id=?", (pid3,)).fetchone()
al.watch(pos)
check("ALARM not blind when l2Book timestamp old but allMids fresh; funding noise no exit", al.exits == [], al.exits)
# feed dead > 5s and book stale -> blind exit
with desk._MIDS_LOCK:
    desk._MIDS["ts"] = time.time() - 10
conn.execute("UPDATE positions SET alarm_seen_at=? WHERE id=?", (time.time() - 6.0, pid3))
pos = conn.execute("SELECT * FROM positions WHERE id=?", (pid3,)).fetchone()
al.watch(pos)
check("ALARM still exits blind when feed truly stale > 5s", any("blind" in e for e in al.exits), al.exits)
# real adverse funding flip exits
al.exits.clear()
desk.market.hl_meta_ctxs = lambda: {"BTC": {"funding": "0.00007"}}
fresh_book = {"levels": [[{"px": "90100", "sz": "1"}], [{"px": "90110", "sz": "1"}]], "time": time.time() * 1000}
desk.market.hl_book = lambda coin: fresh_book
pos = conn.execute("SELECT * FROM positions WHERE id=?", (pid3,)).fetchone()
al.watch(pos)
check("ALARM exits on real adverse funding flip", any("funding flip against LONG" in e for e in al.exits), al.exits)

# ---------------- 4. scorecard views
add_pos("PREDICTION", "BTC-5M-UP", "123456", 0.5, 0.5, status="CLOSED", closed_at="2026-12-22 10:28:48 UTC-6", pnl=5.0, reason="take profit")
add_pos("PREDICTION", "some-polymarket-slug [No]", "999999", 0.5, 0.5, status="CLOSED", closed_at="2026-12-22 10:50:23 UTC-6", pnl=-2.0, reason="retired")
add_pos("PERPS", "DOGE", None, 1.0, 1.0, status="CLOSED", closed_at="2026-12-21 22:52:47 UTC-6", pnl=-0.88, reason="KILL SWITCH: KILL button from owner Telegram")
add_pos("PERPS", "SOL", None, 1.0, 1.0, status="CLOSED", closed_at="2026-12-21 23:00:00 UTC-6", pnl=3.0, reason="ALARM: stop")
views = scorecard.compute_all_views(conn)
a, s_, h = views["scorecard"], views["scorecard_since_reset"], views["scorecard_all"]
syms_a = {r["symbol"] for r in a["by_symbol"] if r["closed"]}
syms_h = {r["symbol"] for r in h["by_symbol"] if r["closed"]}
check("active excludes retired Polymarket", "BTC-5M-UP" not in syms_a and "some-polymarket-slug [No]" not in syms_a, syms_a)
check("active excludes KILL SWITCH drill closes", "DOGE" not in syms_a, syms_a)
check("active keeps strategy trades", "SOL" in syms_a and "hip4-78462 [Yes]" in syms_a, syms_a)
check("all history keeps everything", {"BTC-5M-UP", "DOGE", "some-polymarket-slug [No]"} <= syms_h, syms_h)
check("since_reset excludes trades closed before baseline", not ({r["symbol"] for r in s_["by_symbol"]} & {"BTC-5M-UP", "DOGE", "SOL", "some-polymarket-slug [No]"}), [r["symbol"] for r in s_["by_symbol"]])
ro = sqlite3.connect("file:" + os.environ["TIMELESS_DESK_DB"] + "?mode=ro", uri=True); ro.row_factory = sqlite3.Row
try:
    rv = scorecard.compute_all_views(ro)
    check("views computable on READ-ONLY connection (dashboard)", rv["scorecard"]["totals"]["closed"] == 3 and bool(rv["strategy_baseline_at"]), rv["scorecard"]["totals"])
except Exception as e:
    check("views computable on READ-ONLY connection (dashboard)", False, repr(e))
ro.close()
before = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
nb = db.set_strategy_baseline(conn, "2099-01-01 00:00:00 UTC-6")
v2 = scorecard.compute_all_views(conn)
check("reset baseline moves since_reset to empty without deleting rows", v2["scorecard_since_reset"]["totals"]["closed"] == 0 and conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == before and v2["scorecard_all"]["totals"]["closed"] == h["totals"]["closed"], (nb, v2["scorecard_since_reset"]["totals"]["closed"]))
check("baseline stored", bool(views["strategy_baseline_at"]), views["strategy_baseline_at"])
print("views totals closed: active=%d since_reset=%d all=%d baseline=%s" % (a["totals"]["closed"], s_["totals"]["closed"], h["totals"]["closed"], views["strategy_baseline_at"]))

conn.close()
shutil.rmtree(TMP, ignore_errors=True)
failed = [n for n, ok in results if not ok]
print("RESULT: %d/%d passed" % (len(results) - len(failed), len(results)))
print("ALL_UNIT_TESTS_PASSED" if not failed else "FAILED: %s" % failed)
