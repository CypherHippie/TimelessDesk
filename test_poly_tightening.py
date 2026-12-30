"""GB-24 unit tests: Polymarket tightening (entry band, now 72c-78c per GB-37, 0.75% size, 1h per-coin loss cooldown,
15m first/last 2-minute buffer, TP cap). Offline, temp DB."""
import hashlib, os, sys, tempfile, time, unittest
from datetime import timedelta

SRC = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb24_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction  # noqa: E402,F401
import prediction_poly as pp  # noqa: E402


def book(bids, asks, tick=0.01):
    return {"bids": sorted(bids, key=lambda x: -x[0]), "asks": sorted(asks, key=lambda x: x[0]),
            "ts": time.time(), "tick": tick}


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S") + " UTC-6"


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        self.conn.execute("DELETE FROM prediction_poly_orders")
        self.conn.execute("DELETE FROM positions WHERE sleeve='PREDICTION'")
        self.conn.execute("DELETE FROM decisions WHERE sleeve='PREDICTION'")
        self.conn.execute("UPDATE desk_state SET equity_usd=850 WHERE id=1")
        self.conn.commit()
        pp._skip_logged.clear()

    def closed(self, symbol, pnl, minutes_ago):
        ct = db.now_local() - timedelta(minutes=minutes_ago)
        self.conn.execute(
            "INSERT INTO positions (opened_at, closed_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
            " pnl_usd, mode) VALUES (?,?,?,?, 'LONG', 0.65, 0.45, 6.0, 'CLOSED', ?, 'PAPER')",
            (fmt(ct - timedelta(minutes=5)), fmt(ct), "PREDICTION", symbol, pnl))
        self.conn.commit()

    def cand(self, coin="BTC", tf="15m", side="Up", px=0.75, weight=0.05, cond=None):
        now = time.time()
        return {"coin": coin, "timeframe": tf, "outcome": side, "slug": "%s-updown-%s-1" % (coin.lower(), tf),
                "question": "%s Up or Down - test" % coin, "condition_id": cond or ("cond-%s-%s-%s" % (coin, tf, side)),
                "token_id": "tok", "start_ts": now - 300, "end_ts": now + 600, "s_open": 1.0, "s_now": 1.0,
                "maker_px": px, "best_bid": px, "best_ask": px + 0.01, "p_est": 0.8, "edge": 0.15,
                "stressed_edge": 0.1, "weight": weight, "fee_rate": 0.05, "tick": 0.01}

    def place(self, cands):
        return pp.place_maker_orders(self.conn, {"candidates": cands})[0]

    def orders(self):
        return self.conn.execute("SELECT * FROM prediction_poly_orders ORDER BY id").fetchall()


