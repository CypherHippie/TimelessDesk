"""GB-71 unit tests: Polymarket floor 73c, Perps 12h stale-red exit, fixed-bug loss clean-up.
Offline (no network), temp DB. risk.py is only read."""
import hashlib, os, sys, tempfile, time, unittest
from datetime import timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb71_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import desk  # noqa: E402
import market  # noqa: E402
import scorecard  # noqa: E402
import dashboard  # noqa: E402
import prediction_poly as pp  # noqa: E402
import risk  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC-6")


class PolyFloor(unittest.TestCase):
    def test_constants(self):
        self.assertEqual((pp.ENTRY_PRICE_MIN, pp.ENTRY_PRICE_MAX), (0.73, 0.78))
        self.assertTrue(pp.HOLD_TO_EXPIRY)

    def test_72c_rejected_73_to_78_accepted(self):
        for px in (0.72, 0.725, 0.71, 0.60):
            self.assertIsNotNone(pp.price_band_gate(px), px)
        for px in (0.73, 0.75, 0.77, 0.78):
            self.assertIsNone(pp.price_band_gate(px), px)
        self.assertIsNotNone(pp.price_band_gate(0.79))
        self.assertIn("0.73-0.78", pp.price_band_gate(0.72))

    def test_dashboard_labels(self):
        with open(os.path.join(SRC, "dashboard.py"), encoding="utf-8") as f:
            txt = f.read()
        self.assertNotIn("72¢–78¢", txt)
        self.assertNotIn('"72–78¢"', txt)
        self.assertIn("73¢–78¢", txt)


class StaleRedHold(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        self.conn.execute("DELETE FROM positions")
        self.conn.execute("DELETE FROM queue_messages")
        self._book, self._mids, self._ctx = market.hl_book, desk.mids_snapshot, market.hl_meta_ctxs
        market.hl_meta_ctxs = lambda: None

    def tearDown(self):
        market.hl_book, desk.mids_snapshot, market.hl_meta_ctxs = self._book, self._mids, self._ctx

    def open_perp(self, hours_ago, entry=100.0, side="LONG", fee=0.015):
        op = fmt(db.now_local() - timedelta(hours=hours_ago))
        stop = entry * (0.95 if side == "LONG" else 1.05)
        self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
            " pnl_usd, mode, last_price, fees_usd, realized_usd, remaining_frac, alarm_seen_at)"
            " VALUES (?,?,?,?,?,?,?,'OPEN',0,'PAPER',?,?,?,1.0,?)",
            (op, "PERPS", "SOL", side, entry, stop, 100.0, entry, fee, -fee, time.time()))
        return self.conn.execute("SELECT * FROM positions WHERE status='OPEN' ORDER BY id DESC").fetchone()

    def watch(self, pos, px):
        market.hl_book = lambda sym: {"levels": [[{"px": str(px)}], [{"px": str(px)}]], "time": time.time() * 1000.0}
        desk.mids_snapshot = lambda: ({pos["symbol"]: px}, time.time())
        alarm = desk.Alarm()
        alarm.conn = self.conn
        exits = []
        alarm.exit = lambda p, why: exits.append(why)
        alarm.watch(pos)
        return exits

    def test_default_is_12h(self):
        self.assertEqual(desk.PERPS_RED_STALE_HOLD_HOURS, 12.0)

    def test_under_12h_red_stays_open(self):
        pos = self.open_perp(11.5)
        self.assertEqual(self.watch(pos, 98.0), [])

    def test_over_12h_green_stays_open(self):
        pos = self.open_perp(13.0)
        self.assertEqual(self.watch(pos, 101.0), [])

    def test_over_12h_red_closes(self):
        pos = self.open_perp(12.5)
        ex = self.watch(pos, 98.0)
        self.assertEqual(ex, ["stale red hold (12h)"])

    def test_over_12h_short_red_closes(self):
        pos = self.open_perp(14.0, side="SHORT")
        self.assertEqual(self.watch(pos, 102.0), ["stale red hold (12h)"])

    def test_flat_price_but_entry_fee_counts_as_red(self):
        pos = self.open_perp(13.0)
        self.assertEqual(self.watch(pos, 100.0), ["stale red hold (12h)"])

    def test_green_over_24h_still_max_hold(self):
        pos = self.open_perp(25.0)
        self.assertEqual(self.watch(pos, 101.0), ["max hold time (24h)"])


