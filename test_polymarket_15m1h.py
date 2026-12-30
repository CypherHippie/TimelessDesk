"""GB-19 unit tests: Polymarket 15m/1h crypto prediction sleeve (offline, temp DB)."""
import os, sys, tempfile, time, unittest

SRC = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb19_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction  # noqa: E402
import prediction_poly as pp  # noqa: E402
import scorecard  # noqa: E402


def book(bids, asks, tick=0.01, ts=None):
    return {"bids": sorted(bids, key=lambda x: -x[0]), "asks": sorted(asks, key=lambda x: x[0]),
            "ts": ts if ts is not None else time.time(), "tick": tick}


class TestMarketFilter(unittest.TestCase):
    def test_accepts_15m_and_1h_crypto(self):
        for c in ("btc", "eth", "sol", "xrp"):
            self.assertTrue(pp.market_allowed("%s-updown-15m-1797993900" % c))
            self.assertTrue(pp.market_allowed("%s-updown-1h-1797991200" % c, "Bitcoin Up or Down - December 22, 9PM ET"))

    def test_rejects_5m(self):
        for c in ("btc", "eth", "sol", "xrp"):
            self.assertFalse(pp.market_allowed("%s-updown-5m-1797993900" % c))

    def test_rejects_sports_and_non_crypto(self):
        for s in ("nba-lakers-celtics-2026-12-22", "doge-updown-15m-1797993900", "bitcoin-up-or-down-december-22-9pm-et",
                  "will-fed-cut-rates", "btc-updown-4h-1797991200", "btc-updown-1d-1797991200", ""):
            self.assertFalse(pp.market_allowed(s), s)
        self.assertFalse(pp.market_allowed("btc-updown-15m-1797993900", "Lakers vs Celtics"))

    def test_only_15m_1h_configured(self):
        self.assertEqual(set(pp.TIMEFRAMES), {"15m", "1h"})
        self.assertEqual(set(pp.COINS), {"BTC", "ETH", "SOL", "XRP"})


class TestFees(unittest.TestCase):
    def test_maker_entry_and_tp_zero(self):
        self.assertEqual(pp.fee_for("maker_entry", 0.05, 0.5, 100), 0.0)
        self.assertEqual(pp.fee_for("maker_tp", 0.05, 0.6, 100), 0.0)
        self.assertEqual(pp.fee_for("settle", 0.05, 1.0, 100), 0.0)

    def test_taker_stop_dynamic_fee(self):
        fee = pp.fee_for("taker_stop", 0.05, 0.4, 100)
        self.assertAlmostEqual(fee, 100 * 0.05 * 0.4 * 0.6)
        self.assertGreater(fee, 0.0)
        # dynamic: peaks at p=0.5, smaller near extremes
        self.assertGreater(pp.taker_fee_per_share(0.05, 0.5), pp.taker_fee_per_share(0.05, 0.9))
        self.assertAlmostEqual(pp.taker_fee_per_share(0.01, 0.3), 0.01 * 0.3 * 0.7)


