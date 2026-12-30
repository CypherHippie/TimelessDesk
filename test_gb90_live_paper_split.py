"""GB-90: LIVE and PAPER ledgers stay separate. Offline, temporary database only."""
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
TMP = tempfile.mkdtemp(prefix="gb90_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")

import db
import prediction
import prediction_poly as pp
import poly_live_exec as ple
import dashboard
import scorecard
import risk

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"
FUNDER = "0x" + "ab" * 20


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class SplitTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        path = os.path.join(TMP, self._testMethodName + ".sqlite")
        if os.path.exists(path):
            os.remove(path)
        self.stack.enter_context(mock.patch.object(db, "DB_PATH", path))
        db.init_db(path)
        self.conn = db.connect(path)
        self.addCleanup(self.conn.close)
        pp.ensure_tables(self.conn)
        self.conn.execute("CREATE TABLE IF NOT EXISTS excluded_bug_positions (position_id INTEGER PRIMARY KEY,"
                          " category TEXT, reason TEXT, pnl_usd REAL, excluded_at TEXT)")
        self.conn.execute("UPDATE desk_state SET equity_usd=1000, day_start_equity=1000, mode='PAPER',"
                          " live_max_usd=0, kill_switch=0 WHERE id=1")
        self.env = {"POLYMARKET_FUNDER_ADDRESS": FUNDER, "POLYMARKET_LIVE_ENABLED": "0"}
        self.stack.enter_context(mock.patch.object(ple, "_load_env", side_effect=lambda: dict(self.env)))
        self.balance = self.stack.enter_context(mock.patch.object(ple, "erc20_balance", return_value=52.063692))
        self.stack.enter_context(mock.patch.object(
            dashboard, "poly_live_readiness_snapshot", return_value={"ready": False, "checks": []}))
        self.stack.enter_context(mock.patch.object(
            socket.socket, "connect", side_effect=AssertionError("network disabled in GB-90 tests")))
        self.hip4 = self.stack.enter_context(mock.patch(
            "live_exec.place_hip4_order", side_effect=AssertionError("Polymarket must not send HIP-4 orders")))
        dashboard._gb90_wallet.update(addr=None, at=None, pusd=None, error=None, checked_at=None,
                                      busy=False, stale=False)
        dashboard.invalidate_state_cache()
        self.seq = 0

    def equity(self):
        return float(db.state(self.conn)["equity_usd"])

    def wait_wallet(self):
        end = time.time() + 5
        while time.time() < end:
            with dashboard._gb90_wallet_lock:
                if not dashboard._gb90_wallet["busy"]:
                    return
            time.sleep(0.01)
        self.fail("wallet refresh did not finish")

    def add(self, mode, sleeve="PREDICTION", status="CLOSED", pnl=0.0, fee=0.0, size=10.0):
        self.seq += 1
        now = db.ts()
        sym = "poly-BTC-15M-UP" if sleeve == "PREDICTION" else "BTC"
        entry = 0.5 if sleeve == "PREDICTION" else 100.0
        exit_px = entry * (1.0 + (pnl + fee) / size)
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, closed_at, sleeve, symbol, side, entry_price, stop_price, size_usd,"
            " status, pnl_usd, qty, mint, margin_usd, fees_usd, mode, last_price, remaining_frac, realized_usd, exit_reason)"
            " VALUES (?,?,?,?, 'LONG',?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, now if status == "CLOSED" else None, sleeve, sym, entry, entry * 0.5, size, status,
             pnl if status == "CLOSED" else 0.0, size / entry, "tok%d" % self.seq, size, fee, mode,
             exit_px if status == "CLOSED" else entry, 0.0 if status == "CLOSED" else 1.0,
             pnl if status == "CLOSED" else 0.0, "settled" if status == "CLOSED" else None))
        pid = cur.lastrowid
        tm = mode or "PAPER"
        self.conn.execute(
            "INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd, mode, note)"
            " VALUES (?,?,?,?, 'BUY','LIMIT_FILL',?,?,0,?,?)", (now, pid, sleeve, sym, entry, size, tm, "entry"))
        if status == "CLOSED":
            self.conn.execute(
                "INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd, mode, note)"
                " VALUES (?,?,?,?, 'SELL','EXIT',?,?,?,?,?)", (now, pid, sleeve, sym, exit_px, size, fee, tm, "exit"))
        return pid

    def paper_fixture(self):
        return {
            "paper_win": self.add("PAPER", pnl=4.0, fee=0.2),
            "legacy": self.add(None, pnl=-2.0, fee=0.1),
            "paper_open": self.add("PAPER", status="OPEN", size=12.0),
            "perp_closed": self.add("PAPER", sleeve="PERPS", pnl=7.0, fee=0.3),
            "perp_open": self.add("PAPER", sleeve="PERPS", status="OPEN", size=20.0),
        }

    def mixed_fixture(self):
        ids = self.paper_fixture()
        ids.update({
            "live_win": self.add("LIVE", pnl=3.0, fee=0.25, size=6.0),
            "live_loss": self.add("LIVE", pnl=-5.0, fee=0.15, size=5.0),
            "live_open": self.add("LIVE", status="OPEN", fee=0.1, size=8.0),
            "live_bug": self.add("LIVE", pnl=-100.0, fee=9.0),
            "live_perp": self.add("LIVE", sleeve="PERPS", pnl=50.0, fee=2.0),
        })
        self.conn.execute("INSERT INTO excluded_bug_positions (position_id, category, reason) VALUES (?,'test','test')",
                          (ids["live_bug"],))
        return ids

    def state(self):
        dashboard.build_state()
        self.wait_wallet()
        return json.loads(json.dumps(dashboard.build_state(), default=str))

    def test_equity_curve_excludes_live_trades(self):
        self.paper_fixture()
        before = dashboard.equity_curve(self.conn, 1009.0)
        self.assertAlmostEqual(before[-2]["equity"], risk.PAPER_STARTING_EQUITY_USD + 9.0)
        self.add("LIVE", pnl=80.0, fee=1.0)
        self.add("LIVE", sleeve="PERPS", pnl=-30.0)
        # An orphan LIVE trade must also stay out of the PAPER curve.
        self.conn.execute(
            "INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd, mode)"
            " VALUES (?,NULL,'PREDICTION','poly-BTC-15M-UP','BUY','LIMIT_FILL',0.5,5,2,'LIVE')", (db.ts(),))
        after = dashboard.equity_curve(self.conn, 1009.0)
        self.assertEqual(before, after)

    def test_live_ledger_and_paper_stats_are_separate(self):
        self.paper_fixture()
        base = self.state()
        # Rebuild a clean comparison by adding only live rows.
        live = {
            "win": self.add("LIVE", pnl=3.0, fee=0.25, size=6.0),
            "loss": self.add("LIVE", pnl=-5.0, fee=0.15, size=5.0),
            "open": self.add("LIVE", status="OPEN", fee=0.1, size=8.0),
            "bug": self.add("LIVE", pnl=-100.0, fee=9.0),
            "perp": self.add("LIVE", sleeve="PERPS", status="OPEN", size=40.0),
        }
        self.conn.execute("INSERT INTO excluded_bug_positions (position_id, category, reason) VALUES (?,'test','test')",
                          (live["bug"],))
        s = self.state()
        L = s["poly_live_ledger"]
        self.assertIs(L["armed"], False)
        self.assertEqual(L["funder_address"], FUNDER)
        self.assertAlmostEqual(L["wallet_pusd"], 52.063692)
        self.assertEqual(L["live_max_usd"], 0.0)
        self.assertEqual(L["live_max_bet_usd"], 0.0)
        self.assertEqual(L["open_count"], 1)
        self.assertAlmostEqual(L["open_exposure_usd"], 8.0)
        self.assertEqual((L["closed_count"], L["wins"], L["losses"]), (2, 1, 1))
        self.assertAlmostEqual(L["realized_pnl_usd"], -2.0)
        self.assertAlmostEqual(L["fees_usd"], 0.5)

        self.assertEqual(s["closed_stats"], base["closed_stats"])
        self.assertEqual(s["closed_stats"]["n"], 3)
        self.assertAlmostEqual(s["closed_stats"]["realized"], 9.0)
        self.assertEqual(s["poly_arena"]["stats"], base["poly_arena"]["stats"])
        self.assertAlmostEqual(s["prediction"]["realized_pnl_usd"], 2.0)
        self.assertEqual(s["prediction"], base["prediction"])
        self.assertEqual(s["scorecard_all"], base["scorecard_all"])
        self.assertEqual(s["gb50"]["scorecard"], base["gb50"]["scorecard"])
        self.assertEqual(s["cockpit49"]["telemetry"]["exposure_usd"], base["cockpit49"]["telemetry"]["exposure_usd"])
        self.assertEqual(s["paper_trading_pnl_usd"], base["paper_trading_pnl_usd"])
        self.assertEqual(s["equity_curve"], base["equity_curve"])
        self.assertEqual(s["desk_state"]["mode"], "PAPER")

        q = dashboard.build_quant()
        self.assertEqual(q["kpis"]["open_exposure_usd"], 32.0)
        self.assertTrue(all(f["mode"] == "PAPER" for f in q["trade_tape"]["fills"]))

    def test_api_rows_carry_normalized_mode(self):
        ids = self.mixed_fixture()
        # The position is authoritative even if a linked trade has a stale mode.
        self.conn.execute("UPDATE trades SET mode='PAPER' WHERE position_id=?", (ids["live_win"],))
        s = self.state()
        expected = {r["id"]: ("LIVE" if r["mode"] == "LIVE" else "PAPER")
                    for r in self.conn.execute("SELECT id, mode FROM positions")}
        for key in ("positions", "closed_positions"):
            self.assertTrue(s[key])
            for p in s[key]:
                self.assertIn(p["mode"], ("LIVE", "PAPER"))
                self.assertEqual(p["mode"], expected[p["id"]])
        for p in s["poly_arena"]["closed"]:
            self.assertEqual(p["mode"], expected[p["id"]])
        self.assertTrue(s["trades"])
        for t in s["trades"]:
            self.assertIn(t["mode"], ("LIVE", "PAPER"))
            self.assertEqual(t["mode"], expected[t["position_id"]])
        self.assertEqual({p["mode"] for p in s["positions"]}, {"LIVE", "PAPER"})

    def test_filtered_history_keeps_older_live_rows(self):
        live = self.add("LIVE", pnl=1.0)
        for _ in range(32):
            self.add("PAPER", pnl=1.0)
        s = self.state()
        self.assertNotIn(live, [p["id"] for p in s["closed_positions"]])
        v = s["mode_views"]["LIVE"]
        self.assertEqual([p["id"] for p in v["closed_positions"]], [live])
        self.assertEqual([p["id"] for p in v["poly_closed"]], [live])
        self.assertEqual(len(v["trades"]), 2)
        self.assertTrue(all(t["mode"] == "LIVE" for t in v["trades"]))

    def test_wallet_cache_and_failure_throttling(self):
        dashboard.gb90_wallet_snapshot()
        self.wait_wallet()
        for _ in range(5):
            w = dashboard.gb90_wallet_snapshot()
            self.assertAlmostEqual(w["wallet_pusd"], 52.063692)
        self.assertEqual(self.balance.call_count, 1)
        self.assertGreaterEqual(dashboard.GB90_WALLET_TTL, 30)
        self.assertLessEqual(dashboard.GB90_WALLET_TTL, 60)

        self.balance.side_effect = RuntimeError("offline")
        dashboard._gb90_wallet["at"] -= dashboard.GB90_WALLET_TTL + 1
        dashboard.gb90_wallet_snapshot()
        self.wait_wallet()
        for _ in range(5):
            w = dashboard.gb90_wallet_snapshot()
        self.assertEqual(self.balance.call_count, 2)
        self.assertTrue(w["wallet_stale"])
        self.assertAlmostEqual(w["wallet_pusd"], 52.063692)

    def test_dashboard_ledger_is_read_only(self):
        self.mixed_fixture()
        before = [tuple(r) for r in self.conn.execute("SELECT * FROM positions ORDER BY id")]
        trades = [tuple(r) for r in self.conn.execute("SELECT * FROM trades ORDER BY id")]
        ro = dashboard.ro_connect()
        try:
            dashboard.gb90_poly_live_ledger(ro)
        finally:
            ro.close()
        self.state()
        self.assertEqual(before, [tuple(r) for r in self.conn.execute("SELECT * FROM positions ORDER BY id")])
        self.assertEqual(trades, [tuple(r) for r in self.conn.execute("SELECT * FROM trades ORDER BY id")])

    def test_armed_status_reports_polymarket_caps(self):
        self.env.update({"POLYMARKET_LIVE_ENABLED": "1", "POLYMARKET_LIVE_MAX_USD": "30"})
        with mock.patch.object(ple, "live_enabled", return_value=True):
            L = dashboard.gb90_poly_live_ledger(self.conn)
        self.wait_wallet()
        self.assertTrue(L["armed"])
        self.assertEqual(L["live_max_usd"], 30.0)
        self.assertEqual(L["live_max_bet_usd"], 10.0)
        self.assertFalse(ple.live_enabled(self.conn))

    def order(self, live_id=None):
        self.seq += 1
        now = time.time()
        cur = self.conn.execute(
            "INSERT INTO prediction_poly_orders (created_at, created_epoch, slug, coin, timeframe, direction, question,"
            " token_id, condition_id, start_ts, end_ts, s_open, s_entry, limit_px, size_usd, p_est, edge, stressed_edge,"
            " fee_rate, tick, status, status_epoch, note, live_order_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING', ?, ?, ?)",
            (db.ts(), now, "btc-updown-15m-%d" % self.seq, "BTC", "15m", "Up", "Bitcoin Up or Down",
             "tok%d" % self.seq, "cond%d" % self.seq, now - 60, now + 600, 100.0, 100.0, 0.75, 12.0,
             0.85, 0.1, 0.08, 0.07, 0.01, now, "resting maker BUY", live_id))
        return self.get_order(cur.lastrowid)

    def get_order(self, oid):
        return self.conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (oid,)).fetchone()

    def pos(self, pid):
        return self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()

    def trade_modes(self, pid):
        return [r[0] for r in self.conn.execute("SELECT mode FROM trades WHERE position_id=? ORDER BY id", (pid,))]

    def test_live_fill_and_exit_do_not_change_paper_equity(self):
        paper = self.add("PAPER", pnl=4.0)
        historical = tuple(self.pos(paper))
        o = self.order()
        result = {"ok": True, "dry_run": False, "order_id": "0xLIVE",
                  "payload": {"size_usd": 6.0}}
        with mock.patch.object(pp, "is_poly_live_armed", return_value=True), \
             mock.patch.object(ple, "place_maker_limit_buy", return_value=result):
            pp._poly_live_entry_hook(self.conn, {"token_id": o["token_id"], "maker_px": 0.75}, 12.0, o["id"])

        # Switching back to PAPER before the fill must not relabel a real order.
        with mock.patch.object(pp, "fee_for", return_value=0.2):
            pid = pp._fill_order(self.conn, o, time.time())
        p = self.pos(pid)
        self.assertEqual(p["mode"], "LIVE")
        self.assertAlmostEqual(p["size_usd"], 6.0)
        self.assertAlmostEqual(self.equity(), 1000.0)

        realized = prediction.close_paper(self.conn, p, 1.0, "Polymarket window settled -> $1.00", 0.1)
        self.assertAlmostEqual(realized, 1.9)
        self.assertEqual(self.pos(pid)["status"], "CLOSED")
        self.assertEqual(self.trade_modes(pid), ["LIVE", "LIVE"])
        self.assertAlmostEqual(self.equity(), 1000.0)
        self.hip4.assert_not_called()
        self.assertEqual(tuple(self.pos(paper)), historical)

    def test_live_loss_and_stale_close_row(self):
        o = self.order("0xLIVE2")
        pid = pp._fill_order(self.conn, o, time.time())
        stale = dict(self.pos(pid))
        stale["mode"] = "PAPER"
        prediction.close_paper(self.conn, stale, 0.0, "Polymarket window settled -> $0.00", 0.0)
        self.assertAlmostEqual(self.pos(pid)["pnl_usd"], -12.0)
        self.assertEqual(self.trade_modes(pid), ["LIVE", "LIVE"])
        self.assertAlmostEqual(self.equity(), 1000.0)
        self.hip4.assert_not_called()

    def test_live_order_without_exchange_id_is_still_live(self):
        o = self.order()
        with mock.patch.object(pp, "is_poly_live_armed", return_value=True), \
             mock.patch.object(ple, "place_maker_limit_buy", return_value={"ok": True, "dry_run": False}):
            pp._poly_live_entry_hook(self.conn, {"token_id": o["token_id"], "maker_px": 0.75}, 12.0, o["id"])
        pid = pp._fill_order(self.conn, self.get_order(o["id"]), time.time())
        self.assertEqual(self.pos(pid)["mode"], "LIVE")

    def test_paper_fill_and_exit_unchanged(self):
        o = self.order()
        self.assertIsNone(pp._poly_live_entry_hook(self.conn, {"token_id": o["token_id"], "maker_px": 0.75},
                                                   12.0, o["id"]))
        with mock.patch.object(pp, "fee_for", return_value=0.2):
            pid = pp._fill_order(self.conn, o, time.time())
        p = self.pos(pid)
        self.assertEqual(p["mode"], "PAPER")
        self.assertAlmostEqual(p["size_usd"], 12.0)
        self.assertAlmostEqual(self.equity(), 999.8)
        prediction.close_paper(self.conn, p, 1.0, "Polymarket window settled -> $1.00", 0.1)
        self.assertAlmostEqual(self.equity(), 1003.7)
        self.assertEqual(self.trade_modes(pid), ["PAPER", "PAPER"])
        notes = [r[0] for r in self.conn.execute("SELECT note FROM trades WHERE position_id=? ORDER BY id", (pid,))]
        self.assertTrue(notes[0].startswith("PAPER PREDICTION maker buy"))

    def test_failed_or_dry_run_live_order_remains_paper(self):
        for result in ({"ok": False, "dry_run": False, "error": "blocked"},
                       {"ok": True, "dry_run": True, "order_id": "dry-run-id"}):
            o = self.order()
            with mock.patch.object(pp, "is_poly_live_armed", return_value=True), \
                 mock.patch.object(ple, "place_maker_limit_buy", return_value=dict(result)):
                pp._poly_live_entry_hook(self.conn, {"token_id": o["token_id"], "maker_px": 0.75}, 12.0, o["id"])
            with mock.patch.object(ple, "live_enabled", return_value=True):
                pid = pp._fill_order(self.conn, self.get_order(o["id"]), time.time())
            self.assertEqual(self.pos(pid)["mode"], "PAPER")
            self.assertEqual(self.trade_modes(pid), ["PAPER"])

    def test_manual_paper_settle_refuses_live_position(self):
        pid = pp._fill_order(self.conn, self.order("0xLIVE3"), time.time())
        with mock.patch.object(dashboard, "_gb63_poly_best_bid", return_value=0.8):
            code, _ = dashboard._gb63_settle_poly(self.conn, pid)
        self.assertEqual(code, 403)
        self.assertEqual(self.pos(pid)["status"], "OPEN")
        self.assertAlmostEqual(self.equity(), 1000.0)

    def test_dashboard_markup_and_safety_locks(self):
        html = dashboard.HTML
        for text in ("Polymarket LIVE Wallet", 'data-gb90="ALL"', 'data-gb90="LIVE"', 'data-gb90="PAPER"',
                     "td-ledger-mode-filter", 'id="gb90TradeList"'):
            self.assertIn(text, html)
        with open(os.path.join(HERE, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)
        # The development box stays locked; the PC may be armed by the owner.
        self.assertIsInstance(pp.PAPER_ONLY, bool)
        if os.name != "nt":
            self.assertIs(pp.PAPER_ONLY, True)
        with mock.patch.object(pp, "PAPER_ONLY", True):
            self.assertFalse(pp.is_poly_live_armed(self.conn))


import quant_telemetry as qt


class AllTabsSplitTest(unittest.TestCase):
    """Every dashboard tab reads one ledger, or two separately labeled ledgers."""
    setUpBase = SplitTest.setUp
    add = SplitTest.add
    paper_fixture = SplitTest.paper_fixture
    mixed_fixture = SplitTest.mixed_fixture
    wait_wallet = SplitTest.wait_wallet
    order = SplitTest.order
    get_order = SplitTest.get_order

    def setUp(self):
        self.setUpBase()
        qt.ensure_table(self.conn)
        qt.ensure_alo_table(self.conn)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS report_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, report_key TEXT NOT NULL, report_name TEXT NOT NULL,
            generated_at TEXT NOT NULL, window_label TEXT DEFAULT '', status TEXT DEFAULT 'OK',
            delivery_channels TEXT DEFAULT '', summary_text TEXT NOT NULL, metrics_json TEXT DEFAULT '{}')""")
        self.stack.enter_context(mock.patch.object(dashboard, "_build_intel_base", side_effect=lambda: {}))
        self.stack.enter_context(mock.patch.object(dashboard, "BASE", TMP))
        self.conn.commit()

    def api(self, endpoint, mode=None, clear=True, expect=200):
        self.conn.commit()
        if clear:
            dashboard.invalidate_state_cache()
            for cache in [dashboard._reports_cache, dashboard._quant_cache] + list(
                    dashboard._reports_mode_cache.values()) + list(dashboard._quant_mode_cache.values()):
                cache["raw"] = None
        h = dashboard.Handler.__new__(dashboard.Handler)
        h.path = endpoint + ("" if mode is None else "?mode=" + mode)
        h.headers = {"Host": "127.0.0.1:8787"}
        result = {}

        def send(code, body, ctype, extra_headers=None):
            result["code"] = code
            result["body"] = body
        h._send = send
        h.do_GET()
        self.assertEqual(result["code"], expect, (h.path, result.get("body")))
        body = result["body"]
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        return json.loads(body)

    def assert_mode(self, items, mode, system=False):
        allowed = {mode, "SYSTEM"} if system else {mode}
        for item in items or []:
            self.assertIn(item.get("mode"), allowed, item)

    def fixture(self, live=True):
        ids = self.mixed_fixture() if live else self.paper_fixture()
        if live:
            ids["live_perp_open"] = self.add("LIVE", sleeve="PERPS", status="OPEN", size=40.0)
        now = db.ts()
        modes = ("PAPER", "LIVE") if live else ("PAPER",)
        for m in modes:
            statuses = ("FILLED", "EXPIRED") if m == "PAPER" else ("FILLED", "FILLED", "FILLED", "PENDING")
            for status in statuses:
                o = self.order(("0xLIVE%d" % self.seq) if m == "LIVE" else None)
                self.conn.execute("UPDATE prediction_poly_orders SET status=? WHERE id=?", (status, o["id"]))
            pid = ids["perp_open"] if m == "PAPER" else ids["live_perp_open"]
            cur = self.conn.execute(
                "INSERT INTO orders(created_at,sleeve,symbol,side,limit_price,size_usd,status,updated_at)"
                " VALUES (?,'PERPS','BTC','BUY',100,10,'OPEN',?)", (now, now))
            self.conn.execute(
                "INSERT INTO alo_entry_telemetry(order_id,position_id,quote_epoch,quote_time_cst,symbol,side,mode,outcome)"
                " VALUES (?,?,?,?, 'BTC','BUY',?,?)",
                (cur.lastrowid, pid, time.time(), now, m, "FILLED" if m == "LIVE" else "CANCELED"))
            self.conn.execute(
                "INSERT INTO decisions(created_at,sleeve,symbol,action,reason) VALUES (?,'PERPS','BTC','TRADE',?)",
                (now, "[%s] %s decision" % (m, m)))
            self.conn.execute(
                "INSERT INTO queue_messages(created_at,sender,topic,sleeve,payload_json) VALUES (?,'HOUND','shadow.view','PERPS',?)",
                (now, json.dumps({"mode": m, "symbol": "BTC", "vote": m, "why": m + " signal"})))
            self.conn.execute("INSERT INTO events(created_at,kind,detail) VALUES (?,?,?)",
                              (now, "POLY_LIVE_ORDER" if m == "LIVE" else "PAPER_FAUCET", m + " event"))
            self.conn.execute(
                "INSERT INTO lessons(created_at,sleeve,symbol,lesson,check_rule) VALUES (?,'MEMES','UNIQUE',?,'check')",
                (now, "[%s] %s lesson" % (m, m)))
        self.conn.execute("INSERT INTO events(created_at,kind,detail) VALUES (?,'RESTART_PLANNED','dashboard')", (now,))
        for r in self.conn.execute("SELECT * FROM positions").fetchall():
            qt.record_fill_markout(self.conn, r["id"], sleeve=r["sleeve"], symbol=r["symbol"], side="LONG",
                                   fill_price=r["entry_price"])
        self.conn.commit()
        return ids

    def dump(self):
        self.conn.commit()
        out = {}
        for (name,) in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall():
            out[name] = [tuple(r) for r in self.conn.execute('SELECT * FROM "%s"' % name)]
        return out

    def test_tab1_overview_separates_equity_kpis_and_positions(self):
        ids = self.fixture()
        dashboard.build_state()
        self.wait_wallet()
        paper = self.api("/api/state", "PAPER")
        live = self.api("/api/state", "LIVE")
        both = self.api("/api/state", "ALL")
        p, l = paper["summary"], live["summary"]
        self.assertEqual((p["closed"], p["open"]), (3, 2))
        self.assertAlmostEqual(p["realized_pnl_usd"], 9.0)
        self.assertAlmostEqual(p["open_exposure_usd"], 32.0)
        self.assertAlmostEqual(p["equity_usd"], 1000.0)
        self.assertAlmostEqual(p["win_rate"], 200.0 / 3.0)
        self.assertEqual((l["closed"], l["open"], l["wins"], l["losses"]), (3, 2, 2, 1))
        self.assertAlmostEqual(l["realized_pnl_usd"], 48.0)
        self.assertAlmostEqual(l["open_exposure_usd"], 48.0)
        # GB-96: LIVE equity includes open Polymarket positions at their current value.
        self.assertAlmostEqual(l["equity_usd"], 60.063692)
        self.assertAlmostEqual(l["max_drawdown_usd"], 5.0)
        self.assertAlmostEqual(live["equity_curve"][-1]["equity"], 48.0)
        for m, v in (("PAPER", paper), ("LIVE", live)):
            self.assertEqual(v["ledger_mode"], m)
            for key in ("positions", "closed_positions", "trades", "equity_curve"):
                self.assertTrue(v[key], key)
                self.assert_mode(v[key], m)
            self.assertEqual(v["desk_state"]["mode"], "PAPER")
            self.assertEqual(v["desk_state"]["live_max_usd"], 0.0)
            self.assertEqual(both["ledger_views"][m]["summary"], v["summary"])
        self.assertEqual(set(both["ledger_views"]), {"PAPER", "LIVE"})
        self.assertNotIn(ids["live_bug"], [x["id"] for x in live["closed_positions"]])

    def test_tab1_empty_live_does_not_fall_back_to_paper(self):
        self.fixture(live=False)
        live = self.api("/api/state", "LIVE")
        self.assertTrue(live["summary"]["empty"])
        self.assertEqual(live["summary"]["closed"], 0)
        self.assertEqual(live["summary"]["realized_pnl_usd"], 0)
        self.assertIsNone(live["summary"]["win_rate"])
        for key in ("positions", "closed_positions", "trades", "equity_curve", "decisions", "queue", "orders"):
            self.assertEqual(live[key], [], key)
        self.assertEqual(self.api("/api/state", "PAPER")["summary"]["closed"], 3)

    def test_tab1_perps_and_perp_orders(self):
        ids = self.fixture()
        expected = {"PAPER": (7.0, 20.0, ids["perp_open"]), "LIVE": (50.0, 40.0, ids["live_perp_open"])}
        for m, (pnl, exposure, opened) in expected.items():
            v = self.api("/api/state", m)
            perps = v["summary"]["perps"]
            self.assertAlmostEqual(perps["realized_pnl_usd"], pnl)
            self.assertAlmostEqual(perps["open_exposure_usd"], exposure)
            self.assertEqual((perps["closed"], perps["open"]), (1, 1))
            self.assertEqual([p["id"] for p in v["positions"] if p["sleeve"] == "PERPS"], [opened])
            self.assertEqual(v["slots"]["perps_open"], 1)
            self.assertEqual(len(v["orders"]), 1)
            self.assert_mode(v["orders"], m)
            self.assert_mode(v["orders_recent"], m)

    def test_tab2_swarm_and_tab4_intel(self):
        self.fixture()
        for m in ("PAPER", "LIVE"):
            v = self.api("/api/state", m)
            self.assertEqual(v["counts"]["decisions_total"], 1)
            self.assertEqual(v["counts"]["queue_total"], 1)
            self.assertEqual(len(v["queue"]), 1)
            self.assert_mode(v["queue"], m)
            self.assertIn(m + " signal", json.dumps(v["queue"]))
            self.assert_mode(list((v["swarm"].get("latest") or {}).values()), m)
            intel = self.api("/api/intel", m)
            self.assertEqual(intel["shadow"]["BTC"]["vote"], m)
            self.assertEqual(intel["shadow"]["BTC"]["mode"], m)
            self.assertEqual(len(intel["positions"]), 2)
            self.assert_mode(intel["positions"], m)
        both = self.api("/api/intel", "ALL")
        self.assertEqual(both["by_mode"]["PAPER"]["shadow"]["BTC"]["vote"], "PAPER")
        self.assertEqual(both["by_mode"]["LIVE"]["shadow"]["BTC"]["vote"], "LIVE")

    def test_tab3_polymarket_orders_fills_and_history(self):
        self.fixture()
        for m, total, filled, rate, pnl in (("PAPER", 2, 1, 50.0, 2.0), ("LIVE", 4, 3, 100.0, -2.0)):
            v = self.api("/api/state", m)
            self.assertEqual(len(v["poly_orders"]), total)
            self.assert_mode(v["poly_orders"], m)
            self.assertEqual(v["poly_arena"]["orders"], v["poly_orders"])
            fills = v["fills"]["poly"]
            self.assertEqual((fills["total_orders"], fills["filled"]), (total, filled))
            self.assertAlmostEqual(fills["fill_rate_pct"], rate)
            self.assertAlmostEqual(v["summary"]["poly"]["realized_pnl_usd"], pnl)
            self.assertEqual(len(v["poly_closed"]), 2)
            self.assert_mode(v["poly_closed"], m)
            self.assert_mode(v["poly_arena"]["closed"], m)

    def test_history_trades_events_and_lessons(self):
        ids = self.fixture()
        self.conn.execute("UPDATE trades SET mode='PAPER' WHERE position_id=?", (ids["live_win"],))
        for m in ("PAPER", "LIVE"):
            v = self.api("/api/state", m)
            for key in ("trades", "decisions", "queue", "lessons", "closed_positions"):
                self.assertTrue(v[key], key)
                self.assert_mode(v[key], m)
            self.assert_mode(v["events"], m, system=True)
            self.assertIn(m + " event", [e["detail"] for e in v["events"]])
            other = "LIVE" if m == "PAPER" else "PAPER"
            self.assertNotIn(other + " event", [e["detail"] for e in v["events"]])
            self.assertIn("SYSTEM", [e["mode"] for e in v["events"]])
            self.assertEqual([x["lesson"] for x in v["lessons"]], ["[%s] %s lesson" % (m, m)])
            for t in v["trades"]:
                actual = self.conn.execute("SELECT mode FROM positions WHERE id=?", (t["position_id"],)).fetchone()[0]
                self.assertEqual(actual or "PAPER", m)

    def test_tab5_reports_metadata_defaults_and_filters(self):
        now = db.ts()
        data = [
            ("legacy", "{}", "PAPER"),
            ("paper", '{"mode":"PAPER"}', "PAPER"),
            ("live", '{"mode":"LIVE"}', "LIVE"),
            ("nested", '{"metadata":{"ledger_mode":"LIVE"}}', "LIVE"),
            ("[LIVE] prefixed", "{}", "LIVE"),
            ("invalid metadata", "not json", "PAPER"),
        ]
        for text, metrics, _ in data:
            self.conn.execute(
                "INSERT INTO report_runs(report_key,report_name,generated_at,summary_text,metrics_json)"
                " VALUES ('hourly_chief','Hourly',?,?,?)", (now, text, metrics))
        for m in ("PAPER", "LIVE"):
            r = self.api("/api/reports", m)
            self.assertEqual(r["mode"], m)
            self.assertEqual({x["summary_text"] for x in r["history"]}, {t for t, _, mode in data if mode == m})
            self.assertEqual(r["total_runs"], 3)
            self.assert_mode(r["history"], m)
            self.assertEqual(next(x for x in r["roster"] if x["key"] == "hourly_chief")["runs"], 3)
        both = self.api("/api/reports", "ALL")
        self.assertTrue(both["separated"])
        self.assertEqual(len(both["history"]), 6)
        for m in ("PAPER", "LIVE"):
            self.assert_mode(both["by_mode"][m]["history"], m)

    def test_tab6_quant_all_metrics_are_separated(self):
        self.paper_fixture()
        self.conn.commit()
        before = self.api("/api/quant", "PAPER")
        empty = self.api("/api/quant", "LIVE")
        self.assertTrue(empty["ok"])
        self.assertTrue(empty["empty"])
        self.assertEqual(empty["empty_message"], "No LIVE trades yet")
        self.assertEqual(empty["trade_tape"]["fills"], [])
        self.assertEqual(empty["monte_carlo"]["sample_n"], 0)
        self.assertEqual(empty["kpis"]["open_exposure_usd"], 0)
        for key, value in empty["quant_telemetry"].items():
            if isinstance(value, dict):
                self.assertNotIn("error", value, key)
        self.assertEqual(empty["quant_telemetry"]["fill_markouts"]["total"], 0)
        self.assertEqual(empty["quant_telemetry"]["poly_clob_fill_telemetry"]["total_orders"], 0)

        ids = self.fixture()
        self.stack.enter_context(mock.patch.object(qt, "load_btc_cache", return_value=([], None)))
        paper = self.api("/api/quant")
        live = self.api("/api/quant", "LIVE")
        both = self.api("/api/quant", "ALL")
        self.assertEqual(paper["mode"], "PAPER")
        self.assertEqual(live["mode"], "LIVE")
        self.assertFalse(live["empty"])
        self.assertEqual(before["monte_carlo"]["total_pnl_usd"], 9.0)
        for m, q, pnl, exposure in (("PAPER", paper, 18.0, 64.0), ("LIVE", live, 48.0, 48.0)):
            self.assertTrue(q["ok"], q)
            self.assertAlmostEqual(q["monte_carlo"]["total_pnl_usd"], pnl)
            self.assertEqual(q["monte_carlo"]["sample_n"], 6 if m == "PAPER" else 3)
            self.assertAlmostEqual(q["kpis"]["open_exposure_usd"], exposure)
            self.assert_mode(q["trade_tape"]["fills"], m)
            self.assert_mode(q["terminal"]["lines"], m, system=True)
            t = q["quant_telemetry"]
            for key, value in t.items():
                if isinstance(value, dict):
                    self.assertNotIn("error", value, key)
            expected_marks = self.conn.execute(
                "SELECT COUNT(*) FROM fill_markouts f JOIN positions p ON p.id=f.position_id"
                " WHERE COALESCE(p.mode,'PAPER')=?",
                (m,)).fetchone()[0]
            self.assertEqual(t["fill_markouts"]["total"], expected_marks)
            self.assertEqual(t["perps_alpha_beta"]["clean_closed_perps"], 2 if m == "PAPER" else 1)
            self.assertAlmostEqual(t["perps_alpha_beta"]["total_perps_pnl_usd"], 14.0 if m == "PAPER" else 50.0)
            self.assertEqual(t["poly_clob_fill_telemetry"]["total_orders"], 2 if m == "PAPER" else 4)
            self.assertEqual(t["alo_fill_telemetry"]["attempts"], 1)
            self.assertEqual(t["alo_fill_telemetry"]["filled"], 0 if m == "PAPER" else 1)
            self.assertEqual(both["by_mode"][m]["quant_telemetry"], t)
            self.assertEqual(qt.compute_quant_metrics(self.conn, mode=m), t)
        self.assertEqual(both["mode"], "ALL")
        self.assertTrue(both["separated"])
        self.assertEqual(both["primary_mode"], "PAPER")
        metrics = qt.compute_quant_metrics(self.conn, mode="ALL")
        self.assertEqual(set(metrics["by_mode"]), {"PAPER", "LIVE"})
        self.assertEqual(qt.compute_quant_metrics(self.conn), metrics["by_mode"]["PAPER"])

    def test_live_data_does_not_change_paper_quant(self):
        self.fixture(live=False)
        before = self.api("/api/quant", "PAPER")
        pid = self.add("LIVE", pnl=-4.0)
        self.add("LIVE", sleeve="PERPS", pnl=90.0)
        o = self.order("0xLIVE-extra")
        self.conn.execute("UPDATE prediction_poly_orders SET status='FILLED' WHERE id=?", (o["id"],))
        qt.record_fill_markout(self.conn, pid, sleeve="PREDICTION", symbol="poly-BTC-15M-UP", side="LONG",
                               fill_price=0.5)
        after = self.api("/api/quant", "PAPER")
        for key in ("kpis", "quant_telemetry", "trade_tape"):
            self.assertEqual(before[key], after[key], key)
        for key in ("cum_pnl", "cum_ids", "total_pnl_usd", "win_rate", "fan", "terminal"):
            self.assertEqual(before["monte_carlo"][key], after["monte_carlo"][key], key)

    def test_endpoint_caches_validation_and_read_only(self):
        self.fixture()
        before = self.dump()
        schema = [tuple(r) for r in self.conn.execute("SELECT type,name,sql FROM sqlite_master ORDER BY name")]
        for endpoint in ("/api/state", "/api/intel", "/api/reports", "/api/quant"):
            self.api(endpoint, "ALL", clear=True)
            for m in ("LIVE", "PAPER", "ALL", "LIVE", "PAPER"):
                data = self.api(endpoint, m, clear=False)
                if endpoint == "/api/state":
                    if m != "ALL":
                        self.assertEqual(data["ledger_mode"], m)
                    else:
                        self.assertIn("ledger_views", data)
                else:
                    key = "ledger_mode" if endpoint == "/api/intel" else "mode"
                    self.assertEqual(data[key], m)
            self.api(endpoint, "INVALID", expect=400)
        self.assertEqual(before, self.dump())
        self.assertEqual(schema, [tuple(r) for r in self.conn.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY name")])
        conn = dashboard.ro_connect()
        try:
            qt.scope_connection(conn, "LIVE")
            self.assertEqual(qt.scoped_mode(conn), "LIVE")
            qt.unscope_connection(conn)
            self.assertIsNone(qt.scoped_mode(conn))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0],
                             self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0])
        finally:
            conn.close()

    def test_global_selector_markup(self):
        html = dashboard.HTML
        for text in ('id="gb90Global"', 'id="gb90Floating"', "LIVE (REAL MONEY)", "PAPER (SIMULATED)",
                     "ALL (SEPARATED)", "td-ledger-mode-filter", "No LIVE trades yet",
                     "/api/quant?mode=", "/api/reports?mode="):
            self.assertIn(text, html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