class CleanPnl(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        c = self.conn
        for t in ("positions", "trades", "excluded_bug_positions", "pnl_adjustments"):
            try:
                c.execute("DELETE FROM " + t)
            except Exception:
                pass
        c.execute("""CREATE TABLE IF NOT EXISTS excluded_bug_positions (position_id INTEGER PRIMARY KEY,
                     category TEXT NOT NULL, reason TEXT NOT NULL, pnl_usd REAL, excluded_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS pnl_adjustments (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     created_at TEXT NOT NULL, kind TEXT NOT NULL, amount_usd REAL NOT NULL, note TEXT)""")
        now = fmt(db.now_local())
        rows = [  # id, opened, closed, sleeve, symbol, pnl, reason
            (1, "2026-12-22 10:00:00 UTC-6", "2026-12-22 11:00:00 UTC-6", "PREDICTION", "hip4-1", -200.0, "stop"),
            (2, "2026-12-24 12:00:00 UTC-6", "2026-12-24 13:00:00 UTC-6", "PERPS", "TAO", -40.0, "ALARM: blind for 9.8s > 5s"),
            (3, "2026-12-25 12:00:00 UTC-6", "2026-12-25 13:00:00 UTC-6", "PERPS", "ETH", 10.0, "TP"),
            (4, "2026-12-26 01:00:00 UTC-6", "2026-12-26 02:00:00 UTC-6", "PREDICTION", "poly-SOL-1H-UP", -3.0, "settled"),
        ]
        for pid, op, cl, sl, sym, pnl, why in rows:
            c.execute("INSERT INTO positions (id, opened_at, closed_at, sleeve, symbol, side, entry_price, stop_price,"
                      " size_usd, status, pnl_usd, mode, exit_reason) VALUES (?,?,?,?,?,'LONG',0.75,0,10,'CLOSED',?,'PAPER',?)",
                      (pid, op, cl, sl, sym, pnl, why))
            c.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd, mode)"
                      " VALUES (?,?,?,?,'LONG','LIMIT_FILL',0.75,10,0,'PAPER')", (op, pid, sl, sym))
        for pid, op, cl, sl, sym, pnl, why in rows:
            c.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd, mode)"
                      " VALUES (?,?,?,?,'LONG','EXIT',?,?,0,'PAPER')", (cl, pid, sl, sym, 0.75 * (1 + pnl / 10.0), 10))
        c.execute("INSERT INTO events (created_at, kind, detail) VALUES ('2026-12-22 09:00:00 UTC-6','PAPER_FAUCET','PAPER FAUCET: +$100.00 (total faucet: $100.00)')")
        # open position with entry fee booked
        c.execute("INSERT INTO positions (id, opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
                  " pnl_usd, mode, realized_usd) VALUES (5,?,'PERPS','SOL','LONG',100,95,100,'OPEN',0,'PAPER',-0.5)", (now,))
        c.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd, mode)"
                  " VALUES (?,5,'PERPS','SOL','LONG','LIMIT_FILL',100,100,0.5,'PAPER')", (now,))
        faucet = 100.0
        raw_closed = -200.0 - 40.0 + 10.0 - 3.0
        eq_before = 1000.0 + faucet + raw_closed - 0.5
        c.execute("UPDATE desk_state SET equity_usd=?, day_start_equity=?, paper_faucet_total_usd=?, mode='PAPER' WHERE id=1",
                  (eq_before, eq_before + 20.0, faucet))
        self.eq_before = eq_before

    def apply_cleanup(self):
        c = self.conn
        excl = c.execute("SELECT id, pnl_usd FROM positions WHERE status='CLOSED' AND (opened_at < ? OR exit_reason LIKE 'ALARM: blind%')",
                         (db.FIXED_BUG_LEGACY_CUTOFF,)).fetchall()
        for r in excl:
            c.execute("INSERT INTO excluded_bug_positions (position_id, category, reason, pnl_usd, excluded_at) VALUES (?,?,?,?,?)",
                      (r["id"], "TEST", "test", r["pnl_usd"], db.ts()))
        adj = -sum(r["pnl_usd"] for r in excl)
        c.execute("UPDATE desk_state SET equity_usd=equity_usd+?, day_start_equity=day_start_equity+? WHERE id=1", (adj, adj))
        c.execute("INSERT INTO pnl_adjustments (created_at, kind, amount_usd) VALUES (?,?,?)", (db.ts(), "FIXED_BUG_LOSSES_CLEANED", adj))
        return adj

    def test_reconciles_with_equity(self):
        adj = self.apply_cleanup()
        self.assertAlmostEqual(adj, 240.0)
        st = db.state(self.conn)
        faucet = st["paper_faucet_total_usd"]
        paper_pnl = st["equity_usd"] - risk.PAPER_STARTING_EQUITY_USD - faucet
        clean_closed = self.conn.execute("SELECT SUM(pnl_usd) FROM positions WHERE status='CLOSED'" + db.excluded_bug_clause(self.conn)).fetchone()[0]
        open_real = self.conn.execute("SELECT SUM(realized_usd) FROM positions WHERE status='OPEN'").fetchone()[0]
        self.assertAlmostEqual(paper_pnl, clean_closed + open_real)
        self.assertAlmostEqual(paper_pnl, 6.5)
        # today's PnL unchanged by the shift
        self.assertAlmostEqual(st["equity_usd"] - st["day_start_equity"], -20.0)
        self.conn.execute("UPDATE desk_state SET strategy_baseline_at='2026-12-21 00:00:00 UTC-6' WHERE id=1")
        for mode in ("active", "since_reset", "all"):
            sc = scorecard.compute_scorecard(self.conn, mode=mode)
            self.assertAlmostEqual(sc["totals"]["net_pnl"], clean_closed, msg=mode)
            self.assertEqual(sc["totals"]["closed"], 2, mode)
        curve = dashboard.equity_curve(self.conn, st["equity_usd"])
        # reconstructed path (before the final 'now' point) ends at current clean equity
        self.assertAlmostEqual(curve[-2]["equity"], st["equity_usd"])
        s = db.excluded_bug_summary(self.conn)
        self.assertEqual(s["count"], 2)
        self.assertAlmostEqual(s["pnl_usd"], -240.0)
        # raw rows preserved
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0], 5)

    def test_weekly_baseline_not_distorted(self):
        self.conn.execute("UPDATE desk_state SET paper_weekly_reset_at=NULL WHERE id=1")
        eq_before = db.state(self.conn)["equity_usd"]
        self.apply_cleanup()
        after = db.weekly_realized_pnl_pct(self.conn)
        # excluded trades drop out of the numerator; the % still uses the pre-clean-up equity baseline
        self.assertAlmostEqual(after["pnl_usd"], 7.0)
        self.assertAlmostEqual(after["pnl_pct"], 7.0 / eq_before, places=6)
        self.assertAlmostEqual(db.pnl_adjustment_total(self.conn), 240.0)

    def test_risk_untouched(self):
        with open(os.path.join(SRC, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main()