class TestGates(unittest.TestCase):
    def test_time_gates(self):
        # GB-24: 15m expiry buffer is now the last 2 min (120s), plus a first-2-min buffer
        self.assertIsNone(pp.time_gate("15m", 181))
        self.assertIsNone(pp.time_gate("15m", 179))
        self.assertIsNone(pp.time_gate("15m", 120))
        self.assertIsNotNone(pp.time_gate("15m", 119))
        self.assertIsNotNone(pp.time_gate("15m", 781))  # 119s elapsed
        self.assertIsNone(pp.time_gate("1h", 481))
        self.assertIsNotNone(pp.time_gate("1h", 479))
        self.assertIsNotNone(pp.time_gate("5m", 200))
        self.assertIsNotNone(pp.time_gate("15m", 0))

    def test_spread_and_liquidity(self):
        now = time.time()
        good, _ = pp.book_stats(book([(0.50, 1000), (0.49, 1000)], [(0.51, 1000), (0.52, 1000)]), now)
        self.assertIsNone(pp.quality_gate(good))
        wide, _ = pp.book_stats(book([(0.45, 2000)], [(0.51, 2000)]), now)
        self.assertIn("spread", pp.quality_gate(wide))
        rel, _ = pp.book_stats(book([(0.11, 5000)], [(0.12, 5000)]), now)  # 1c = 8.7% relative
        self.assertIn("relative spread", pp.quality_gate(rel))
        thin, _ = pp.book_stats(book([(0.50, 100)], [(0.51, 100)]), now)  # ~ $101 depth
        self.assertIn("depth", pp.quality_gate(thin))
        self.assertIsNone(pp.book_stats(book([(0.5, 10)], []), now)[0])
        stale, why = pp.book_stats(book([(0.5, 1000)], [(0.51, 1000)], ts=now - 600), now)
        self.assertIsNone(stale)

    def test_edge_requirement(self):
        ev = pp.evaluate_edge(0.60, 0.50, 0.01, 0.05, 0.50)
        self.assertGreaterEqual(ev["stressed_edge"], pp.MIN_EDGE)
        self.assertGreater(pp.quarter_kelly_weight(0.60, 0.50, ev["stressed_edge"]), 0)
        ev2 = pp.evaluate_edge(0.56, 0.50, 0.01, 0.05, 0.50)  # net 6c but stressed < 5c
        self.assertLess(ev2["stressed_edge"], pp.MIN_EDGE)
        self.assertEqual(pp.quarter_kelly_weight(0.56, 0.50, ev2["stressed_edge"]), 0.0)
        self.assertEqual(pp.MIN_EDGE, 0.05)
        # maker entry has no entry fee: edge == p - entry
        self.assertAlmostEqual(ev["edge"], 0.10)

    def test_maker_price(self):
        now = time.time()
        one_tick, _ = pp.book_stats(book([(0.50, 1000)], [(0.51, 1000)]), now)
        self.assertAlmostEqual(pp.maker_price(one_tick), 0.50)  # spread 1 tick: join bid
        two_tick, _ = pp.book_stats(book([(0.50, 1000)], [(0.52, 1000)]), now)
        self.assertAlmostEqual(pp.maker_price(two_tick), 0.51)  # improve by one tick, still below ask
        self.assertLess(pp.maker_price(two_tick), two_tick["best_ask"])
        mil, _ = pp.book_stats(book([(0.500, 1000)], [(0.503, 1000)], tick=0.001), now)
        self.assertAlmostEqual(pp.maker_price(mil), 0.501)


