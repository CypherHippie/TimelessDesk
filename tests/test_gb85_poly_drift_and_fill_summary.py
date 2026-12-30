"""GB-85 tests: Polymarket binary drift throttle wired into prediction_poly.place_maker_orders
and read-only poly_clob_fill_summary telemetry. Offline (no network), temp DB."""
import hashlib, os, sys, tempfile, time, unittest, sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb85_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
os.environ.pop("POLY_MAX_PER_EXPIRY_DIRECTION", None)
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction_poly as pp  # noqa: E402
import poly_drift_guard as pdg  # noqa: E402
import quant_telemetry as qt  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"
END_A = 1798300800.0


def cand(coin, direction, end_ts, edge=0.08, tf="15m", maker=0.75, weight=0.0075):
    slug = "%s-updown-%s-%d" % (coin.lower(), tf, int(end_ts) - pp.TIMEFRAMES[tf])
    return {"coin": coin, "timeframe": tf, "slug": slug, "question": "%s Up or Down %s" % (coin, tf),
            "condition_id": "cond-" + slug, "start_ts": end_ts - pp.TIMEFRAMES[tf], "end_ts": end_ts,
            "s_open": 100.0, "s_now": 100.5, "outcome": direction, "token_id": "tok-" + slug + direction,
            "best_bid": maker - 0.01, "best_ask": maker + 0.01, "maker_px": maker, "p_est": 0.85,
            "edge": edge + 0.01, "stressed_edge": edge, "weight": weight, "fee_rate": 0.07, "tick": 0.01}


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class DriftWiring(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        for t in ("prediction_poly_orders", "prediction_poly_positions", "poly_drift_guard_state"):
            try:
                self.conn.execute("DELETE FROM " + t)
            except Exception:
                pass
        self.conn.execute("DELETE FROM positions WHERE sleeve='PREDICTION'")
        self.conn.execute("DELETE FROM decisions WHERE sleeve='PREDICTION'")
        self.conn.execute("UPDATE desk_state SET equity_usd=5000, kill_switch=0 WHERE id=1")
        self.conn.commit()
        pp._skip_logged.clear()
        pp._LAST_CLOB.clear()
        self.saved = (pp.intel_gate, pp.clob_gate, pp.fundamentals, pp.MAX_PER_EXPIRY_DIRECTION,
                      pdg.sync_and_multiplier)
        pp.intel_gate = lambda coin, d: (None, "")
        pp.clob_gate = lambda c, now=None: (None, "")
        pp.fundamentals = None
        pp.MAX_PER_EXPIRY_DIRECTION = 1

    def tearDown(self):
        (pp.intel_gate, pp.clob_gate, pp.fundamentals, pp.MAX_PER_EXPIRY_DIRECTION,
         pdg.sync_and_multiplier) = self.saved
        self.conn.close()

    def place(self, cands):
        return pp.place_maker_orders(self.conn, {"candidates": list(cands)}, None)

    def sizes(self):
        return [r["size_usd"] for r in self.conn.execute(
            "SELECT size_usd FROM prediction_poly_orders ORDER BY id").fetchall()]

    def streak_snapshot(self):
        try:
            return [tuple(r) for r in self.conn.execute("SELECT * FROM poly_loss_streak_seen ORDER BY 1")]
        except Exception:
            return None

    def test_baseline_full_size_when_normal(self):
        pdg.sync_and_multiplier = lambda conn: (1.0, {"state": "NORMAL"})
        placed, _ = self.place([cand("BTC", "Up", END_A)])
        self.assertEqual(placed, 1)
        self.base = self.sizes()[0]
        self.assertAlmostEqual(self.base, pp.bet_size(5000.0, 0.0075, 0.0), places=6)

    def test_half_and_quarter_multipliers_scale_size(self):
        pdg.sync_and_multiplier = lambda conn: (1.0, {"state": "NORMAL"})
        self.place([cand("BTC", "Up", END_A)])
        base = self.sizes()[0]
        for mult, coin in ((0.5, "ETH"), (0.25, "SOL")):
            self.conn.execute("DELETE FROM prediction_poly_orders")
            pdg.sync_and_multiplier = lambda conn, m=mult: (m, {"state": "X"})
            placed, _ = self.place([cand(coin, "Up", END_A)])
            self.assertEqual(placed, 1)
            self.assertAlmostEqual(self.sizes()[0], base * mult, places=6)

    def test_multiplier_never_above_one_or_below_floor(self):
        pdg.sync_and_multiplier = lambda conn: (1.0, {})
        self.place([cand("BTC", "Up", END_A)])
        base = self.sizes()[0]
        for bad in (1.7, 5.0, float("nan"), float("inf"), "bad", None):
            self.conn.execute("DELETE FROM prediction_poly_orders")
            pdg.sync_and_multiplier = lambda conn, b=bad: (b, {})
            self.place([cand("BTC", "Up", END_A)])
            self.assertLessEqual(self.sizes()[0], base + 1e-9, "mult %r sized above 1.0x" % (bad,))
        self.conn.execute("DELETE FROM prediction_poly_orders")
        pdg.sync_and_multiplier = lambda conn: (0.01, {})
        self.place([cand("BTC", "Up", END_A)])
        self.assertAlmostEqual(self.sizes()[0], base * 0.25, places=6)

    def test_error_falls_back_to_one(self):
        pdg.sync_and_multiplier = lambda conn: (1.0, {})
        self.place([cand("BTC", "Up", END_A)])
        base = self.sizes()[0]
        self.conn.execute("DELETE FROM prediction_poly_orders")

        def boom(conn):
            raise RuntimeError("drift guard broken")
        pdg.sync_and_multiplier = boom
        placed, _ = self.place([cand("BTC", "Up", END_A)])
        self.assertEqual(placed, 1)
        self.assertAlmostEqual(self.sizes()[0], base, places=6)

    def test_min_trade_usd_preserved_after_throttle(self):
        # GB-89: base size just above MIN_TRADE_USD; 0.5x pushes it below -> floored to the $5 executable
        # minimum (was: skipped) so the drift guard can still record recovery wins.
        eq = (pp.MIN_TRADE_USD + 1.0) / 0.0075
        self.conn.execute("UPDATE desk_state SET equity_usd=? WHERE id=1", (eq,))
        base = pp.bet_size(eq, 0.0075, 0.0)
        self.assertGreaterEqual(base, pp.MIN_TRADE_USD)
        self.assertLess(base * 0.5, pp.MIN_TRADE_USD)
        pdg.sync_and_multiplier = lambda conn: (0.5, {})
        placed, _ = self.place([cand("BTC", "Up", END_A)])
        self.assertEqual(placed, 1)
        self.assertEqual(len(self.sizes()), 1)
        self.assertAlmostEqual(self.sizes()[0], pp.MIN_TRADE_USD, places=6)
        self.assertLessEqual(self.sizes()[0], base + 1e-9)

    def test_real_guard_replay_and_locks_untouched(self):
        before_streak = self.streak_snapshot()
        # 12 clean wins then 5 losses -> guard steps down
        for i in range(1, 13):
            self.conn.execute(
                "INSERT INTO positions (opened_at, closed_at, sleeve, symbol, side, entry_price, stop_price,"
                " size_usd, status, pnl_usd, fees_usd) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                (db.ts(), "2026-12-25 10:%02d:00 UTC-6" % i, "PREDICTION", "poly-BTC-15M-UP", "LONG",
                 0.75, 0.5, 10.0, "CLOSED", 3.3333))
        for j in range(5):
            self.conn.execute(
                "INSERT INTO positions (opened_at, closed_at, sleeve, symbol, side, entry_price, stop_price,"
                " size_usd, status, pnl_usd, fees_usd) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                (db.ts(), "2026-12-25 12:%02d:00 UTC-6" % j, "PREDICTION", "poly-ETH-15M-UP", "LONG",
                 0.75, 0.5, 10.0, "CLOSED", -10.0))
        self.conn.commit()
        mult, info = pdg.sync_and_multiplier(self.conn)
        self.assertLess(mult, 1.0)
        self.assertGreaterEqual(mult, 0.25)
        placed, _ = self.place([cand("BTC", "Up", END_A)])
        self.assertEqual(placed, 1)
        self.assertAlmostEqual(self.sizes()[0], pp.bet_size(5000.0, 0.0075, 0.0) * mult, places=6)
        self.assertIs(pp.PAPER_ONLY, True)
        self.assertEqual(pp.LOSS_COOLDOWN_SECONDS, 3600.0)
        self.assertEqual(self.streak_snapshot(), before_streak)
        self.assertEqual(sha(os.path.join(SRC, "risk.py")), RISK_SHA)