class TestPriceBand(Base):
    def test_constants(self):
        self.assertEqual(pp.ENTRY_PRICE_MIN, 0.72)   # GB-37 (was 0.60)
        self.assertEqual(pp.ENTRY_PRICE_MAX, 0.78)

    def test_rejects_below_60(self):
        for px in (0.71, 0.65, 0.60, 0.59, 0.35, 0.26, 0.10):   # GB-37: below 72c is rejected
            self.assertIsNotNone(pp.price_band_gate(px), px)
            self.assertEqual(self.place([self.cand(px=px)]), 0, px)
        self.assertEqual(len(self.orders()), 0)

    def test_rejects_above_78(self):
        for px in (0.79, 0.85, 0.90):
            self.assertIsNotNone(pp.price_band_gate(px), px)
            self.assertEqual(self.place([self.cand(px=px)]), 0, px)
        self.assertEqual(len(self.orders()), 0)

    def test_accepts_band_inclusive(self):
        for i, px in enumerate((0.72, 0.75, 0.76, 0.78)):   # GB-37 band 72c-78c
            self.conn.execute("DELETE FROM prediction_poly_orders")
            self.conn.commit()
            self.assertIsNone(pp.price_band_gate(px), px)
            self.assertEqual(self.place([self.cand(coin=("BTC", "ETH", "SOL", "XRP")[i], px=px)]), 1, px)
        self.assertEqual(len(self.orders()), 1)

    def test_scan_filters_out_of_band_side(self):
        # scan(): a 40c underdog side with a big model edge must not become a candidate
        now = time.time()
        st = int(now - 400) // 900 * 900
        mk = {"coin": "BTC", "timeframe": "15m", "slug": "btc-updown-15m-%d" % st, "question": "Bitcoin Up or Down",
              "condition_id": "c1", "start_ts": float(st), "end_ts": float(st + 900), "up_token": "U", "down_token": "D",
              "fee_rate": 0.05, "tick": 0.01, "volume": 1, "liquidity": 1, "active": True, "accepting": True}
        orig = (pp.discover, pp.spot, pp.fetch_clob_book)
        try:
            pp.discover = lambda n=None: ([mk], [])
            pp.spot = lambda c, n=None, max_age=None: {"px": 100.0, "candles": {}, "source": "t", "fetched": time.time(),
                                                       "sigma": 1e-4, "momentum": 0.0}
            pp.window_open_orig = pp.window_open
            pp.window_open = lambda sp, s: 100.0
            pp.fair_p_up_orig = pp.fair_p_up
            pp.fair_p_up = lambda *a, **k: 0.75   # model likes Up at ~40c -> underdog with edge
            books = {"U": book([(0.40, 5000)], [(0.41, 5000)]), "D": book([(0.59, 5000)], [(0.60, 5000)])}
            pp.fetch_clob_book = lambda t: books[t]
            res = pp.scan(st + 400)
            self.assertEqual(res["candidates"], [])
            self.assertTrue(any("price band" in (r.get("reason") or "") for r in res["rows"]), res["rows"])
            # favorite side inside band with edge -> candidate
            pp.fair_p_up = lambda *a, **k: 0.08   # GB-37: model likes Down (~74c, needs fair >= ~80c for 5c stressed edge) (~59c bid -> maker 0.59? spread 1 tick -> 0.59)
            books["D"] = book([(0.74, 5000)], [(0.75, 5000)])   # GB-37: favorite inside 72c-78c
            books["U"] = book([(0.35, 5000)], [(0.36, 5000)])
            res = pp.scan(st + 400)
            self.assertEqual(len(res["candidates"]), 1)
            self.assertEqual(res["candidates"][0]["outcome"], "Down")
            self.assertTrue(pp.ENTRY_PRICE_MIN <= res["candidates"][0]["maker_px"] <= pp.ENTRY_PRICE_MAX)
        finally:
            pp.discover, pp.spot, pp.fetch_clob_book = orig
            pp.window_open = pp.window_open_orig
            pp.fair_p_up = pp.fair_p_up_orig

    def test_pending_out_of_band_order_cancelled(self):
        now = time.time()
        self.conn.execute(
            "INSERT INTO prediction_poly_orders (created_at, created_epoch, slug, coin, timeframe, direction, question,"
            " token_id, condition_id, start_ts, end_ts, s_open, s_entry, limit_px, size_usd, p_est, edge, stressed_edge,"
            " fee_rate, tick, status, status_epoch) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING', ?)",
            (db.ts(), now, "btc-updown-15m-1", "BTC", "15m", "Up", "q", "tok1", "cond1", now - 300, now + 500,
             100.0, 100.0, 0.40, 6.0, 0.62, 0.12, 0.08, 0.05, 0.01, now))
        self.conn.commit()
        orig = pp.fetch_clob_book
        try:
            pp.fetch_clob_book = lambda t: book([(0.39, 5000)], [(0.40, 5000)])
            pp.manage_orders(self.conn)
        finally:
            pp.fetch_clob_book = orig
        self.assertEqual(len(pp.open_poly(self.conn)), 0)
        self.assertEqual(self.orders()[0]["status"], "EXPIRED")


class TestTakeProfitCap(unittest.TestCase):
    def test_tp_capped_at_98c(self):
        self.assertAlmostEqual(pp.tp_price_for(0.60), 0.75)
        self.assertAlmostEqual(pp.tp_price_for(0.78), 0.975)
        self.assertAlmostEqual(pp.tp_price_for(0.784), 0.98)   # uncapped would be 0.98 exactly at 0.784
        self.assertLessEqual(pp.tp_price_for(0.78), 0.98)
        self.assertEqual(pp.TP_PRICE_CAP, 0.98)
        for e in (0.60, 0.70, 0.78, 0.85, 0.95):
            self.assertLessEqual(pp.tp_price_for(e), 0.98)


class TestSizing(Base):
    def test_cap_is_075pct(self):
        self.assertEqual(pp.MAX_WEIGHT_PER_TRADE, 0.0075)
        self.assertAlmostEqual(pp.bet_size(850, 0.5), 6.375)
        self.assertAlmostEqual(pp.bet_size(1000, 0.5), 7.5)
        self.assertAlmostEqual(pp.quarter_kelly_weight(0.99, 0.60, 0.3), 0.0075)

    def test_order_size_capped(self):
        self.place([self.cand(px=0.75, weight=0.5)])
        o = self.orders()
        self.assertEqual(len(o), 1)
        self.assertAlmostEqual(o[0]["size_usd"], 850 * 0.0075)
        self.assertLessEqual(o[0]["size_usd"], 6.38)

    def test_min_does_not_force_bigger_bets(self):
        # small quarter-Kelly weight stays small; below $5 minimum -> skipped, never bumped up
        self.place([self.cand(px=0.75, weight=0.002)])
        self.assertEqual(len(self.orders()), 0)
        self.conn.execute("UPDATE desk_state SET equity_usd=600 WHERE id=1")  # 0.75% = $4.50 < $5 min
        self.conn.commit()
        self.place([self.cand(px=0.75, weight=0.5)])
        self.assertEqual(len(self.orders()), 0)


