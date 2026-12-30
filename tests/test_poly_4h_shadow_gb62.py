"""GB-62 unit tests: silent, shadow-only Polymarket 4H logger (poly_4h_shadow_log).
Offline (no network), temp DB. Verifies the shadow log never places orders and never
changes live thresholds."""
import hashlib, json, os, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb62_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction  # noqa: E402,F401
import prediction_poly as pp  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def book(bids, asks, tick=0.01):
    return {"bids": sorted(bids, key=lambda x: -x[0]), "asks": sorted(asks, key=lambda x: x[0]),
            "ts": time.time(), "tick": tick}


def side(bid, ask, entry, fair):
    return {"bid": bid, "ask": ask, "entry": entry, "fair": fair, "in_band": pp.price_band_gate(entry) is None}


def src(coin="BTC", tf="4h", slug=None, end_in=10000.0, now=None, up=None, down=None,
        clob=0.0, clob_valid=True):
    now = now or time.time()
    slug = slug or "%s-updown-%s-%d" % (coin.lower(), tf, int(now))
    rec = {"coin": coin, "tf": tf, "slug": slug, "s_now": 100.5, "s_open": 100.0,
           "clob_pressure": clob, "clob_valid": clob_valid,
           "sides": {"UP": up or side(0.74, 0.76, 0.75, 0.80),
                     "DOWN": down or side(0.24, 0.26, 0.25, 0.20)}}
    return {"coin": coin, "timeframe": tf, "slug": slug, "condition_id": "cond-" + slug,
            "up_token": "up-" + slug, "down_token": "down-" + slug, "end_ts": now + end_in,
            "fee_rate": 0.07, "rec": rec}


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        pp.ensure_4h_shadow_table(self.conn)
        for t in ("poly_4h_shadow_log", "prediction_poly_orders", "prediction_poly_positions"):
            self.conn.execute("DELETE FROM " + t)
        self.conn.execute("DELETE FROM positions WHERE sleeve='PREDICTION'")
        self.conn.execute("DELETE FROM decisions WHERE sleeve='PREDICTION'")
        self.conn.execute("UPDATE desk_state SET equity_usd=1000, kill_switch=0 WHERE id=1")
        pp._shadow_4h_last.clear()
        pp._shadow_4h_crossed.clear()
        pp._LAST_CLOB.clear()
        self.orig_intel = pp.intel

    def tearDown(self):
        pp.intel = self.orig_intel
        self.conn.close()

    def rows(self):
        return self.conn.execute("SELECT * FROM poly_4h_shadow_log ORDER BY id").fetchall()

    def n_orders(self):
        return self.conn.execute("SELECT COUNT(*) FROM prediction_poly_orders").fetchone()[0]

    def n_pos(self):
        return self.conn.execute("SELECT COUNT(*) FROM positions WHERE sleeve='PREDICTION'").fetchone()[0]


class TestTable(Base):
    def test_table_and_index_exist(self):
        cols = [r["name"] for r in self.conn.execute("PRAGMA table_info(poly_4h_shadow_log)")]
        want = ["id", "created_at", "coin", "market_slug", "condition_id", "token_id", "side", "end_ts",
                "time_left_s", "best_bid", "best_ask", "spread", "maker_price", "model_prob", "raw_edge",
                "stressed_edge", "clob_pressure", "clob_veto", "clob_veto_reason", "intel_pressure",
                "intel_veto", "intel_veto_reason", "cooldown_active", "would_enter_00", "would_enter_01",
                "would_enter_03", "would_enter_05", "spot_price", "open_price"]
        self.assertEqual(cols, want)
        idx = [r["name"] for r in self.conn.execute("PRAGMA index_list(poly_4h_shadow_log)")]
        self.assertIn("idx_poly_4h_shadow_slug_created", idx)
        icols = [r["name"] for r in self.conn.execute("PRAGMA index_info(idx_poly_4h_shadow_slug_created)")]
        self.assertEqual(icols, ["market_slug", "created_at"])

    def test_setup_creates_table(self):
        self.conn.execute("DROP TABLE poly_4h_shadow_log")
        pp.PolyEngine().setup(self.conn)
        self.assertTrue(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='poly_4h_shadow_log'").fetchone())

    def test_row_fields_for_in_band_4h(self):
        pp.intel = None
        now = time.time()
        m = src(now=now, up=side(0.74, 0.76, 0.75, 0.80))
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [m]}, now), 1)
        r = self.rows()[0]
        self.assertEqual((r["coin"], r["side"]), ("BTC", "UP"))
        self.assertEqual(r["market_slug"], m["slug"])
        self.assertEqual(r["condition_id"], m["condition_id"])
        self.assertEqual(r["token_id"], m["up_token"])
        self.assertTrue(r["created_at"].endswith("UTC-6"))
        self.assertAlmostEqual(r["time_left_s"], 10000.0, places=0)
        self.assertAlmostEqual(r["best_bid"], 0.74)
        self.assertAlmostEqual(r["best_ask"], 0.76)
        self.assertAlmostEqual(r["spread"], 0.02)
        self.assertAlmostEqual(r["maker_price"], 0.75)
        self.assertAlmostEqual(r["model_prob"], 0.80)
        ev = pp.evaluate_edge(0.80, 0.75, 0.02, 0.07, 0.74)
        self.assertAlmostEqual(r["raw_edge"], ev["edge"], places=5)
        self.assertAlmostEqual(r["stressed_edge"], ev["stressed_edge"], places=5)
        self.assertAlmostEqual(r["spot_price"], 100.5)
        self.assertAlmostEqual(r["open_price"], 100.0)
        self.assertEqual((r["clob_veto"], r["intel_veto"], r["cooldown_active"]), (0, 0, 0))

    def test_down_side_uses_down_token(self):
        now = time.time()
        m = src(now=now, up=side(0.24, 0.26, 0.25, 0.2), down=side(0.73, 0.75, 0.74, 0.7))
        pp.shadow_4h_log(self.conn, {"_shadow_4h": [m]}, now)
        r = self.rows()
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]["side"], r[0]["token_id"]), ("DOWN", m["down_token"]))


