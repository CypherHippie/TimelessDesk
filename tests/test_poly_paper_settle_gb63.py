"""GB-63 unit tests: two-step PAPER SETTLE for open Polymarket (PREDICTION) positions.
Offline (CLOB bid is mocked), temp DB only. Never touches the live db.sqlite."""
import hashlib, json, os, sys, tempfile, time, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb63_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction  # noqa: E402
import prediction_poly as pp  # noqa: E402
import dashboard  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


class Base(unittest.TestCase):
    def setUp(self):
        self.assertEqual(os.path.abspath(db.DB_PATH), os.path.abspath(os.environ["TIMELESS_DESK_DB"]))
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        c = self.conn
        for t in ("positions", "trades", "decisions", "events", "lessons", "prediction_poly_positions",
                  "prediction_poly_orders"):
            c.execute("DELETE FROM " + t)
        c.execute("DELETE FROM queue_messages WHERE topic='flash.exit'")
        c.execute("UPDATE desk_state SET equity_usd=1000, mode='PAPER', live_max_usd=0, kill_switch=0 WHERE id=1")
        self.bid = mock.patch.object(dashboard, "_gb63_poly_best_bid", return_value=None)
        self.bidm = self.bid.start()

    def tearDown(self):
        self.bid.stop()

    def poly(self, entry=0.75, size=30.0, last=0.80, coin="ETH", tf="1H", d="UP", mode="PAPER",
             end_in=1800.0, status="OPEN"):
        ts_ = db.ts()
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, pnl_usd,"
            " qty, mint, margin_usd, fees_usd, mode, last_price, remaining_frac, realized_usd, entry_mint_sig)"
            " VALUES (?,?,?,'LONG',?,?,?, ?,0,?,?,?,0,? ,?,1.0,0.0,?)",
            (ts_, "PREDICTION", "poly-%s-%s-%s" % (coin, tf, d), entry, entry * 0.8, size, status, size / entry,
             "tok-" + coin, size, mode, last, "cond-" + coin))
        pid = cur.lastrowid
        now = time.time()
        self.conn.execute(
            "INSERT INTO prediction_poly_positions (position_id, slug, coin, timeframe, direction, token_id,"
            " condition_id, start_ts, end_ts, s_open, s_entry, p_est, fee_rate, tp_price, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "%s-updown-%s-1" % (coin.lower(), tf.lower()), coin, tf.lower(), d.title(), "tok-" + coin,
             "cond-" + coin, now - 600, now + end_in, 100.0, 100.2, 0.8, 0.07, 0.9, ts_))
        return pid

    def perps(self, mode="PAPER", status="OPEN"):
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, mode,"
            " last_price, remaining_frac, realized_usd) VALUES (?, 'PERPS', 'SOL', 'LONG', 60, 57, 100, ?, ?, 61, 1.0, 0)",
            (db.ts(), status, mode))
        return cur.lastrowid

    def pos(self, pid):
        return dict(self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone())

    def eq(self):
        return float(self.conn.execute("SELECT equity_usd FROM desk_state WHERE id=1").fetchone()[0])

    def n(self, sql, args=()):
        return self.conn.execute(sql, args).fetchone()[0]


