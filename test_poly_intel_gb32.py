"""GB-32 unit tests: Polymarket CLOB pressure, ORACLE CLOB veto, alignment, Polymarket Intel
snapshot and /api/intel serving. Offline (no network), temp DB."""
import hashlib, json, os, sys, tempfile, time, unittest

SRC = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb32_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_INTEL_SNAPSHOT"] = os.path.join(TMP, "intel_snapshot.json")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction_poly as pp  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def book(bids, asks):
    return {"bids": sorted(bids, key=lambda x: -x[0]), "asks": sorted(asks, key=lambda x: x[0]),
            "ts": time.time(), "tick": 0.01}


def cand(outcome, coin="BTC", tf="15m", px=0.75):   # GB-37: inside 72c-78c band
    now = time.time()
    return {"coin": coin, "timeframe": tf, "outcome": outcome, "slug": "x", "question": "Bitcoin Up or Down",
            "token_id": "t", "condition_id": "c-%s-%s-%s" % (coin, tf, outcome), "start_ts": now - 300,
            "end_ts": now + 600, "s_open": 100.0, "s_now": 101.0, "maker_px": px, "best_bid": px,
            "best_ask": px + 0.01, "p_est": 0.80, "edge": 0.14, "stressed_edge": 0.10, "weight": 0.0075,
            "fee_rate": 0.07, "tick": 0.01}


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        self.conn.execute("DELETE FROM prediction_poly_orders")
        self.conn.execute("DELETE FROM positions WHERE sleeve='PREDICTION'")
        self.conn.execute("DELETE FROM decisions WHERE sleeve='PREDICTION'")
        self.conn.execute("UPDATE desk_state SET equity_usd=1000 WHERE id=1")
        self.conn.commit()
        pp._skip_logged.clear()
        pp._LAST_CLOB.clear()

    def skips(self):
        return [r[0] for r in self.conn.execute(
            "SELECT reason FROM decisions WHERE sleeve='PREDICTION' AND action='SKIP'").fetchall()]

    def pending(self):
        return self.conn.execute("SELECT COUNT(*) FROM prediction_poly_orders WHERE status='PENDING'").fetchone()[0]


class TestPressure(unittest.TestCase):
    def test_bullish_up(self):
        up = book([(0.60, 1000), (0.55, 500), (0.40, 9999)], [(0.62, 100)])
        dn = book([(0.38, 100)], [(0.40, 800), (0.45, 300), (0.60, 9999)])
        r = pp.clob_book_pressure(up, dn)
        self.assertTrue(r["valid"])
        self.assertGreater(r["pressure"], 0.5)
        self.assertLessEqual(r["pressure"], 1.0)
        # 0.40 bid is outside the 10c band from 0.60 -> excluded
        self.assertAlmostEqual(r["up_bid_usd"], 0.60 * 1000 + 0.55 * 500, places=2)
        self.assertAlmostEqual(r["down_ask_usd"], 0.40 * 800 + 0.45 * 300, places=2)

    def test_bearish_down(self):
        up = book([(0.60, 50)], [(0.62, 2000)])
        dn = book([(0.38, 3000)], [(0.40, 50)])
        r = pp.clob_book_pressure(up, dn)
        self.assertTrue(r["valid"])
        self.assertLess(r["pressure"], -0.5)
        self.assertGreaterEqual(r["pressure"], -1.0)

    def test_balanced(self):
        up = book([(0.50, 100)], [(0.52, 100)])
        dn = book([(0.48, 100 * 0.50 / 0.48)], [(0.50, 100 * 0.52 / 0.50)])
        r = pp.clob_book_pressure(up, dn)
        self.assertTrue(r["valid"])
        self.assertAlmostEqual(r["pressure"], 0.0, places=6)
        self.assertEqual(pp.clob_lean(r["pressure"]), "FLAT")

    def test_missing_or_one_sided(self):
        good = book([(0.5, 10)], [(0.52, 10)])
        for up, dn in ((None, None), (good, None), (None, good), ({"bids": [], "asks": []}, good),
                       (book([(0.5, 10)], []), good), (good, book([], [(0.5, 3)]))):
            r = pp.clob_book_pressure(up, dn)
            self.assertFalse(r["valid"])
            self.assertEqual(r["pressure"], 0.0)
            self.assertIsNone(pp.clob_pressure_veto("Up", r["pressure"], r["valid"]))

    def test_lean_and_veto_side(self):
        self.assertEqual(pp.clob_lean(0.3), "BULLISH")
        self.assertEqual(pp.clob_lean(-0.3), "BEARISH")
        self.assertEqual(pp.clob_veto_side(-0.45), "UP")
        self.assertEqual(pp.clob_veto_side(0.45), "DOWN")
        self.assertIsNone(pp.clob_veto_side(0.44))
        self.assertIsNone(pp.clob_veto_side(-0.9, False))


