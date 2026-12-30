"""GB-27 Intel engine, agent integration and /api/intel. Isolated temp files only."""
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
TMP = tempfile.mkdtemp(prefix="gb27_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_INTEL_SNAPSHOT"] = os.path.join(TMP, "intel_snapshot.json")

import db  # noqa: E402
import intel  # noqa: E402
import desk  # noqa: E402
import prediction_poly  # noqa: E402
import dashboard  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def book(bids, asks):
    return {"levels": [[{"px": str(p), "sz": str(s), "n": 1} for p, s in bids],
                       [{"px": str(p), "sz": str(s), "n": 1} for p, s in asks]]}


class PressureMath(unittest.TestCase):
    def test_bullish(self):
        p, used = intel.pressure_score(0.6, 0.5, 0.4, 0.2)
        self.assertAlmostEqual(p, 0.6 * .45 + 0.5 * .30 + 0.4 * .15 + 0.2 * .10, places=4)
        self.assertEqual(intel.classify(p), "STRONG BUY")

    def test_bearish(self):
        p, _ = intel.pressure_score(-0.8, -0.6, -0.5, -0.3)
        self.assertLess(p, -0.45)
        self.assertEqual(intel.classify(p), "STRONG SELL")

    def test_flat(self):
        p, _ = intel.pressure_score(0.1, -0.1, 0.0, 0.05)
        self.assertEqual(intel.classify(p), "FLAT")

    def test_missing_coinbase_renormalizes(self):
        p, used = intel.pressure_score(0.5, 0.5, None, 0.5)
        self.assertAlmostEqual(p, 0.5, places=4)
        self.assertNotIn("premium", used)
        p2, _ = intel.pressure_score(0.5, 0.5, 0.5, 0.5)
        self.assertAlmostEqual(p, p2, places=6)

    def test_clamp_and_none(self):
        p, _ = intel.pressure_score(5, 5, 5, 5)
        self.assertEqual(p, 1.0)
        p, _ = intel.pressure_score(-5, -5, -5, -5)
        self.assertEqual(p, -1.0)
        self.assertEqual(intel.pressure_score(None, None, None, None)[0], None)

    def test_classification_bounds(self):
        self.assertEqual(intel.classify(0.45), "STRONG BUY")
        self.assertEqual(intel.classify(0.25), "BUY LEAN")
        self.assertEqual(intel.classify(0.2499), "FLAT")
        self.assertEqual(intel.classify(-0.25), "SELL LEAN")
        self.assertEqual(intel.classify(-0.45), "STRONG SELL")
        self.assertEqual(intel.classify(None), "n/a")


class BookAndWalls(unittest.TestCase):
    def test_bands(self):
        # mid = 100
        b = book([(99.9, 10), (99.6, 5), (99.2, 4), (98.5, 3), (97.0, 100)],
                 [(100.1, 2), (100.4, 3), (100.8, 1), (101.5, 2), (103.0, 100)])
        m = intel.book_metrics(b)
        self.assertAlmostEqual(m["mid"], 100.0)
        bd = m["bands"]
        self.assertAlmostEqual(bd["0.25"]["bid_usd"], 99.9 * 10)
        self.assertAlmostEqual(bd["0.50"]["bid_usd"], 99.9 * 10 + 99.6 * 5)
        self.assertAlmostEqual(bd["1.00"]["bid_usd"], 99.9 * 10 + 99.6 * 5 + 99.2 * 4)
        self.assertAlmostEqual(bd["2.00"]["bid_usd"], 99.9 * 10 + 99.6 * 5 + 99.2 * 4 + 98.5 * 3)
        self.assertAlmostEqual(bd["0.25"]["ask_usd"], 100.1 * 2)
        self.assertGreater(m["imbalance"], 0)  # more bids than asks near price
        self.assertLessEqual(m["imbalance"], 1.0)

    def test_wall_detection_and_persistence(self):
        b = book([(99.9, 1), (99.8, 1), (99.7, 1), (99.5, 20)],
                 [(100.1, 1), (100.2, 1), (100.3, 1), (100.6, 1)])
        m = intel.book_metrics(b)
        walls = m["_walls"]
        self.assertTrue(any(w["side"] == "bid" and w["px"] == 99.5 for w in walls))
        store = {}
        t0 = 1000.0
        w1 = intel.track_walls("TEST", walls, t0, store)
        big = [w for w in w1 if w["px"] == 99.5][0]
        self.assertEqual(big["standing_sec"], 0)
        w2 = intel.track_walls("TEST", walls, t0 + 75, store)
        big2 = [w for w in w2 if w["px"] == 99.5][0]
        self.assertEqual(big2["standing_sec"], 75)
        self.assertEqual(big2["first_seen_ts"], t0)
        # wall disappears -> forgotten; reappears later -> new first_seen
        intel.track_walls("TEST", [], t0 + 100, store)
        w3 = intel.track_walls("TEST", walls, t0 + 130, store)
        self.assertEqual([w for w in w3 if w["px"] == 99.5][0]["standing_sec"], 0)

    def test_bad_book(self):
        self.assertIsNone(intel.book_metrics(None))
        self.assertIsNone(intel.book_metrics({"levels": [[], []]}))