class TestPolySettle(Base):
    def test_win_live_bid(self):
        pid = self.poly(entry=0.75, size=30.0, last=0.70)
        self.bidm.return_value = 0.90
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(code, 200, r)
        shares = 30.0 / 0.75
        fee = shares * 0.07 * 0.90 * 0.10
        gross = (0.90 / 0.75 - 1.0) * 30.0
        exp = gross - fee
        self.assertTrue(r["ok"] and r["settled"])
        self.assertEqual(r["sleeve"], "PREDICTION")
        self.assertEqual(r["position_id"], pid)
        self.assertAlmostEqual(r["exit_price"], 0.90)
        self.assertEqual(r["price_source"], "live best bid")
        self.assertAlmostEqual(r["pnl_usd"], exp, places=9)
        self.assertAlmostEqual(r["fee_usd"], fee, places=9)
        p = self.pos(pid)
        self.assertEqual(p["status"], "CLOSED")
        self.assertTrue(p["closed_at"])
        self.assertIn("UTC-6", p["closed_at"])
        self.assertAlmostEqual(p["last_price"], 0.90)
        self.assertAlmostEqual(p["pnl_usd"], exp, places=9)
        self.assertAlmostEqual(p["realized_usd"], exp, places=9)
        self.assertEqual(p["remaining_frac"], 0.0)
        self.assertEqual(p["exit_reason"], "MANUAL_SETTLE: Paper Settle from Dashboard UI")
        self.assertAlmostEqual(self.eq(), 1000 + exp, places=9)
        self.assertAlmostEqual(r["equity_usd"], 1000 + exp, places=9)
        tr = self.conn.execute("SELECT * FROM trades WHERE position_id=?", (pid,)).fetchall()
        self.assertEqual(len(tr), 1)
        self.assertEqual(tr[0]["kind"], "EXIT")
        self.assertEqual(tr[0]["side"], "SELL")
        self.assertAlmostEqual(tr[0]["price"], 0.90)
        self.assertAlmostEqual(tr[0]["fee_usd"], fee, places=9)
        self.assertEqual(self.n("SELECT COUNT(*) FROM events WHERE kind='PAPER_SETTLE'"), 1)
        d = self.conn.execute("SELECT * FROM decisions WHERE sleeve='PREDICTION' AND action='EXIT'").fetchall()
        self.assertEqual(len(d), 1)
        self.assertIn("MANUAL_SETTLE", d[0]["reason"])
        self.assertEqual(self.n("SELECT COUNT(*) FROM lessons"), 0)
        self.assertEqual(self.n("SELECT COUNT(*) FROM queue_messages WHERE topic='flash.exit'"), 0)

    def test_loss_fallback_recorded_bid(self):
        pid = self.poly(entry=0.76, size=38.0, last=0.40)
        self.bidm.return_value = None  # CLOB unavailable
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(code, 200, r)
        shares = 38.0 / 0.76
        fee = shares * 0.07 * 0.40 * 0.60
        exp = (0.40 / 0.76 - 1.0) * 38.0 - fee
        self.assertLess(exp, 0)
        self.assertEqual(r["price_source"], "last recorded best bid")
        self.assertAlmostEqual(r["pnl_usd"], exp, places=9)
        self.assertAlmostEqual(self.eq(), 1000 + exp, places=9)
        self.assertEqual(self.pos(pid)["status"], "CLOSED")
        self.assertEqual(self.n("SELECT COUNT(*) FROM lessons WHERE sleeve='PREDICTION'"), 1)

    def test_no_price_refuses_without_change(self):
        pid = self.poly(last=None)
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(code, 409, r)
        self.assertEqual(self.pos(pid)["status"], "OPEN")
        self.assertEqual(self.eq(), 1000)

    def test_refuse_live_position(self):
        pid = self.poly(mode="LIVE")
        self.bidm.return_value = 0.9
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(code, 403, r)
        self.assertEqual(self.pos(pid)["status"], "OPEN")
        self.assertEqual(self.eq(), 1000)
        self.bidm.assert_not_called()

    def test_refuse_live_desk_mode(self):
        pid = self.poly()
        self.conn.execute("UPDATE desk_state SET mode='LIVE', live_max_usd=5 WHERE id=1")
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(code, 403, r)
        self.assertEqual(self.pos(pid)["status"], "OPEN")
        self.assertEqual(self.eq(), 1000)

    def test_refuse_runtime_live_budget(self):
        pid = self.poly()
        self.conn.execute("UPDATE desk_state SET live_max_usd=5 WHERE id=1")
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(code, 403, r)
        self.assertEqual(self.pos(pid)["status"], "OPEN")

    def test_refuse_legacy_prediction_symbol(self):
        pid = self.poly()
        self.conn.execute("UPDATE positions SET symbol='hip4-999 [Yes]' WHERE id=?", (pid,))
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(code, 403, r)
        self.assertEqual(self.pos(pid)["status"], "OPEN")

    def test_double_click_no_double_settle(self):
        pid = self.poly(entry=0.75, size=30.0)
        self.bidm.return_value = 0.85
        c1, r1 = dashboard.do_paper_settle({"position_id": pid})
        eq1 = self.eq()
        c2, r2 = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(c1, 200)
        self.assertEqual(c2, 409, r2)
        self.assertEqual(self.eq(), eq1)
        self.assertEqual(self.n("SELECT COUNT(*) FROM trades WHERE position_id=? AND kind='EXIT'", (pid,)), 1)
        self.assertEqual(self.n("SELECT COUNT(*) FROM events WHERE kind='PAPER_SETTLE'"), 1)

    def test_race_closed_during_price_fetch(self):
        """Expiry settlement lands while the dashboard is fetching the bid -> dashboard must not close again."""
        pid = self.poly(entry=0.75, size=30.0, end_in=-5)
        def settle_meanwhile(tok, timeout=4.0):
            row = self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
            prediction.close_paper(self.conn, row, 1.0, "Polymarket window settled -> $1.00 (test), fee 0", 0.0)
            return 0.9
        self.bidm.side_effect = settle_meanwhile
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(code, 409, r)
        exp = (1.0 / 0.75 - 1.0) * 30.0
        self.assertAlmostEqual(self.eq(), 1000 + exp, places=9)
        self.assertAlmostEqual(self.pos(pid)["pnl_usd"], exp, places=9)
        self.assertEqual(self.n("SELECT COUNT(*) FROM trades WHERE position_id=? AND kind='EXIT'", (pid,)), 1)

    def test_expiry_skips_manually_settled(self):
        pid = self.poly(entry=0.75, size=30.0, end_in=600)
        self.bidm.return_value = 0.80
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(code, 200, r)
        eq1, p1 = self.eq(), self.pos(pid)
        with mock.patch.object(pp, "resolution", return_value=1.0) as res, \
                mock.patch.object(pp, "fetch_clob_book", return_value=None), \
                mock.patch.object(prediction, "close_paper", wraps=prediction.close_paper) as cp:
            notes = pp.manage_positions(self.conn, now=time.time() + 1200)  # window over, would settle $1
            res.assert_not_called()
            cp.assert_not_called()
        self.assertNotIn("settled #%d" % pid, notes)
        self.assertEqual(self.eq(), eq1)
        self.assertEqual(self.pos(pid), p1)
        self.assertEqual(self.n("SELECT COUNT(*) FROM trades WHERE position_id=? AND kind='EXIT'", (pid,)), 1)
        # and close_paper itself refuses an already-closed row
        row = self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        self.assertIsNone(prediction.close_paper(self.conn, row, 1.0, "late expiry", 0.0))
        self.assertEqual(self.eq(), eq1)

    def test_expiry_still_settles_untouched_positions(self):
        a = self.poly(entry=0.75, size=30.0, coin="ETH", end_in=600)
        b = self.poly(entry=0.74, size=20.0, coin="SOL", end_in=600)
        self.bidm.return_value = 0.80
        self.assertEqual(dashboard.do_paper_settle({"position_id": a})[0], 200)
        with mock.patch.object(pp, "resolution", return_value=1.0), \
                mock.patch.object(pp, "fetch_clob_book", return_value=None):
            notes = pp.manage_positions(self.conn, now=time.time() + 1200)
        self.assertIn("settled #%d" % b, notes)
        self.assertEqual(self.pos(b)["status"], "CLOSED")
        self.assertEqual(self.pos(a)["exit_reason"], "MANUAL_SETTLE: Paper Settle from Dashboard UI")
        self.assertTrue(pp.HOLD_TO_EXPIRY)

    def test_hold_to_expiry_untouched_before_expiry(self):
        pid = self.poly(entry=0.75, size=30.0, end_in=600)
        bk = {"bids": [(0.95, 100)], "asks": [(0.96, 100)], "ts": time.time(), "tick": 0.01}
        with mock.patch.object(pp, "fetch_clob_book", return_value=bk):
            pp.manage_positions(self.conn, now=time.time())
        self.assertEqual(self.pos(pid)["status"], "OPEN")  # bid above TP, still held (Pure Hold-to-Expiry)


