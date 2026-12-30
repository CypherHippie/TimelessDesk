"""GB-31 Hyperliquid rate-limit fix: market.py short caches + throttled HTTP logging,
intel.py slower cadence, sequential pacing and HTTP 429 backoff. Offline (fake HTTP only)."""
import hashlib
import os
import sys
import tempfile
import threading
import time
import unittest

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
TMP = tempfile.mkdtemp(prefix="gb31_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_INTEL_SNAPSHOT"] = os.path.join(TMP, "intel_snapshot.json")
os.environ["TIMELESS_MARKET_LOG"] = os.path.join(TMP, "desk.log")

import market  # noqa: E402
import intel  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


class Resp:
    def __init__(self, status, data=None):
        self.status_code = status
        self._d = data

    def json(self):
        return self._d


META = [{"universe": [{"name": "BTC"}, {"name": "ETH"}]},
        [{"funding": "0.00001", "openInterest": "10", "markPx": "100"},
         {"funding": "-0.00002", "openInterest": "20", "markPx": "50"}]]


def book(px=100.0):
    return {"coin": "X", "time": int(time.time() * 1000),
            "levels": [[{"px": str(px), "sz": "1", "n": 1}], [{"px": str(px + 0.1), "sz": "1", "n": 1}]]}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t


class MarketCache(unittest.TestCase):
    def setUp(self):
        self.orig_post = market._S.post
        self.orig_time = market.time.time
        self.clock = Clock()
        market.time.time = self.clock.time
        market.set_hl_cache_enabled(True)
        market.clear_hl_cache()
        self.calls = []
        self.status = 200

    def tearDown(self):
        market._S.post = self.orig_post
        market.time.time = self.orig_time
        market.set_hl_cache_enabled(True)
        market.clear_hl_cache()

    def fake(self, url, json=None, timeout=None):
        self.calls.append(json)
        if self.status != 200:
            return Resp(self.status)
        t = json.get("type")
        if t == "metaAndAssetCtxs":
            return Resp(200, META)
        if t == "l2Book":
            return Resp(200, book())
        if t == "allMids":
            return Resp(200, {"BTC": "100"})
        return Resp(200, {})

    def n(self, typ):
        return sum(1 for c in self.calls if c.get("type") == typ)

    def test_meta_cache_hit_and_expiry(self):
        market._S.post = self.fake
        a = market.hl_meta_ctxs()
        self.clock.t += 4.9
        b = market.hl_meta_ctxs()
        self.assertEqual(self.n("metaAndAssetCtxs"), 1)
        self.assertEqual(a, b)
        b["BTC"]["funding"] = "999"          # callers mutating a result must not poison the cache
        self.assertEqual(market.hl_meta_ctxs()["BTC"]["funding"], "0.00001")
        self.clock.t += 0.2                   # 5.1s -> expired
        market.hl_meta_ctxs()
        self.assertEqual(self.n("metaAndAssetCtxs"), 2)
        self.assertEqual(market.hl_funding_rates()["ETH"], -0.00002)   # funding uses the cache too

    def test_meta_failure_not_cached(self):
        market._S.post = self.fake
        self.status = 429
        self.assertIsNone(market.hl_meta_ctxs())
        self.status = 200
        self.assertIsNotNone(market.hl_meta_ctxs())
        self.assertEqual(self.n("metaAndAssetCtxs"), 2)

    def test_book_cache_hit_expiry_and_keys(self):
        market._S.post = self.fake
        market.hl_book("BTC")
        self.clock.t += 1.0
        market.hl_book("BTC")
        self.assertEqual(self.n("l2Book"), 1)
        market.hl_book("ETH")                # separate key per coin
        self.assertEqual(self.n("l2Book"), 2)
        self.clock.t += 0.6                  # BTC 1.6s old -> refetch
        market.hl_book("BTC")
        self.assertEqual(self.n("l2Book"), 3)
        self.assertLess(market.BOOK_CACHE_TTL, 5.0)

    def test_cache_can_be_disabled(self):
        market._S.post = self.fake
        market.set_hl_cache_enabled(False)
        market.hl_meta_ctxs(); market.hl_meta_ctxs()
        market.hl_book("BTC"); market.hl_book("BTC")
        self.assertEqual(self.n("metaAndAssetCtxs"), 2)
        self.assertEqual(self.n("l2Book"), 2)

    def test_all_mids_never_cached(self):
        market._S.post = self.fake
        for _ in range(4):
            self.assertEqual(market.hl_all_mids(), {"BTC": "100"})
        self.assertEqual(self.n("allMids"), 4)
        self.status = 429                     # an outage is reported immediately, never hidden by a cache
        self.assertIsNone(market.hl_all_mids())

    def test_thread_safety_single_flight(self):
        def slow(url, json=None, timeout=None):
            time.sleep(0.05)
            return self.fake(url, json, timeout)
        market._S.post = slow
        ths = [threading.Thread(target=market.hl_meta_ctxs) for _ in range(6)]
        [t.start() for t in ths]; [t.join() for t in ths]
        self.assertEqual(self.n("metaAndAssetCtxs"), 1)

    def test_http_429_logged_throttled(self):
        market._S.post = self.fake
        market._http_log_last.clear()
        path = os.environ["TIMELESS_MARKET_LOG"]
        if os.path.exists(path):
            os.remove(path)
        self.status = 429
        for _ in range(5):
            market.hl_all_mids()
        market.hl_book("SOL")
        with open(path, encoding="utf-8") as f:
            lines = [l for l in f.read().splitlines() if "HTTP 429" in l]
        self.assertEqual(len(lines), 2, lines)       # one per endpoint (allMids, l2Book)
        self.assertTrue(any("allMids" in l and "RATE LIMITED" in l for l in lines), lines)
        self.clock.t += 16
        market.hl_all_mids()
        with open(path, encoding="utf-8") as f:
            lines = [l for l in f.read().splitlines() if "HTTP 429" in l and "allMids" in l]
        self.assertEqual(len(lines), 2)
        self.assertIn("+4 more", lines[-1])