class FlowAndPremium(unittest.TestCase):
    def test_flow(self):
        tr = [{"px": "10", "sz": "3", "side": "B", "time": 1000},
              {"px": "10", "sz": "1", "side": "A", "time": 3000}]
        f = intel.flow_metrics(tr)
        self.assertEqual(f["buy_usd"], 30.0)
        self.assertEqual(f["sell_usd"], 10.0)
        self.assertAlmostEqual(f["imbalance"], 0.5)
        self.assertEqual(f["window_sec"], 2)

    def test_accumulate_dedupes_and_rolls(self):
        store = {}
        a = [{"tid": 1, "px": "10", "sz": "1", "side": "B", "time": 0}]
        intel.accumulate_trades("X", a, store)
        b = [{"tid": 1, "px": "10", "sz": "1", "side": "B", "time": 0},
             {"tid": 2, "px": "10", "sz": "2", "side": "A", "time": 1000}]
        buf = intel.accumulate_trades("X", b, store)
        self.assertEqual(len(buf), 2)
        c = [{"tid": 3, "px": "10", "sz": "1", "side": "B", "time": 16 * 60 * 1000}]
        buf = intel.accumulate_trades("X", c, store)
        self.assertEqual(len(buf), 1)
        f = intel.flow_from_buffer(buf)
        self.assertEqual(f["imbalance"], 1.0)

    def test_premium(self):
        p = intel.coinbase_premium(100.1, 100.0)
        self.assertAlmostEqual(p["bps"], 10.0, places=3)
        self.assertAlmostEqual(p["pct"], 0.1, places=4)
        self.assertIsNone(intel.coinbase_premium(None, 100.0))
        self.assertNotIn("HYPE", intel.COINBASE_COINS)
        self.assertEqual(intel.fetch_coinbase("HYPE"), (None, False))


class ExpectedMove(unittest.TestCase):
    def test_expected_move(self):
        c = [{"h": "102", "l": "100", "c": "100"}] * 10   # 2% range
        em = intel.expected_move({"15m": c, "1h": c, "4h": c}, 0.5, 100.0)
        self.assertAlmostEqual(em["1h"]["typical_pct"], 2.0, places=4)
        self.assertAlmostEqual(em["1h"]["pct"], 2.0 * (0.75 + 0.25), places=4)
        self.assertAlmostEqual(em["1h"]["usd"], 2.0, places=4)
        em0 = intel.expected_move({"15m": c, "1h": c, "4h": []}, 0.0, 100.0)
        self.assertAlmostEqual(em0["15m"]["pct"], 1.5, places=4)
        self.assertIsNone(em0["4h"])
        em1 = intel.expected_move({"1h": c}, 1.0, 100.0)
        self.assertAlmostEqual(em1["1h"]["pct"], 2.5, places=4)

    def test_fuel_bounds(self):
        self.assertEqual(intel.fuel_score(None, None), 0.5)
        self.assertLessEqual(intel.fuel_score(500, 80), 1.0)
        self.assertGreaterEqual(intel.fuel_score(0, 0), 0.0)

    def test_narrative_uses_live_numbers(self):
        c = {"book": {"ratio_1pct": 1.5, "bid_usd_1pct": 150000, "ask_usd_1pct": 100000},
             "flow": {"delta_usd": -20000, "trades": 40}, "funding_annual_pct": 11.0,
             "pressure": -0.3, "lean": "SELL LEAN", "expected_move": {"1h": {"pct": 0.8, "usd": 370}}}
        n = intel.narrative("BTC", c)
        self.assertIn("1.50x", n)
        self.assertIn("sold $20.0K", n)
        self.assertIn("-0.30", n)


