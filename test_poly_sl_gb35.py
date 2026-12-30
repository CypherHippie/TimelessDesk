"""GB-35 unit tests: Polymarket stop-loss tightened from -30% to -20% (TP +25% unchanged). Offline, temp DB.
GB-37 update: Polymarket now uses Pure Hold-to-Expiry (HOLD_TO_EXPIRY = True), so the routine stop-loss is
disabled and positions must stay OPEN through -20% / -21% / -25% dips. The -20% constant is kept for toggling back."""
import os, sys, tempfile, time, unittest

SRC = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb35_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction  # noqa: E402,F401
import prediction_poly as pp  # noqa: E402


def book(bids, asks, tick=0.01):
    return {"bids": sorted(bids, key=lambda x: -x[0]), "asks": sorted(asks, key=lambda x: x[0]),
            "ts": time.time(), "tick": tick}


class TestPolyStopLoss20(unittest.TestCase):
    ENTRY = 0.65

    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        self.conn.execute("DELETE FROM prediction_poly_orders")
        self.conn.execute("DELETE FROM positions WHERE sleeve='PREDICTION'")
        self.conn.commit()
        self.orig = pp.fetch_clob_book

    def tearDown(self):
        pp.fetch_clob_book = self.orig

    def open_at(self, stop_price):
        now = time.time()
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
            " mint, last_price, mode) VALUES (?,?,?,?,?,?,?, 'OPEN', ?,?, 'PAPER')",
            (db.ts(), "PREDICTION", "poly-BTC-15M-UP", "LONG", self.ENTRY, stop_price, 6.0, "tok1", self.ENTRY))
        self.conn.commit()
        return cur.lastrowid

    def status_after_bid(self, pid, drop):
        bid = round(self.ENTRY * (1.0 - drop), 6)
        pp.fetch_clob_book = lambda t: book([(bid, 5000)], [(bid + 0.01, 5000)])
        pp.manage_positions(self.conn)
        return self.conn.execute("SELECT status FROM positions WHERE id=?", (pid,)).fetchone()["status"]

    def test_constants(self):
        self.assertAlmostEqual(pp.STOP_LOSS_PCT, -0.20)
        self.assertAlmostEqual(pp.TAKE_PROFIT_GAIN, 0.25)
        self.assertAlmostEqual(pp.TP_PRICE_CAP, 0.98)
        self.assertAlmostEqual(pp.tp_price_for(0.60), 0.75)

    def test_new_position_stores_20pct_stop(self):
        self.assertAlmostEqual(self.ENTRY * (1.0 + pp.STOP_LOSS_PCT), 0.52)

    def test_minus_19_does_not_stop(self):
        pid = self.open_at(self.ENTRY * 0.80)
        self.assertEqual(self.status_after_bid(pid, 0.19), "OPEN")

    def test_minus_20_stops(self):   # GB-37: holds instead of stopping
        self.assertTrue(pp.HOLD_TO_EXPIRY)
        pid = self.open_at(self.ENTRY * 0.80)
        self.assertEqual(self.status_after_bid(pid, 0.20), "OPEN")

    def test_minus_21_stops(self):   # GB-37: holds instead of stopping
        pid = self.open_at(self.ENTRY * 0.80)
        self.assertEqual(self.status_after_bid(pid, 0.21), "OPEN")

    def test_old_position_with_30pct_stored_stop_now_stops_at_20(self):   # GB-37: holds
        pid = self.open_at(self.ENTRY * 0.70)   # opened before GB-35 with the old -30% stop stored
        self.assertEqual(self.status_after_bid(pid, 0.19), "OPEN")
        self.assertEqual(self.status_after_bid(pid, 0.205), "OPEN")

    def test_minus_25_no_longer_survives(self):   # GB-37: survives again (held to expiry)
        pid = self.open_at(self.ENTRY * 0.70)
        self.assertEqual(self.status_after_bid(pid, 0.25), "OPEN")


if __name__ == "__main__":
    unittest.main(verbosity=2)