class TestFilters(Base):
    def test_non_4h_not_logged(self):
        now = time.time()
        for tf in ("15m", "1h"):
            pp.shadow_4h_log(self.conn, {"_shadow_4h": [src(tf=tf, now=now)]}, now)
        self.assertEqual(len(self.rows()), 0)

    def test_out_of_band_not_logged(self):
        now = time.time()
        for e in (0.71, 0.79, 0.50, 0.90):
            pp._shadow_4h_last.clear()
            m = src(now=now, slug="btc-updown-4h-x%s" % e, up=side(e - 0.01, e + 0.01, e, 0.8),
                    down=side(0.1, 0.12, 0.11, 0.2))
            pp.shadow_4h_log(self.conn, {"_shadow_4h": [m]}, now)
        self.assertEqual(len(self.rows()), 0)

    def test_band_edges_inclusive(self):
        now = time.time()
        for i, e in enumerate((0.72, 0.78)):
            m = src(now=now, slug="edge-%d" % i, up=side(e, e + 0.01, e, 0.8))
            pp.shadow_4h_log(self.conn, {"_shadow_4h": [m]}, now)
        self.assertEqual(len(self.rows()), 2)

    def test_under_1920s_not_logged(self):
        now = time.time()
        for left in (1919.0, 1920.0, 600.0, -5.0):
            pp.shadow_4h_log(self.conn, {"_shadow_4h": [src(now=now, end_in=left, slug="t%s" % left)]}, now)
        self.assertEqual(len(self.rows()), 0)
        pp.shadow_4h_log(self.conn, {"_shadow_4h": [src(now=now, end_in=1921.0)]}, now)
        self.assertEqual(len(self.rows()), 1)

    def test_missing_book_not_logged(self):
        now = time.time()
        m = src(now=now, up={"bid": None, "ask": None, "entry": None, "fair": None})
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [m]}, now), 0)


class TestThrottle(Base):
    def test_throttle_60s_per_market_side(self):
        now = time.time()
        m = src(now=now, up=side(0.74, 0.76, 0.75, 0.70))  # negative stressed edge: no crossing
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [m]}, now), 1)
        for dt in (15, 30, 45, 59):
            m2 = dict(m, end_ts=now + dt + 10000.0)
            self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [m2]}, now + dt), 0, dt)
        m3 = dict(m, end_ts=now + 60 + 10000.0)
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [m3]}, now + 60), 1)
        self.assertEqual(len(self.rows()), 2)

    def test_throttle_is_per_market_and_side(self):
        now = time.time()
        a = src(now=now, slug="a", up=side(0.74, 0.76, 0.75, 0.70))
        b = src(coin="ETH", now=now, slug="b", up=side(0.74, 0.76, 0.75, 0.70))
        both = src(coin="SOL", now=now, slug="c", up=side(0.74, 0.76, 0.75, 0.70),
                   down=side(0.73, 0.75, 0.74, 0.2))
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [a, b, both]}, now), 4)
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [a, b, both]}, now + 10), 0)

    def test_first_cross_above_zero_logs_immediately(self):
        now = time.time()
        neg = src(now=now, slug="x", up=side(0.74, 0.76, 0.75, 0.70))
        pos = src(now=now, slug="x", up=side(0.74, 0.76, 0.75, 0.85))
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [neg]}, now), 1)
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [pos]}, now + 15), 1)  # first crossing
        self.assertGreaterEqual(self.rows()[-1]["stressed_edge"], 0.0)
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [neg]}, now + 30), 0)
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [pos]}, now + 40), 0)  # second crossing: throttled
        self.assertEqual(len(self.rows()), 2)