class TestLossCooldown(Base):
    def test_loss_blocks_same_coin_both_timeframes(self):
        self.closed("poly-BTC-15M-UP", -4.0, 10)
        self.assertGreater(pp.coin_loss_cooldown(self.conn, "BTC"), 0)
        self.assertEqual(self.place([self.cand("BTC", "15m")]), 0)
        self.assertEqual(self.place([self.cand("BTC", "1h", "Down")]), 0)
        self.assertEqual(len(self.orders()), 0)
        d = self.conn.execute("SELECT reason FROM decisions WHERE action='SKIP' ORDER BY id DESC").fetchall()
        self.assertTrue(any("Polymarket 1h loss cooldown on BTC" in r["reason"] for r in d), [tuple(r) for r in d])

    def test_other_coins_allowed(self):
        self.closed("poly-BTC-1H-DOWN", -4.0, 10)
        self.assertEqual(self.place([self.cand("ETH", "15m"), self.cand("SOL", "1h")]), 2)

    def test_expires_after_60_min(self):
        self.closed("poly-SOL-15M-DOWN", -3.0, 59)
        self.assertEqual(self.place([self.cand("SOL")]), 0)
        self.conn.execute("DELETE FROM positions")
        self.conn.commit()
        self.closed("poly-SOL-15M-DOWN", -3.0, 61)
        self.assertEqual(pp.coin_loss_cooldown(self.conn, "SOL"), 0.0)
        self.assertEqual(self.place([self.cand("SOL")]), 1)

    def test_win_does_not_trigger(self):
        self.closed("poly-XRP-15M-UP", 2.0, 20)   # > 15 min ago so the older same-symbol re-entry cooldown is not the cause
        self.assertEqual(pp.coin_loss_cooldown(self.conn, "XRP"), 0.0)
        self.assertEqual(self.place([self.cand("XRP")]), 1)

    def test_latest_loss_counts_even_if_later_win(self):
        self.closed("poly-ETH-15M-UP", -3.0, 20)
        self.closed("poly-ETH-1H-UP", 2.0, 5)
        self.assertGreater(pp.coin_loss_cooldown(self.conn, "ETH"), 0)

    def test_non_poly_losses_ignored(self):
        self.closed("BTC", -30.0, 5)
        self.closed("#1234", -5.0, 5)
        self.assertEqual(pp.coin_loss_cooldown(self.conn, "BTC"), 0.0)

    def test_skip_log_throttled(self):
        self.closed("poly-BTC-15M-UP", -4.0, 10)
        for _ in range(5):
            self.place([self.cand("BTC")])
        n = self.conn.execute("SELECT COUNT(*) c FROM decisions WHERE action='SKIP' AND reason LIKE '%loss cooldown%'").fetchone()["c"]
        self.assertEqual(n, 1)


class TestWindowBuffer(unittest.TestCase):
    def test_15m_first_and_last_2_min(self):
        self.assertIsNotNone(pp.time_gate("15m", 900 - 0))
        self.assertIsNotNone(pp.time_gate("15m", 900 - 60))     # 60s elapsed
        self.assertIsNotNone(pp.time_gate("15m", 900 - 119))    # 119s elapsed
        self.assertIsNone(pp.time_gate("15m", 900 - 120))       # 120s elapsed
        self.assertIsNone(pp.time_gate("15m", 450))             # middle
        self.assertIsNone(pp.time_gate("15m", 120))             # 120s left
        self.assertIsNotNone(pp.time_gate("15m", 119))
        self.assertIsNotNone(pp.time_gate("15m", 30))

    def test_1h_unchanged(self):
        self.assertIsNone(pp.time_gate("1h", 481))
        self.assertIsNone(pp.time_gate("1h", 3590))             # no first-2-min rule on 1h
        self.assertIsNotNone(pp.time_gate("1h", 479))
        self.assertEqual(pp.MIN_T_LEFT["1h"], 480.0)


class TestRiskUntouched(unittest.TestCase):
    def test_risk_sha(self):
        h = hashlib.sha256(open(os.path.join(SRC, "risk.py"), "rb").read()).hexdigest()
        self.assertEqual(h, "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