def fresh_db(name):
    path = os.path.join(TMP, name + ".sqlite")
    if os.path.exists(path):
        os.remove(path)
    db.DB_PATH = path
    db.init_db()
    return db.connect()


class BrainIntelVoter(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db(self._testMethodName)
        self.brain = desk.Brain()
        self.brain.conn = self.conn
        self._orig = intel.get_coin_intel

    def tearDown(self):
        intel.get_coin_intel = self._orig
        self.conn.close()

    def decide(self, ci):
        intel.get_coin_intel = lambda coin, now=None: ci
        d = {"vault": {"verdict": "PASS", "reasons": []}, "flag": {"direction": None}}
        self.brain.perps("TAO", d)
        return self.conn.execute("SELECT action, reason FROM decisions ORDER BY id DESC LIMIT 1").fetchone()

    def test_long_vote(self):
        row = self.decide({"pressure": 0.35, "ts": time.time(), "lean": "BUY LEAN"})
        self.assertIn("INTEL=LONG", row["reason"])
        self.assertIn("intel=+0.35", row["reason"])

    def test_short_vote(self):
        row = self.decide({"pressure": -0.35, "ts": time.time(), "lean": "SELL LEAN"})
        self.assertIn("INTEL=SHORT", row["reason"])

    def test_flat_abstains(self):
        row = self.decide({"pressure": 0.10, "ts": time.time(), "lean": "FLAT"})
        self.assertIn("INTEL=ABSTAIN", row["reason"])

    def test_stale_abstains(self):
        row = self.decide({"pressure": 0.8, "ts": time.time() - 300, "lean": "STRONG BUY"})
        self.assertIn("INTEL=ABSTAIN", row["reason"])

    def test_missing_abstains(self):
        row = self.decide(None)
        self.assertIn("INTEL=ABSTAIN", row["reason"])
        self.assertIn("intel=n/a", row["reason"])

    def test_vote_function(self):
        now = time.time()
        self.assertEqual(intel.intel_vote({"pressure": 0.35, "ts": now}, now), "LONG")
        self.assertEqual(intel.intel_vote({"pressure": -0.35, "ts": now}, now), "SHORT")
        self.assertEqual(intel.intel_vote({"pressure": 0.10, "ts": now}, now), "ABSTAIN")
        self.assertEqual(intel.intel_vote(None), "ABSTAIN")


class PolyIntelGate(unittest.TestCase):
    def test_blocks(self):
        now = time.time()
        self.assertIn("opposes UP", intel.poly_intel_check("Up", {"pressure": -0.45, "ts": now}, now)[0])
        self.assertIn("opposes UP", intel.poly_intel_check("Up", {"pressure": -0.60, "ts": now}, now)[0])
        self.assertIn("opposes DOWN", intel.poly_intel_check("Down", {"pressure": 0.45, "ts": now}, now)[0])
        self.assertIsNone(intel.poly_intel_check("Down", {"pressure": -0.60, "ts": now}, now)[0])
        self.assertIsNone(intel.poly_intel_check("Up", {"pressure": 0.60, "ts": now}, now)[0])
        self.assertIn("confirms UP", intel.poly_intel_check("Up", {"pressure": 0.30, "ts": now}, now)[1])
        self.assertIn("confirms DOWN", intel.poly_intel_check("Down", {"pressure": -0.30, "ts": now}, now)[1])
        self.assertIsNone(intel.poly_intel_check("Up", {"pressure": -0.30, "ts": now}, now)[0])

    def test_fail_open(self):
        now = time.time()
        self.assertEqual(intel.poly_intel_check("Up", None, now), (None, ""))
        self.assertEqual(intel.poly_intel_check("Up", {"pressure": -0.9, "ts": now - 500}, now), (None, ""))
        orig = intel.get_coin_intel
        intel.get_coin_intel = lambda coin, now=None: None
        try:
            self.assertEqual(prediction_poly.intel_gate("BTC", "Up"), (None, ""))
        finally:
            intel.get_coin_intel = orig

    def test_gate_wrapper_blocks(self):
        orig = intel.get_coin_intel
        intel.get_coin_intel = lambda coin, now=None: {"pressure": -0.7, "ts": time.time()}
        try:
            blk, _ = prediction_poly.intel_gate("BTC", "Up")
            self.assertIn("Intel strong bearish pressure (-0.70) opposes UP", blk)
            self.assertIsNone(prediction_poly.intel_gate("BTC", "Down")[0])
        finally:
            intel.get_coin_intel = orig


class SnapshotAndApi(unittest.TestCase):
    def test_snapshot_roundtrip_and_cache_read(self):
        snap = {"generated_at": time.time(), "coins": {"BTC": {"coin": "BTC", "ts": time.time(), "pressure": 0.3}},
                "fear_greed": None}
        self.assertTrue(intel.write_snapshot(snap))
        ci = intel.get_coin_intel("BTC")
        self.assertEqual(ci["pressure"], 0.3)
        self.assertTrue(ci["fresh"])
        self.assertIsNone(intel.get_coin_intel("NOPE"))

    def test_api_intel_live_json(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            with urllib.request.urlopen("http://127.0.0.1:%d/api/intel" % port, timeout=10) as r:
                self.assertEqual(r.status, 200)
                j = json.loads(r.read().decode("utf-8"))
            self.assertIn("coins", j)
            self.assertIn("ok", j)
            with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=10) as r:
                html = r.read().decode("utf-8")
            self.assertIn("[4] INTEL", html)
            self.assertNotIn("cdn", html.lower())
        finally:
            srv.shutdown()
            srv.server_close()


class WideBookBands(unittest.TestCase):
    """GB-28: Book Depth Mirror wider bands from aggregated nSigFigs books."""

    def btc_like(self):
        # fine book: 20 levels all within ~0.04% of mid=100 -> all 4 bands identical before the fix
        fine = book([(99.99 - i * 0.0002, 1.0) for i in range(20)],
                    [(100.01 + i * 0.0002, 1.0) for i in range(20)])
        # nSigFigs 4: reaches ~0.42%
        ns4 = book([(99.98 - i * 0.02, 3.0) for i in range(20)],
                   [(100.02 + i * 0.02, 3.0) for i in range(20)])
        # nSigFigs 3: reaches ~4%
        ns3 = book([(99.9 - i * 0.2, 40.0) for i in range(20)],
                   [(100.1 + i * 0.2, 40.0) for i in range(20)])
        return fine, ns4, ns3

    def test_fine_book_alone_is_flat(self):
        fine, _, _ = self.btc_like()
        m = intel.book_metrics(fine)
        vals = {(m["bands"][k]["bid_usd"], m["bands"][k]["ask_usd"]) for k in ("0.25", "0.50", "1.00", "2.00")}
        self.assertEqual(len(vals), 1)

    def test_merged_bands_distinct_and_monotonic(self):
        fine, ns4, ns3 = self.btc_like()
        m = intel.book_metrics(fine)
        fine_imb = m["imbalance"]
        intel.merge_wide_bands(m, fine, [("nSigFigs4", ns4), ("nSigFigs3", ns3)])
        bd = m["bands"]
        keys = ["0.25", "0.50", "1.00", "2.00"]
        for a, b in zip(keys, keys[1:]):
            self.assertLess(bd[a]["bid_usd"], bd[b]["bid_usd"])
            self.assertLess(bd[a]["ask_usd"], bd[b]["ask_usd"])
        # +-0.25% comes from the finest book that reaches it (nSigFigs 4); wider bands from nSigFigs 3
        self.assertEqual(m["band_sources"]["0.25"], "nSigFigs4")
        self.assertEqual(m["band_sources"]["0.50"], "nSigFigs3")
        self.assertEqual(m["band_sources"]["2.00"], "nSigFigs3")
        self.assertFalse(any(m["band_partial"].values()))
        # expected +-1% depth from ns3: asks 100.1,100.3,100.5,100.7,100.9 (within 1%)
        exp_ask = sum((100.1 + i * 0.2) * 40.0 for i in range(5))
        self.assertAlmostEqual(bd["1.00"]["ask_usd"], exp_ask, places=2)
        self.assertAlmostEqual(m["ask_usd_1pct"], exp_ask, places=2)
        # weighted imbalance (pressure input) and mid stay from the fine book
        self.assertEqual(m["imbalance"], fine_imb)
        self.assertAlmostEqual(m["mid"], 100.0)
        self.assertIn("fine_bands", m)

    def test_coarse_book_too_coarse_for_inner_band(self):
        # ETH-like: nSigFigs 3 buckets are wider than 0.25%, so its first level sits beyond 0.25%
        fine = book([(99.99 - i * 0.0005, 1.0) for i in range(20)], [(100.01 + i * 0.0005, 1.0) for i in range(20)])
        ns4 = book([(99.95 - i * 0.065, 5.0) for i in range(20)], [(100.05 + i * 0.065, 5.0) for i in range(20)])
        ns3 = book([(99.6 - i * 0.65, 60.0) for i in range(20)], [(100.4 + i * 0.65, 60.0) for i in range(20)])
        m = intel.book_metrics(fine)
        intel.merge_wide_bands(m, fine, [("nSigFigs4", ns4), ("nSigFigs3", ns3)])
        bd = m["bands"]
        self.assertEqual(m["band_sources"]["0.25"], "nSigFigs4")
        self.assertGreater(bd["0.25"]["bid_usd"], 0)
        self.assertEqual(m["band_sources"]["2.00"], "nSigFigs3")
        keys = ["0.25", "0.50", "1.00", "2.00"]
        for a, b in zip(keys, keys[1:]):
            self.assertLessEqual(bd[a]["bid_usd"], bd[b]["bid_usd"])
            self.assertLessEqual(bd[a]["ask_usd"], bd[b]["ask_usd"])

    def test_missing_wide_books_falls_back_to_fine(self):
        fine, _, _ = self.btc_like()
        m0 = intel.book_metrics(fine)
        m = intel.book_metrics(fine)
        intel.merge_wide_bands(m, fine, [("nSigFigs4", None), ("nSigFigs3", None)])
        self.assertEqual(m["bands"], m0["bands"])
        self.assertTrue(all(v == "fine" for v in m["band_sources"].values()))

    def test_monotonic_when_snapshots_disagree(self):
        # a coarser snapshot taken a moment apart shows less depth than the finer one
        fine, ns4, ns3 = self.btc_like()
        thin3 = book([(p, s / 100.0) for p, s in [(float(x["px"]), float(x["sz"])) for x in ns3["levels"][0]]],
                     [(p, s / 100.0) for p, s in [(float(x["px"]), float(x["sz"])) for x in ns3["levels"][1]]])
        m = intel.book_metrics(fine)
        intel.merge_wide_bands(m, fine, [("nSigFigs4", ns4), ("nSigFigs3", thin3)])
        bd = m["bands"]
        keys = ["0.25", "0.50", "1.00", "2.00"]
        for a, b in zip(keys, keys[1:]):
            self.assertLessEqual(bd[a]["bid_usd"], bd[b]["bid_usd"])
            self.assertLessEqual(bd[a]["ask_usd"], bd[b]["ask_usd"])

    def test_fetch_wide_books_cache_and_failure(self):
        _, ns4, ns3 = self.btc_like()
        calls = []
        orig = intel._post

        def fake(body, timeout=5):
            calls.append(body.get("nSigFigs"))
            return {4: ns4, 3: ns3}.get(body.get("nSigFigs"))
        intel._post = fake
        intel._STATE["wide"].clear()
        try:
            w = intel.fetch_wide_books("BTC")
            self.assertEqual([lbl for lbl, _ in w], ["nSigFigs4", "nSigFigs3"])
            self.assertTrue(all(isinstance(b, dict) for _, b in w))
            self.assertEqual(sorted(calls), [3, 4])
            intel.fetch_wide_books("BTC")          # cached: no new calls
            self.assertEqual(len(calls), 2)
            intel._STATE["wide"].clear()
            intel._post = lambda body, timeout=5: None
            w = intel.fetch_wide_books("ETH")
            self.assertEqual([b for _, b in w], [None, None])
        finally:
            intel._post = orig
            intel._STATE["wide"].clear()


class RiskUntouched(unittest.TestCase):
    def test_sha(self):
        with open(os.path.join(BASE, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