class TestOracleVeto(Base):
    def set_pressure(self, p, valid=True, age=0.0, coin="BTC", tf="15m"):
        pp._LAST_CLOB[(coin, tf)] = {"pressure": p, "valid": valid, "ts": time.time() - age}

    def test_blocks_up_when_pressure_very_negative(self):
        self.set_pressure(-0.62)
        placed, _ = pp.place_maker_orders(self.conn, {"candidates": [cand("Up")]})
        self.assertEqual(placed, 0)
        self.assertEqual(self.pending(), 0)
        self.assertTrue(any("CLOB pressure veto: UP vs book pressure -0.62" in s for s in self.skips()), self.skips())

    def test_blocks_down_when_pressure_very_positive(self):
        self.set_pressure(0.50)
        placed, _ = pp.place_maker_orders(self.conn, {"candidates": [cand("Down")]})
        self.assertEqual(placed, 0)
        self.assertTrue(any("CLOB pressure veto: DOWN vs book pressure +0.50" in s for s in self.skips()), self.skips())

    def test_allows_aligned_and_neutral(self):
        for outcome, p in (("Up", 0.60), ("Up", 0.0), ("Up", -0.44), ("Down", -0.60), ("Down", 0.44)):
            self.setUp()
            self.set_pressure(p)
            placed, _ = pp.place_maker_orders(self.conn, {"candidates": [cand(outcome)]})
            self.assertEqual(placed, 1, (outcome, p))

    def test_fails_open_when_invalid_missing_or_stale(self):
        placed, _ = pp.place_maker_orders(self.conn, {"candidates": [cand("Up")]})
        self.assertEqual(placed, 1)
        self.setUp()
        self.set_pressure(-0.9, valid=False)
        self.assertEqual(pp.place_maker_orders(self.conn, {"candidates": [cand("Up")]})[0], 1)
        self.setUp()
        self.set_pressure(-0.9, age=pp.POLY_INTEL_STALE_SECONDS + 5)
        self.assertEqual(pp.place_maker_orders(self.conn, {"candidates": [cand("Up")]})[0], 1)

    def test_gb24_band_still_enforced_before_clob(self):
        self.set_pressure(0.0)
        placed, _ = pp.place_maker_orders(self.conn, {"candidates": [cand("Up", px=0.55)]})
        self.assertEqual(placed, 0)
        self.assertEqual(pp.ENTRY_PRICE_MIN, 0.72)   # GB-37 (was 0.60)
        self.assertEqual(pp.ENTRY_PRICE_MAX, 0.78)
        self.assertEqual(pp.MAX_WEIGHT_PER_TRADE, 0.0075)

    def test_pending_cancelled_when_pressure_turns(self):
        self.set_pressure(0.1)
        pp.place_maker_orders(self.conn, {"candidates": [cand("Up")]})
        self.assertEqual(self.pending(), 1)
        self.set_pressure(-0.7)
        pp.manage_orders(self.conn, time.time())
        self.assertEqual(self.pending(), 0)
        row = self.conn.execute("SELECT note FROM prediction_poly_orders ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIn("CLOB", row[0])


class TestAlignment(unittest.TestCase):
    def test_cases(self):
        A = pp.alignment
        self.assertEqual(A("UP", 0.4, True, 0.3), "ALIGNED")
        self.assertEqual(A("DOWN", -0.4, True, -0.3), "ALIGNED")
        self.assertEqual(A("UP", 0.3, True, -0.1), "ALIGNED")
        self.assertEqual(A("UP", 0.3, True, -0.3), "DIVERGENT")
        self.assertEqual(A("UP", -0.3, True, 0.0), "DIVERGENT")
        self.assertEqual(A("DOWN", 0.2, True, -0.3), "DIVERGENT")
        self.assertEqual(A("UP", -0.5, True, 0.3), "VETOED")
        self.assertEqual(A("DOWN", 0.6, True, None), "VETOED")
        self.assertEqual(A("UP", 0.1, True, -0.6, perps_veto=True), "VETOED")
        self.assertEqual(A("UP", 0.05, True, 0.1), "NEUTRAL")
        self.assertEqual(A("UP", None, False, None), "NEUTRAL")
        self.assertEqual(A(None, 0.5, True, 0.5), "NEUTRAL")


def fake_market(coin, tf, now):
    secs = pp.TIMEFRAMES[tf]
    st = pp.window_start(now, secs)
    return {"coin": coin, "timeframe": tf, "slug": pp.slug_for(coin, tf, st),
            "question": "%s Up or Down" % coin, "condition_id": "cid", "start_ts": float(st),
            "end_ts": float(st + secs), "up_token": coin + tf + "U", "down_token": coin + tf + "D",
            "fee_rate": 0.07, "tick": 0.01, "volume": 12345.0, "liquidity": 6789.0,
            "active": True, "accepting": True}


class TestSnapshot(Base):
    def build_res(self, now):
        markets = [fake_market(c, tf, now) for c in pp.COINS for tf in pp.TIMEFRAMES]
        books = {}
        for m in markets:
            books[m["up_token"]] = book([(0.75, 900), (0.70, 400)], [(0.76, 200)])   # GB-37: UP favorite inside 72c-78c
            books[m["down_token"]] = book([(0.24, 300)], [(0.25, 700)])
        spots = {}
        for c in pp.COINS:
            candles = {}
            for m in markets:
                candles[int(m["start_ts"])] = (100.0, 100.5)
            for i in range(70):
                candles.setdefault(int(now) - 60 * i - (int(now) % 60), (100.0, 100.0 + (i % 3) * 0.1))
            spots[c] = {"px": 100.4, "candles": candles, "source": "test", "fetched": now,
                        "sigma": 1e-4, "momentum": 0.0}
        recs = [pp._poly_market_intel(m, books[m["up_token"]], books[m["down_token"]], spots[m["coin"]], now)
                for m in markets]
        rows = [{"coin": m["coin"], "timeframe": m["timeframe"], "status": "NO_EDGE", "reason": "no edge"}
                for m in markets]
        return {"rows": rows, "candidates": [], "fetched": 8, "missing": [], "passed": 8, "priced": 16,
                "latency_s": 0.5, "scanned_epoch": now, "_intel_ctx": {"markets": recs, "missing": []}}

    def test_snapshot_fields_and_write(self):
        now = time.time()
        with open(os.environ["TIMELESS_INTEL_SNAPSHOT"], "w") as f:
            json.dump({"coins": {"BTC": {"pressure": 0.35, "lean": "BUY LEAN", "ts": now},
                                 "ETH": {"pressure": -0.6, "lean": "STRONG SELL", "ts": now}}}, f)
        snap = pp.build_poly_intel(self.conn, self.build_res(now), None, now)
        self.assertEqual(snap["markets_count"], 8)
        for k in ("ts", "ready_count", "aligned_count", "vetoed_count", "avg_spread_cents", "total_clob_depth_usd"):
            self.assertIn(k, snap)
        self.assertGreater(snap["total_clob_depth_usd"], 0)
        m = {(r["coin"], r["tf"]): r for r in snap["markets"]}
        b = m[("BTC", "15m")]
        for k in ("coin", "tf", "slug", "question", "t_left_sec", "window_end_ts", "up_bid", "up_ask", "up_mid",
                  "down_bid", "down_ask", "down_mid", "spread_cents", "fair_p_up", "fair_p_down", "best_side",
                  "edge_pct", "in_band", "up_bid_usd", "up_ask_usd", "down_bid_usd", "down_ask_usd",
                  "clob_pressure", "clob_lean", "clob_veto_side", "perps_pressure", "alignment", "volume_usd",
                  "liquidity_usd", "oracle_status", "oracle_reason"):
            self.assertIn(k, b, k)
        self.assertEqual(b["best_side"], "UP")
        self.assertTrue(b["in_band"])
        self.assertEqual(b["up_bid"], 0.75)
        self.assertAlmostEqual(b["perps_pressure"], 0.35)
        self.assertIn(b["oracle_status"], ("READY", "WAITING", "COOLDOWN", "VETOED", "WINDOW_GUARD", "OFF_BAND"))
        self.assertEqual(m[("ETH", "15m")]["alignment"], "VETOED")  # ETH perps -0.6 opposes UP
        self.assertEqual(m[("ETH", "15m")]["oracle_status"], "VETOED")
        self.assertTrue(pp.write_poly_intel(snap))
        with open(os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"]) as f:
            again = json.load(f)
        self.assertEqual(len(again["markets"]), 8)
        json.dumps(snap, allow_nan=False)

    def test_api_intel_serves_polymarket_and_keeps_perps(self):
        import dashboard
        now = time.time()
        snap = pp.build_poly_intel(self.conn, self.build_res(now), None, now)
        pp.write_poly_intel(snap)
        with open(os.environ["TIMELESS_INTEL_SNAPSHOT"], "w") as f:
            json.dump({"generated_at": now, "coins_order": [], "coins": {"BTC": {"pressure": 0.1, "ts": now}}}, f)
        old_base = dashboard.BASE
        dashboard.BASE = TMP
        try:
            os.environ.pop("TIMELESS_POLY_INTEL_SNAPSHOT")
            j = dashboard.build_intel()
            self.assertTrue(j["ok"])
            self.assertIn("BTC", j["coins"])
            self.assertIn("shadow", j)
            self.assertTrue(j["polymarket"]["ok"])
            self.assertEqual(j["polymarket"]["markets_count"], 8)
            os.remove(os.path.join(TMP, "poly_intel_snapshot.json"))
            j2 = dashboard.build_intel()
            self.assertIn("BTC", j2["coins"])
            self.assertFalse(j2["polymarket"]["ok"])
            self.assertEqual(j2["polymarket"]["markets"], [])
        finally:
            os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
            dashboard.BASE = old_base

    def test_dashboard_offline_and_ui(self):
        src = open(os.path.join(SRC, "dashboard.py"), encoding="utf-8").read()
        self.assertNotIn("<script src", src)
        self.assertNotIn("<link", src)
        self.assertIn('data-iv="poly"', src)
        self.assertIn("POLYMARKET (8 MARKETS)", src)
        self.assertIn('id="intelPerpsView"', src)

    def test_risk_untouched(self):
        h = hashlib.sha256(open(os.path.join(SRC, "risk.py"), "rb").read()).hexdigest()
        self.assertEqual(h, RISK_SHA)

    def test_no_new_hyperliquid_calls(self):
        src = open(os.path.join(SRC, "prediction_poly.py"), encoding="utf-8").read()
        self.assertEqual(src.count("HL_INFO"), 3)  # constant + allMids + candleSnapshot, unchanged
        isrc = open(os.path.join(SRC, "intel.py"), encoding="utf-8").read()
        self.assertNotIn("poly_intel_snapshot", isrc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