class TestFlagsAndVetoes(Base):
    def test_would_enter_flags_by_threshold(self):
        pp.intel = None
        now = time.time()
        # stressed = fair - 0.75 - (0.02 + 0.005 + fee)
        for i, fair in enumerate((0.70, 0.80, 0.815, 0.83, 0.90)):
            m = src(now=now, slug="f%d" % i, up=side(0.74, 0.76, 0.75, fair))
            pp.shadow_4h_log(self.conn, {"_shadow_4h": [m]}, now)
        for r in self.rows():
            se = r["stressed_edge"]
            for col, th in (("would_enter_00", 0.0), ("would_enter_01", 0.01),
                            ("would_enter_03", 0.03), ("would_enter_05", 0.05)):
                self.assertEqual(r[col], 1 if se >= th - 1e-12 else 0, (se, col))
        ses = [r["stressed_edge"] for r in self.rows()]
        self.assertTrue(any(s < 0 for s in ses) and any(s >= 0.05 for s in ses))

    def test_clob_veto_recorded_and_blocks_would_enter(self):
        pp.intel = None
        now = time.time()
        m = src(now=now, up=side(0.74, 0.76, 0.75, 0.90), clob=-0.60)
        pp.shadow_4h_log(self.conn, {"_shadow_4h": [m]}, now)
        r = self.rows()[0]
        self.assertEqual(r["clob_veto"], 1)
        self.assertIn("CLOB", r["clob_veto_reason"])
        self.assertAlmostEqual(r["clob_pressure"], -0.60)
        self.assertEqual([r["would_enter_00"], r["would_enter_05"]], [0, 0])

    def test_invalid_clob_fails_open(self):
        pp.intel = None
        now = time.time()
        m = src(now=now, up=side(0.74, 0.76, 0.75, 0.90), clob=-0.60, clob_valid=False)
        pp.shadow_4h_log(self.conn, {"_shadow_4h": [m]}, now)
        r = self.rows()[0]
        self.assertEqual(r["clob_veto"], 0)
        self.assertIsNone(r["clob_pressure"])

    def test_intel_veto_recorded(self):
        class FakeIntel:
            @staticmethod
            def get_coin_intel(coin):
                return {"pressure": -0.8, "ts": time.time()}

            @staticmethod
            def poly_intel_check(direction, ci, now=None):
                return ("Intel strong bearish pressure (-0.80) opposes UP", "")
        pp.intel = FakeIntel
        now = time.time()
        pp.shadow_4h_log(self.conn, {"_shadow_4h": [src(now=now, up=side(0.74, 0.76, 0.75, 0.90))]}, now)
        r = self.rows()[0]
        self.assertEqual(r["intel_veto"], 1)
        self.assertIn("Intel", r["intel_veto_reason"])
        self.assertAlmostEqual(r["intel_pressure"], -0.8)
        self.assertEqual(r["would_enter_00"], 0)

    def test_cooldown_recorded(self):
        pp.intel = None
        now = time.time()
        orig = pp.coin_loss_cooldown
        pp.coin_loss_cooldown = lambda conn, coin, now=None: 1200.0
        try:
            pp.shadow_4h_log(self.conn, {"_shadow_4h": [src(now=now, up=side(0.74, 0.76, 0.75, 0.90))]}, now)
        finally:
            pp.coin_loss_cooldown = orig
        r = self.rows()[0]
        self.assertEqual(r["cooldown_active"], 1)
        self.assertEqual(r["would_enter_00"], 0)