ORDERS_SCHEMA = """CREATE TABLE prediction_poly_orders (id INTEGER PRIMARY KEY AUTOINCREMENT, coin TEXT,
 timeframe TEXT, direction TEXT, condition_id TEXT, limit_px REAL, status TEXT, note TEXT)"""
PP_SCHEMA = """CREATE TABLE prediction_poly_positions (position_id INTEGER PRIMARY KEY, condition_id TEXT,
 direction TEXT)"""
POS_SCHEMA = """CREATE TABLE positions (id INTEGER PRIMARY KEY, sleeve TEXT, symbol TEXT, status TEXT,
 exit_reason TEXT)"""


class FillSummary(unittest.TestCase):
    def mk(self, with_orders=True):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        if with_orders:
            c.executescript(ORDERS_SCHEMA + ";" + PP_SCHEMA + ";" + POS_SCHEMA + ";")
        return c

    def test_empty_and_missing_tables(self):
        out = qt.poly_clob_fill_summary(self.mk())
        self.assertEqual(out["total_orders"], 0)
        self.assertIsNone(out["fill_rate_pct"])
        self.assertEqual(out["missed_fills"]["expired"], 0)
        out2 = qt.poly_clob_fill_summary(self.mk(with_orders=False))
        self.assertEqual(out2["total_orders"], 0)
        self.assertIn("note", out2)
        m = qt.compute_quant_metrics(self.mk(with_orders=False))
        self.assertIn("poly_clob_fill_telemetry", m)
        self.assertIn("poly_clob_fill_telemetry", qt.get_summary(self.mk()))

    def test_rates_breakdown_and_missed_resolution(self):
        c = self.mk()
        rows = [
            ("BTC", "15m", "Up", "c1", 0.75, "FILLED", "filled -> position #1"),
            ("BTC", "15m", "Up", "c2", 0.76, "FILLED", "filled -> position #2"),
            ("BTC", "15m", "Down", "c3", 0.74, "EXPIRED", "not filled"),
            ("ETH", "1h", "Up", "c4", 0.77, "EXPIRED", "cancelled by GB-27 Intel guard"),
            ("ETH", "1h", "Down", "c5", 0.73, "EXPIRED", "not filled"),
            ("SOL", "4h", "Up", "c6", 0.75, "PENDING", "resting maker BUY"),
            ("XRP", "15m", "Up", "c7", 0.75, "CANCELED", "x"),
        ]
        c.executemany("INSERT INTO prediction_poly_orders (coin, timeframe, direction, condition_id, limit_px,"
                      " status, note) VALUES (?,?,?,?,?,?,?)", rows)
        # c3: DOWN position settled $1 -> winner DOWN = missed bet direction
        # c4: UP position settled $0 -> winner DOWN, missed bet was UP -> against
        # c5: UP position took profit (early exit) -> NOT a resolution
        c.executescript("""
        INSERT INTO prediction_poly_positions VALUES (10, 'c3', 'Down');
        INSERT INTO positions VALUES (10, 'PREDICTION', 'poly-BTC-15M-DOWN', 'CLOSED',
            'Polymarket window settled -> $1.00 (Polymarket resolution), fee 0');
        INSERT INTO prediction_poly_positions VALUES (11, 'c4', 'Up');
        INSERT INTO positions VALUES (11, 'PREDICTION', 'poly-ETH-1H-UP', 'CLOSED',
            'Polymarket window settled -> $0.00 (Polymarket resolution), fee 0');
        INSERT INTO prediction_poly_positions VALUES (12, 'c5', 'Up');
        INSERT INTO positions VALUES (12, 'PREDICTION', 'poly-ETH-1H-UP', 'CLOSED',
            'take profit (maker limit): bid 0.900 >= TP 0.900, entry 0.720, maker fee 0');
        """)
        before = c.total_changes
        out = qt.poly_clob_fill_summary(c)
        self.assertEqual(c.total_changes, before, "summary must be read-only")
        self.assertEqual((out["total_orders"], out["filled"], out["expired"], out["canceled_other"], out["pending"]),
                         (7, 2, 3, 1, 1))
        self.assertAlmostEqual(out["fill_rate_pct"], round(100.0 * 2 / 6, 2))
        self.assertEqual(out["by_coin"]["BTC"]["filled"], 2)
        self.assertEqual(out["by_coin"]["BTC"]["expired"], 1)
        self.assertAlmostEqual(out["by_coin"]["BTC"]["fill_rate_pct"], round(200.0 / 3, 2))
        self.assertEqual(out["by_timeframe"]["1h"]["expired"], 2)
        self.assertEqual(out["by_timeframe"]["4h"]["pending"], 1)
        self.assertIsNone(out["by_timeframe"]["4h"]["fill_rate_pct"])
        self.assertEqual(out["by_coin_timeframe"]["ETH 1h"]["orders"], 2)
        self.assertEqual(out["expired_by_reason"]["not filled"], 2)
        mf = out["missed_fills"]
        self.assertEqual(mf["expired"], 3)
        self.assertEqual(mf["resolved"], 2)
        self.assertEqual(mf["resolved_in_missed_direction"], 1)
        self.assertEqual(mf["resolved_against_missed_direction"], 1)
        self.assertEqual(mf["unresolved"], 1)
        self.assertAlmostEqual(mf["missed_winner_rate_pct"], 50.0)
        self.assertAlmostEqual(mf["avg_expired_limit_px"], round((0.74 + 0.77 + 0.73) / 3, 4))
        self.assertIsNone(mf["avg_spread"])
        self.assertIn("poly_clob_fill_telemetry", qt.compute_quant_metrics(c))


if __name__ == "__main__":
    unittest.main()