class TestPerpsUnchanged(Base):
    def test_perps_still_queues_flash_exit(self):
        pid = self.perps()
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertEqual(code, 200, r)
        self.assertTrue(r.get("queued"))
        self.assertEqual(self.pos(pid)["status"], "OPEN")
        rows = self.conn.execute("SELECT sender, sleeve, payload_json FROM queue_messages WHERE topic='flash.exit'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["payload_json"]),
                         {"position_id": pid, "fraction": 1.0, "reason": "manual settle from dashboard"})
        code, r = dashboard.do_paper_settle({"position_id": pid})
        self.assertTrue(r.get("already_queued"))
        self.assertEqual(self.n("SELECT COUNT(*) FROM queue_messages WHERE topic='flash.exit'"), 1)
        self.bidm.assert_not_called()

    def test_perps_live_and_closed_refused(self):
        live = self.perps(mode="LIVE")
        closed = self.perps(status="CLOSED")
        self.assertEqual(dashboard.do_paper_settle({"position_id": live})[0], 403)
        self.assertEqual(dashboard.do_paper_settle({"position_id": closed})[0], 409)
        self.assertEqual(dashboard.do_paper_settle({"position_id": 999999})[0], 404)
        self.assertEqual(dashboard.do_paper_settle({"position_id": "abc"})[0], 400)
        self.assertEqual(self.n("SELECT COUNT(*) FROM queue_messages WHERE topic='flash.exit'"), 0)

    def test_other_sleeve_refused(self):
        cur = self.conn.execute("INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price,"
                                " size_usd, status, mode) VALUES (?, 'MEMES', 'X', 'LONG', 1, 0.9, 10, 'OPEN', 'PAPER')",
                                (db.ts(),))
        code, r = dashboard.do_paper_settle({"position_id": cur.lastrowid})
        self.assertEqual(code, 403)
        self.assertIn("PERPS", r["error"])


class TestUI(unittest.TestCase):
    def test_html_has_poly_settle_ui(self):
        h = dashboard.HTML
        self.assertIn('normS(p.sleeve)==="PREDICTION"||stl63Poly(p)', h.replace("(normS(p.sleeve)===\"PERPS\"||stl63Poly(p))", 'normS(p.sleeve)==="PREDICTION"||stl63Poly(p)'))
        self.assertIn("function stl63Poly(p)", h)
        self.assertIn('["bfContainer","paBets"].forEach', h)
        self.assertIn('fetch("/api/paper_settle"', h)
        self.assertIn("CONFIRM?", h)
        self.assertIn('data-stl="cancel"', h)
        self.assertIn("SETTLING…", h)
        self.assertIn("STL52_ARM_MS=6000", h)
        self.assertIn("settleCtl(p,j)", h)
        self.assertIn('id="paBets"', h)

    def test_risk_unchanged(self):
        with open(os.path.join(SRC, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)

    def test_prediction_poly_unchanged_hold(self):
        self.assertTrue(pp.HOLD_TO_EXPIRY)
        self.assertTrue(pp.PAPER_ONLY)


if __name__ == "__main__":
    unittest.main()