class TestNoLiveEffect(Base):
    def test_live_thresholds_unchanged(self):
        self.assertEqual(pp.MIN_EDGE, 0.05)
        self.assertEqual((pp.ENTRY_PRICE_MIN, pp.ENTRY_PRICE_MAX), (0.72, 0.78))
        self.assertEqual(pp.MIN_T_LEFT, {"15m": 120.0, "1h": 480.0, "4h": 1920.0})
        self.assertEqual(pp.MAX_OPEN_POLY, 3)
        self.assertEqual(pp.LOSS_COOLDOWN_SECONDS, 3600.0)
        self.assertTrue(pp.PAPER_ONLY)
        self.assertTrue(pp.HOLD_TO_EXPIRY)

    def test_shadow_never_creates_orders_positions_or_decisions(self):
        now = time.time()
        ms = [src(coin=c, now=now, up=side(0.74, 0.76, 0.75, 0.95)) for c in pp.COINS]
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": ms}, now), 4)
        self.assertTrue(all(r["would_enter_05"] == 1 for r in self.rows()))
        self.assertEqual(self.n_orders(), 0)
        self.assertEqual(self.n_pos(), 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM decisions WHERE sleeve='PREDICTION'").fetchone()[0], 0)

    def test_shadow_source_has_no_live_code_paths(self):
        import inspect
        s = inspect.getsource(pp.shadow_4h_log) + inspect.getsource(pp._shadow_4h_intel)
        for bad in ("INSERT INTO prediction_poly_orders", "place_maker_orders", "_fill_order",
                    "poly_live_exec", "requests", "_get(", "db.decide"):
            self.assertNotIn(bad, s)

    def test_risk_sha_unchanged(self):
        with open(os.path.join(SRC, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


class TestScanIntegration(Base):
    def setUp(self):
        super().setUp()
        self.orig = (pp.discover, pp.spot, pp.fetch_clob_book)

    def tearDown(self):
        pp.discover, pp.spot, pp.fetch_clob_book = self.orig
        super().tearDown()

    def fake_market(self, coin, tf, now, up_bid):
        secs = pp.TIMEFRAMES[tf]
        st = now - 600
        return {"coin": coin, "timeframe": tf, "slug": "%s-updown-%s-%d" % (coin.lower(), tf, int(st)),
                "question": "%s Up or Down" % coin, "condition_id": "c-%s-%s" % (coin, tf),
                "start_ts": st, "end_ts": now + (10000.0 if tf == "4h" else 600.0),
                "up_token": "%s-%s-up" % (coin, tf), "down_token": "%s-%s-dn" % (coin, tf),
                "fee_rate": 0.07, "tick": 0.01, "volume": 1e4, "liquidity": 1e4,
                "active": True, "accepting": True, "_up_bid": up_bid}

    def install(self, markets, now):
        pp.discover = lambda n=None: (markets, [])
        sp = {"px": 100.0, "fetched": now, "source": "test", "sigma": 1e-4, "momentum": 0.0, "candles": {}}
        pp.spot = lambda c, n=None, max_age=None: dict(sp)
        by = {}
        for m in markets:
            ub = m["_up_bid"]
            by[m["up_token"]] = book([(ub, 5000)], [(round(ub + 0.01, 4), 5000)])
            dbid = round(1 - (ub + 0.01), 4)
            by[m["down_token"]] = book([(dbid, 5000)], [(round(dbid + 0.01, 4), 5000)])
        pp.fetch_clob_book = lambda t: by.get(t)

    def test_scan_collects_only_4h_and_engine_logs_without_orders(self):
        now = time.time()
        ms = [self.fake_market("BTC", "4h", now, 0.74), self.fake_market("ETH", "15m", now, 0.74),
              self.fake_market("SOL", "1h", now, 0.74)]
        self.install(ms, now)
        res = pp.scan(now)
        self.assertEqual([m["timeframe"] for m in res["_shadow_4h"]], ["4h"])
        eng = pp.PolyEngine()
        eng.setup(self.conn)
        eng.last_manage = now + 1e6
        eng.step(self.conn)
        rows = self.rows()
        self.assertTrue(rows)
        self.assertTrue(all(r["market_slug"].startswith("btc-updown-4h") for r in rows))
        self.assertEqual(self.n_orders(), 0)  # shadow rows never become orders

    def test_shadow_exception_does_not_break_engine_step(self):
        now = time.time()
        self.install([self.fake_market("BTC", "4h", now, 0.74)], now)
        orig = pp.shadow_4h_log

        def boom(*a, **k):
            raise RuntimeError("shadow failure")
        pp.shadow_4h_log = boom
        try:
            eng = pp.PolyEngine()
            eng.setup(self.conn)
            eng.last_manage = now + 1e6
            out = eng.step(self.conn)
        finally:
            pp.shadow_4h_log = orig
        self.assertIn("Polymarket", out)

    def test_internal_errors_swallowed(self):
        class BadConn:
            def execute(self, *a, **k):
                raise RuntimeError("db locked")
        now = time.time()
        self.assertEqual(pp.shadow_4h_log(BadConn(), {"_shadow_4h": [src(now=now)]}, now), 0)
        self.assertEqual(pp.shadow_4h_log(self.conn, {"_shadow_4h": [{"timeframe": "4h"}]}, now), 0)
        self.assertEqual(pp.shadow_4h_log(self.conn, None, now), 0)
        self.assertEqual(pp.shadow_4h_log(None, {}, now), 0)
        self.assertEqual(len(self.rows()), 0)

    def test_table_creation_failure_in_setup_swallowed(self):
        class BadConn:
            def execute(self, *a, **k):
                raise RuntimeError("x")
        orig = pp.ensure_tables, pp.close_legacy_hip4
        pp.ensure_tables = lambda c: None
        pp.close_legacy_hip4 = lambda c: []
        try:
            pp.PolyEngine().setup(BadConn())
        finally:
            pp.ensure_tables, pp.close_legacy_hip4 = orig


if __name__ == "__main__":
    unittest.main()