# ------------------------------------------------------------------ intel
def mk_levels(mid, step_pct, n=20, sz=1.0):
    bids = [(mid * (1 - step_pct / 100 * (i + 1)), sz) for i in range(n)]
    asks = [(mid * (1 + step_pct / 100 * (i + 1)), sz) for i in range(n)]
    return book_of(bids, asks)


def book_of(bids, asks):
    return {"levels": [[{"px": "%.8g" % p, "sz": str(s), "n": 1} for p, s in bids],
                       [{"px": "%.8g" % p, "sz": str(s), "n": 1} for p, s in asks]]}


class IntelPacing(unittest.TestCase):
    def setUp(self):
        self.orig_post = intel._S.post
        self.orig_get = intel._get
        self.orig_pace = intel.HL_PACE_SECONDS
        intel._get = lambda url, timeout=5: {"price": "100"} if "coinbase" in url else {"data": [{"value": "50"}]}
        intel._STATE["wide"].clear()
        intel._STATE["candles"].clear()
        intel._STATE["coins"].clear()
        intel.reset_rate_limit_state()
        self.calls = []
        self.threads = set()
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.limit_on = None

    def tearDown(self):
        intel._S.post = self.orig_post
        intel._get = self.orig_get
        intel.HL_PACE_SECONDS = self.orig_pace
        intel._STATE["wide"].clear()
        intel._STATE["candles"].clear()
        intel.reset_rate_limit_state()

    def fake(self, url, json=None, timeout=None):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(0.005)
            self.calls.append(dict(json))
            self.threads.add(threading.current_thread().name)
            if self.limit_on is not None and len(self.calls) >= self.limit_on:
                return Resp(429)
            t = json.get("type")
            if t == "metaAndAssetCtxs":
                return Resp(200, [{"universe": [{"name": c} for c in intel.COINS]},
                                  [{"funding": "0.00001", "openInterest": "10", "markPx": "100",
                                    "oraclePx": "100", "dayNtlVlm": "1000"} for _ in intel.COINS]])
            if t == "l2Book":
                ns = json.get("nSigFigs")
                step = {None: 0.004, 4: 0.06, 3: 0.6}[ns]
                return Resp(200, mk_levels(100.0, step))
            if t == "recentTrades":
                return Resp(200, [{"tid": 1, "time": int(time.time() * 1000), "side": "B", "px": "100", "sz": "1"}])
            if t == "candleSnapshot":
                return Resp(200, [{"t": i, "o": "100", "h": "101", "l": "99", "c": "100", "v": "1"} for i in range(30)])
            return Resp(200, {})
        finally:
            with self.lock:
                self.active -= 1

    def count(self, typ, ns="any"):
        return sum(1 for c in self.calls if c.get("type") == typ and (ns == "any" or c.get("nSigFigs") == ns))

    def test_constants(self):
        self.assertGreaterEqual(intel.REFRESH_SECONDS, 40.0)
        self.assertLessEqual(intel.REFRESH_SECONDS, 50.0)    # dashboard INTEL node is green while <= 60s old
        self.assertGreaterEqual(intel.WIDE_CACHE_SECONDS, 120.0)
        self.assertGreaterEqual(intel.CANDLE_REFRESH_SECONDS, 600.0)
        self.assertTrue(0.05 <= intel.HL_PACE_SECONDS <= 0.2)
        self.assertTrue(45.0 <= intel.RATE_LIMIT_BACKOFF_SECONDS <= 60.0)
        self.assertEqual(intel.FRESH_MAX_AGE, 120.0)

    def test_sequential_no_parallel_and_paced(self):
        intel._S.post = self.fake
        intel.HL_PACE_SECONDS = 0.02
        t0 = time.time()
        snap = intel.refresh_all()
        dt = time.time() - t0
        self.assertEqual(self.max_active, 1, "Hyperliquid calls must not overlap")
        self.assertEqual(self.threads, {threading.current_thread().name})
        self.assertGreaterEqual(dt, 0.02 * (len(self.calls) - 1) * 0.9)
        self.assertFalse(snap["rate_limited"])
        errs = [e for c in snap["coins"].values() for e in c["errors"] if e.startswith("l2Book")]
        self.assertEqual(errs, [])
        for c in snap["coins"].values():
            b = c["book"]["bands"]
            vals = [b[k]["bid_usd"] for k in ("0.25", "0.50", "1.00", "2.00")]
            self.assertEqual(vals, sorted(vals))
            self.assertTrue(all(x['bid_usd'] > 0 for x in b.values()))

    def test_wide_books_reused_for_120s(self):
        intel._S.post = self.fake
        intel.HL_PACE_SECONDS = 0
        intel.refresh_all()
        wide1 = self.count("l2Book", 4) + self.count("l2Book", 3)
        self.assertEqual(wide1, 18)
        self.calls.clear()
        intel.refresh_all()
        self.assertEqual(self.count("l2Book", 4) + self.count("l2Book", 3), 0)
        self.assertEqual(self.count("l2Book", None), 9)
        # age the wide cache by 121 s -> refetch
        for k in list(intel._STATE["wide"]):
            ts, b = intel._STATE["wide"][k]
            intel._STATE["wide"][k] = (ts - 121, b)
        self.calls.clear()
        intel.refresh_all()
        self.assertEqual(self.count("l2Book", 4) + self.count("l2Book", 3), 18)

    def test_429_aborts_cycle_preserves_data_and_backoff(self):
        intel._S.post = self.fake
        intel.HL_PACE_SECONDS = 0
        good = intel.refresh_all()
        prev = {k: dict(v) for k, v in good["coins"].items()}
        self.calls.clear()
        self.limit_on = 4                      # meta + a few coin calls, then 429
        snap = intel.refresh_all()
        self.assertTrue(snap["rate_limited"])
        # after the 429 no further HTTP calls were made in this cycle
        first429 = 4
        self.assertEqual(len(self.calls), first429)
        for k in intel.COINS:
            c = snap["coins"][k]
            self.assertNotIn("l2Book", c["errors"], k)
            self.assertIsNotNone(c["book"], k)
            if k != "BTC":          # BTC's fine book arrived before the 429, so BTC is freshly rebuilt
                self.assertEqual(c["ts"], prev[k]["ts"], k)
        self.assertFalse(intel.rate_limited() is False)
        # loop backs off
        stop = threading.Event()
        waits = []
        stop.wait = lambda w: waits.append(w) or stop.set()
        lp = intel.IntelLoop(stop, log=lambda m: waits.append(m))
        lp.run()
        self.assertTrue(any(isinstance(w, float) and w >= 45.0 for w in waits), waits)
        self.assertTrue(any(isinstance(w, str) and "429" in w for w in waits), waits)
        # next cycle recovers
        self.limit_on = None
        snap = intel.refresh_all()
        self.assertFalse(snap["rate_limited"])


class RiskUntouched(unittest.TestCase):
    def test_sha(self):
        with open(os.path.join(BASE, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