class TestPaperLifecycle(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        self.conn.execute("DELETE FROM prediction_poly_orders")
        self.conn.execute("UPDATE positions SET status='CLOSED' WHERE sleeve='PREDICTION'")
        # GB-24: clear closed history so an earlier test's loss doesn't trigger the 1h per-coin loss cooldown
        self.conn.execute("DELETE FROM positions WHERE sleeve='PREDICTION'")
        self.conn.commit()

    def _order(self, limit=0.50):
        now = time.time()
        self.conn.execute(
            "INSERT INTO prediction_poly_orders (created_at, created_epoch, slug, coin, timeframe, direction, question,"
            " token_id, condition_id, start_ts, end_ts, s_open, s_entry, limit_px, size_usd, p_est, edge, stressed_edge,"
            " fee_rate, tick, status, status_epoch) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING', ?)",
            (db.ts(), now, "btc-updown-15m-1", "BTC", "15m", "Up", "Bitcoin Up or Down - test", "tok1", "cond1",
             now - 300, now + 600, 100.0, 100.0, limit, 10.0, 0.62, 0.12, 0.08, 0.05, 0.01, now))
        self.conn.commit()

    def test_maker_fill_zero_fee_then_taker_stop_fee(self):
        self._order(0.75)   # GB-37: inside 72c-78c band
        orig = pp.fetch_clob_book
        try:
            pp.fetch_clob_book = lambda t: book([(0.49, 5000)], [(0.50, 5000)])  # ask came down to our limit
            pp.manage_orders(self.conn)
            pos = pp.open_poly(self.conn)
            self.assertEqual(len(pos), 1)
            self.assertEqual(pos[0]["symbol"], "poly-BTC-15M-UP")
            self.assertAlmostEqual(pos[0]["entry_price"], 0.75)
            tr = self.conn.execute("SELECT fee_usd FROM trades WHERE position_id=? AND side='BUY'", (pos[0]["id"],)).fetchone()
            self.assertEqual(tr["fee_usd"], 0.0)
            self.assertFalse(scorecard.is_retired_polymarket(pos[0]))
            # GB-37: Pure Hold-to-Expiry -> bid collapse to 0.30 no longer triggers the routine stop
            self.assertTrue(pp.HOLD_TO_EXPIRY)
            pp.fetch_clob_book = lambda t: book([(0.30, 5000)], [(0.31, 5000)])
            pp.manage_positions(self.conn)
            p2 = self.conn.execute("SELECT * FROM positions WHERE id=?", (pos[0]["id"],)).fetchone()
            self.assertEqual(p2["status"], "OPEN")
            # taker stop fee formula itself is unchanged (used only if HOLD_TO_EXPIRY is switched off)
            shares = 10.0 / 0.75
            self.assertAlmostEqual(pp.fee_for("taker_stop", 0.05, 0.30, shares), shares * 0.05 * 0.30 * 0.70)
        finally:
            pp.fetch_clob_book = orig

    def test_unfilled_maker_order_expires_without_cost(self):
        self._order(0.75)
        orig = pp.fetch_clob_book
        try:
            pp.fetch_clob_book = lambda t: book([(0.75, 5000)], [(0.76, 5000)])  # never trades down to our 0.75 limit
            pp.manage_orders(self.conn)
            self.assertEqual(len(pp.open_poly(self.conn)), 0)
            self.conn.execute("UPDATE prediction_poly_orders SET created_epoch=created_epoch-1000 WHERE status='PENDING'")
            pp.manage_orders(self.conn)
            st = self.conn.execute("SELECT status FROM prediction_poly_orders ORDER BY id DESC LIMIT 1").fetchone()["status"]
            self.assertEqual(st, "EXPIRED")
        finally:
            pp.fetch_clob_book = orig

    def test_maker_tp_zero_fee(self):
        self._order(0.74)   # GB-37: inside 72c-78c band
        orig = pp.fetch_clob_book
        try:
            pp.fetch_clob_book = lambda t: book([(0.39, 5000)], [(0.40, 5000)])
            pp.manage_orders(self.conn)
            pos = pp.open_poly(self.conn)
            self.assertEqual(len(pos), 1)
            pp.fetch_clob_book = lambda t: book([(0.80, 5000)], [(0.81, 5000)])
            pp.manage_positions(self.conn)
            p2 = self.conn.execute("SELECT * FROM positions WHERE id=?", (pos[0]["id"],)).fetchone()
            # GB-37: Pure Hold-to-Expiry -> bid 0.80 (above +25% TP) no longer takes profit early
            self.assertTrue(pp.HOLD_TO_EXPIRY)
            self.assertEqual(p2["status"], "OPEN")
            self.assertEqual(pp.fee_for("maker_tp", 0.05, 0.9, 10), 0.0)
        finally:
            pp.fetch_clob_book = orig

    def test_legacy_hip4_closed_on_switch(self):
        now = db.ts()
        self.conn.execute("INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
                          " mint, last_price, mode) VALUES (?,?,?,?,?,?,?, 'OPEN', ?,?, 'PAPER')",
                          (now, "PREDICTION", "hip4-1 [Yes]", "LONG", 0.5, 0.4, 10.0, "#10", 0.45))
        self.conn.commit()
        closed = pp.close_legacy_hip4(self.conn)
        self.assertEqual(len(closed), 1)
        self.assertEqual(pp.open_poly(self.conn), [])


class TestWiring(unittest.TestCase):
    def test_predict_thread_uses_polymarket(self):
        import inspect
        src = inspect.getsource(prediction.Predict)
        self.assertIn("prediction_poly", src)
        self.assertTrue(pp.PAPER_ONLY)

    def test_dashboard_labels(self):
        s = open(os.path.join(SRC, "dashboard.py"), encoding="utf-8").read()
        self.assertIn("role:'Poly 15m/1h'", s)
        self.assertIn("Polymarket 15m/1h Crypto <span", s)
        self.assertIn("TIMELESS<span", s)
        self.assertNotIn("HIP-4 Odds", s)


if __name__ == "__main__":
    unittest.main(verbosity=2)
