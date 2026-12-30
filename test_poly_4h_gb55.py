"""GB-55 unit tests: Polymarket 4H Up/Down markets (BTC/ETH/SOL/XRP) added to the
PAPER-only 72c-78c Pure Hold-to-Expiry sleeve. Offline (no network), temp DB."""
import hashlib, json, os, sys, tempfile, time, unittest
from datetime import datetime, timezone

SRC = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb55_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction  # noqa: E402,F401
import prediction_poly as pp  # noqa: E402
import intel  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def utc(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp()


def book(bids, asks, tick=0.01):
    return {"bids": sorted(bids, key=lambda x: -x[0]), "asks": sorted(asks, key=lambda x: x[0]),
            "ts": time.time(), "tick": tick}


class TestDiscovery(unittest.TestCase):
    def test_timeframes_include_4h(self):
        self.assertEqual(pp.TIMEFRAMES, {"15m": 900, "1h": 3600, "4h": 14400})

    def test_4h_window_is_14400s_and_et_aligned_winter(self):
        # 2026-12-25 01:40 UTC = 8:40 PM EST -> window 8PM-12AM ET = 01:00-05:00 UTC (slug ...1798160400)
        now = utc(2026, 12, 25, 1, 40)
        st = pp.window_start(now, 14400)
        self.assertEqual(st, 1798160400)
        self.assertEqual(pp.slug_for("BTC", "4h", st), "btc-updown-4h-1798160400")
        self.assertEqual((st + 14400) - st, 14400)
        # UTC-grid floor would give the wrong slug
        self.assertNotEqual(int(now - now % 14400), st)

    def test_4h_window_summer_edt(self):
        # July: EDT (UTC-4). 8PM-12AM ET = 00:00-04:00 UTC, aligned to the UTC 4h grid.
        now = utc(2026, 7, 10, 1, 15)
        st = pp.window_start(now, 14400)
        self.assertEqual(datetime.fromtimestamp(st, timezone.utc).hour % 4, 0)
        self.assertLessEqual(st, now)
        self.assertLess(now - st, 14400)

    def test_4h_window_dst_switch_days(self):
        try:
            from zoneinfo import ZoneInfo
            et = ZoneInfo("America/New_York")
        except Exception:
            self.skipTest("zoneinfo tz data unavailable")
        for y, mo, d in ((2026, 3, 8), (2026, 11, 1), (2027, 3, 14), (2027, 11, 7)):
            base = utc(y, mo, d, 0)
            for k in range(0, 30 * 6):
                now = base + k * 600
                loc = datetime.fromtimestamp(now, et)
                exp = int(loc.replace(hour=(loc.hour // 4) * 4, minute=0, second=0, microsecond=0).timestamp())
                self.assertEqual(pp.window_start(now, 14400), exp, loc.isoformat())

    def test_15m_1h_window_start_unchanged(self):
        now = utc(2026, 12, 25, 1, 40)
        self.assertEqual(pp.window_start(now, 900), int(now - now % 900))
        self.assertEqual(pp.window_start(now, 3600), int(now - now % 3600))

    def test_slug_parsing_and_allowlist(self):
        for c in ("btc", "eth", "sol", "xrp"):
            self.assertEqual(pp.parse_slug("%s-updown-4h-1798160400" % c), (c.upper(), "4h", 1798160400))
            self.assertTrue(pp.market_allowed("%s-updown-4h-1798160400" % c, "%s Up or Down" % c))
        self.assertFalse(pp.market_allowed("doge-updown-4h-1798160400"))
        self.assertFalse(pp.market_allowed("btc-updown-5m-1798160400"))
        self.assertFalse(pp.market_allowed("btc-updown-1d-1798160400"))
        self.assertTrue(pp.market_allowed("btc-updown-15m-1798160400"))
        self.assertTrue(pp.market_allowed("eth-updown-1h-1798160400"))

    def test_discover_requests_12_markets_including_4h(self):
        asked = []
        orig = pp.fetch_event_market
        now = utc(2026, 12, 25, 1, 40)

        def fake(slug):
            asked.append(slug)
            p = pp.parse_slug(slug)
            return {"slug": slug, "question": "%s Up or Down" % p[0], "outcomes": json.dumps(["Up", "Down"]),
                    "clobTokenIds": json.dumps(["u-" + slug, "d-" + slug]), "conditionId": "c-" + slug,
                    "active": True, "closed": False, "acceptingOrders": True, "feesEnabled": False}
        try:
            pp.fetch_event_market = fake
            mk, missing = pp.discover(now)
        finally:
            pp.fetch_event_market = orig
        self.assertEqual(len(asked), 12)
        self.assertEqual(missing, [])
        self.assertEqual(len(mk), 12)
        four = [m for m in mk if m["timeframe"] == "4h"]
        self.assertEqual(sorted(m["coin"] for m in four), ["BTC", "ETH", "SOL", "XRP"])
        for m in four:
            self.assertEqual(m["end_ts"] - m["start_ts"], 14400)
            self.assertEqual(m["slug"], "%s-updown-4h-%d" % (m["coin"].lower(), int(m["start_ts"])))
            self.assertEqual(m["up_token"], "u-" + m["slug"])

    def test_spot_lookback_covers_4h_window_open(self):
        self.assertGreaterEqual(pp.SPOT_LOOKBACK_SECONDS, 14400 + 3600)


class TestSymbols(unittest.TestCase):
    def test_symbol_format(self):
        self.assertEqual(pp.pos_symbol("btc", "4h", "up"), "poly-BTC-4H-UP")
        self.assertEqual(pp.pos_symbol("ETH", "4h", "Down"), "poly-ETH-4H-DOWN")
        self.assertEqual(pp.pos_symbol("SOL", "4h", "UP"), "poly-SOL-4H-UP")
        self.assertEqual(pp.pos_symbol("XRP", "4h", "DOWN"), "poly-XRP-4H-DOWN")
        for s in ("poly-BTC-4H-UP", "poly-ETH-4H-DOWN", "poly-SOL-4H-DOWN", "poly-XRP-4H-UP",
                  "poly-BTC-15M-UP", "poly-BTC-1H-DOWN"):
            self.assertTrue(pp.is_poly_symbol(s), s)
        self.assertFalse(pp.is_poly_symbol("poly-DOGE-4H-UP"))
        self.assertFalse(pp.is_poly_symbol("#1234"))


class TestTimeGate4h(unittest.TestCase):
    def test_4h_entry_window(self):
        self.assertEqual(pp.MIN_T_LEFT["4h"], 1920.0)
        self.assertIsNone(pp.time_gate("4h", 14400))        # just started (no opening buffer, like 1h)
        self.assertIsNone(pp.time_gate("4h", 7200))
        self.assertIsNone(pp.time_gate("4h", 1920))         # exactly 32 min left: allowed
        self.assertIn("too close", pp.time_gate("4h", 1919))
        self.assertIn("too close", pp.time_gate("4h", 300))
        self.assertEqual(pp.time_gate("4h", 0), "window ended")
        self.assertEqual(pp.time_gate("4h", 14401), "window not started yet")
        self.assertIn("not traded", pp.time_gate("1d", 3600))

    def test_existing_gates_unchanged(self):
        self.assertEqual(pp.MIN_T_LEFT["15m"], 120.0)
        self.assertEqual(pp.MIN_T_LEFT["1h"], 480.0)
        self.assertIn("buffer", pp.time_gate("15m", 850))
        self.assertIn("too close", pp.time_gate("1h", 479))

    def test_fair_probability_scales_sqrt_t(self):
        # same move, more time left -> probability closer to 50%
        p_short = pp.fair_p_up(101.0, 100.0, 1e-4, 600)
        p_long = pp.fair_p_up(101.0, 100.0, 1e-4, 4 * 3600)
        self.assertGreater(p_short, p_long)
        self.assertGreater(p_long, 0.5)


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        self.conn.execute("DELETE FROM prediction_poly_orders")
        self.conn.execute("DELETE FROM prediction_poly_positions")
        self.conn.execute("DELETE FROM positions WHERE sleeve='PREDICTION'")
        self.conn.execute("DELETE FROM decisions WHERE sleeve='PREDICTION'")
        self.conn.execute("UPDATE desk_state SET equity_usd=1000, kill_switch=0 WHERE id=1")
        self.conn.commit()
        pp._skip_logged.clear()
        pp._LAST_CLOB.clear()
        self.orig = (pp.fetch_clob_book, pp.fetch_event_market)

    def tearDown(self):
        pp.fetch_clob_book, pp.fetch_event_market = self.orig

    def cand(self, px, coin="BTC", tf="4h", side="Up"):
        now = time.time()
        return {"coin": coin, "timeframe": tf, "outcome": side, "slug": "%s-updown-%s-1" % (coin.lower(), tf),
                "question": "%s Up or Down - test" % coin, "condition_id": "cond-%s-%s-%s" % (coin, tf, side),
                "token_id": "tok1", "start_ts": now - 3000, "end_ts": now + 11000, "s_open": 1.0, "s_now": 1.0,
                "maker_px": px, "best_bid": px, "best_ask": px + 0.01, "p_est": 0.9, "edge": 0.15,
                "stressed_edge": 0.1, "weight": 0.0075, "fee_rate": 0.05, "tick": 0.01}

    def place(self, cands):
        return pp.place_maker_orders(self.conn, {"candidates": cands})[0]

    def pending(self):
        return self.conn.execute("SELECT * FROM prediction_poly_orders WHERE status='PENDING'").fetchall()

    def open_pos(self, entry=0.75, coin="BTC", tf="4h", side="UP", end_in=3600.0, size=7.5):
        now = time.time()
        sym = "poly-%s-%s-%s" % (coin, tf.upper(), side)
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
            " mint, last_price, mode, remaining_frac, realized_usd) VALUES (?,?,?,'LONG',?,?,?,'OPEN',?,?, 'PAPER',1.0,0)",
            (db.ts(), "PREDICTION", sym, entry, entry * 0.80, size, "tok1", entry))
        pid = cur.lastrowid
        self.conn.execute(
            "INSERT INTO prediction_poly_positions (position_id, slug, coin, timeframe, direction, token_id,"
            " condition_id, start_ts, end_ts, s_open, s_entry, p_est, fee_rate, tp_price, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "%s-updown-%s-1" % (coin.lower(), tf), coin, tf, "Up" if side == "UP" else "Down", "tok1", "cond1",
             now - 6000, now + end_in, 100.0, 100.0, 0.9, 0.05, pp.tp_price_for(entry), db.ts()))
        self.conn.commit()
        return pid

    def pos(self, pid):
        return self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()

    def manage_at_bid(self, bid):
        pp.fetch_clob_book = lambda t: book([(bid, 5000)], [(round(bid + 0.01, 4), 5000)])
        return pp.manage_positions(self.conn)

    def settle(self, pid, outcome_px):
        self.conn.execute("UPDATE prediction_poly_positions SET end_ts=? WHERE position_id=?", (time.time() - 5, pid))
        self.conn.commit()
        pp.fetch_event_market = lambda slug: {"clobTokenIds": json.dumps(["tok1", "tok2"]),
                                              "outcomePrices": json.dumps([str(outcome_px), str(1.0 - outcome_px)]),
                                              "closed": True}
        return pp.manage_positions(self.conn)


class TestBand4h(Base):
    def test_band_constants_unchanged(self):
        self.assertEqual((pp.ENTRY_PRICE_MIN, pp.ENTRY_PRICE_MAX), (0.72, 0.78))

    def test_4h_band_accept_reject(self):
        for px, ok in ((0.71, False), (0.72, True), (0.75, True), (0.78, True), (0.79, False), (0.65, False)):
            self.setUp()
            n = self.place([self.cand(px, "BTC", "4h")])
            self.assertEqual(n, 1 if ok else 0, px)
            if ok:
                self.assertEqual(pp.pos_symbol("BTC", self.pending()[0]["timeframe"], "UP"), "poly-BTC-4H-UP")

    def test_4h_fill_creates_4h_symbol(self):
        self.assertEqual(self.place([self.cand(0.75, "ETH", "4h", "Down")]), 1)
        o = self.pending()[0]
        pid = pp._fill_order(self.conn, o, time.time())
        p = self.pos(pid)
        self.assertEqual(p["symbol"], "poly-ETH-4H-DOWN")
        self.assertEqual(p["mode"], "PAPER")
        self.assertEqual([x["id"] for x in pp.open_poly(self.conn)], [pid])   # recognized, not retired as legacy


class TestHold4h(Base):
    def test_4h_holds_through_tp_and_sl_levels(self):
        self.assertTrue(pp.HOLD_TO_EXPIRY)
        pid = self.open_pos(entry=0.75)
        for bid in (0.94, 0.99, 0.60, 0.375, 0.10):
            self.manage_at_bid(bid)
            self.assertEqual(self.pos(pid)["status"], "OPEN", bid)
        self.assertIsNone(self.conn.execute("SELECT * FROM trades WHERE position_id=? AND side='SELL'", (pid,)).fetchone())

    def test_4h_not_settled_before_expiry_even_if_resolved(self):
        pid = self.open_pos(entry=0.75, end_in=1800)
        pp.fetch_event_market = lambda slug: {"clobTokenIds": json.dumps(["tok1", "tok2"]),
                                              "outcomePrices": json.dumps(["1", "0"]), "closed": True}
        self.manage_at_bid(0.99)
        self.assertEqual(self.pos(pid)["status"], "OPEN")

    def test_4h_win_settles_at_1(self):
        pid = self.open_pos(entry=0.75, coin="SOL", size=7.5)
        notes = self.settle(pid, 1.0)
        p = self.pos(pid)
        self.assertIn("settled #%d" % pid, notes)
        self.assertEqual(p["status"], "CLOSED")
        self.assertAlmostEqual(p["last_price"], 1.0)
        self.assertAlmostEqual(p["pnl_usd"], (1.0 / 0.75 - 1.0) * 7.5, places=6)
        fee = self.conn.execute("SELECT fee_usd FROM trades WHERE position_id=? AND side='SELL'", (pid,)).fetchone()[0]
        self.assertEqual(fee, 0.0)

    def test_4h_loss_settles_at_0_and_coin_cooldown_blocks_all_tfs(self):
        pid = self.open_pos(entry=0.75, coin="XRP", size=7.5)
        self.settle(pid, 0.0)
        p = self.pos(pid)
        self.assertEqual(p["status"], "CLOSED")
        self.assertAlmostEqual(p["last_price"], 0.0)
        self.assertAlmostEqual(p["pnl_usd"], -7.5, places=6)
        self.assertGreater(pp.coin_loss_cooldown(self.conn, "XRP"), 3500)
        self.assertEqual(self.place([self.cand(0.75, "XRP", "4h"), self.cand(0.75, "XRP", "15m")]), 0)
        self.assertEqual(self.place([self.cand(0.75, "BTC", "4h")]), 1)


class TestSharedCap(Base):
    def test_cap_is_3(self):
        self.assertEqual(pp.MAX_OPEN_POLY, 3)

    def test_cap_shared_across_15m_1h_4h_orders(self):
        n = self.place([self.cand(0.75, "BTC", "15m"), self.cand(0.75, "ETH", "1h"),
                        self.cand(0.75, "SOL", "4h"), self.cand(0.75, "XRP", "4h")])
        self.assertEqual(n, 3)
        self.assertEqual(len(self.pending()), 3)

    def test_cap_shared_with_open_positions(self):
        self.open_pos(coin="BTC", tf="15m")
        self.open_pos(coin="ETH", tf="4h")
        n = self.place([self.cand(0.75, "SOL", "4h"), self.cand(0.75, "XRP", "1h")])
        self.assertEqual(n, 1)
        self.open_pos(coin="SOL", tf="1h")
        self.assertEqual(self.place([self.cand(0.75, "XRP", "4h", "Down")]), 0)


class TestClobKeys(unittest.TestCase):
    def setUp(self):
        pp._LAST_CLOB.clear()

    def test_intel_keys_cover_12_markets(self):
        mk = intel.poly_clob_markets()
        self.assertEqual(len(mk), 12)
        for c in ("BTC", "ETH", "SOL", "XRP"):
            self.assertIn((c, "4h"), mk)
        self.assertEqual(intel.poly_clob_key("btc", "4H"), ("BTC", "4h"))
        self.assertEqual(intel.poly_clob_key("eth", "4hr"), ("ETH", "4h"))
        self.assertEqual(pp._clob_key("sol", "4H"), ("SOL", "4h"))

    def test_4h_clob_veto_lookup(self):
        pp._LAST_CLOB[pp._clob_key("BTC", "4h")] = {"pressure": -0.80, "valid": True, "ts": time.time()}
        why, _ = pp.clob_gate({"coin": "BTC", "timeframe": "4h", "outcome": "Up"})
        self.assertIsNotNone(why)
        self.assertIn("CLOB pressure veto", why)
        why2, _ = pp.clob_gate({"coin": "BTC", "timeframe": "4H", "outcome": "Down"})
        self.assertIsNone(why2)
        # 15m / 1h of the same coin are separate keys (no bleed)
        self.assertIsNone(pp.clob_gate({"coin": "BTC", "timeframe": "15m", "outcome": "Up"})[0])
        pp._LAST_CLOB[pp._clob_key("ETH", "4h")] = {"pressure": 0.70, "valid": True, "ts": time.time()}
        self.assertIsNotNone(pp.clob_gate({"coin": "ETH", "timeframe": "4h", "outcome": "Down"})[0])

    def test_scan_records_4h_pressure_under_key(self):
        now = time.time()
        m = {"coin": "XRP", "timeframe": "4h", "slug": "xrp-updown-4h-1", "question": "XRP Up or Down",
             "start_ts": now - 3600, "end_ts": now + 10800, "fee_rate": 0.0, "up_token": "u", "down_token": "d"}
        up = book([(0.74, 1000)], [(0.76, 1000)])
        dn = book([(0.24, 1000)], [(0.26, 1000)])
        rec = pp._poly_market_intel(m, up, dn, None, now)
        pp._LAST_CLOB[pp._clob_key(m["coin"], m["timeframe"])] = {"pressure": rec["clob_pressure"],
                                                                  "valid": bool(rec["clob_valid"]), "ts": now}
        self.assertIn(("XRP", "4h"), pp._LAST_CLOB)
        self.assertTrue(pp._LAST_CLOB[("XRP", "4h")]["valid"])


class TestSafety(unittest.TestCase):
    def test_paper_only(self):
        self.assertTrue(pp.PAPER_ONLY)

    def test_risk_sha(self):
        with open(os.path.join(SRC, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)

    def test_dashboard_labels(self):
        with open(os.path.join(SRC, "dashboard.py"), encoding="utf-8") as f:
            s = f.read()
        self.assertIn("LIVE POLYMARKET RADAR · 15M / 1H / 4H", s)
        self.assertIn("12 MARKETS", s)
        self.assertNotIn("8 MARKETS", s)


if __name__ == "__main__":
    unittest.main(verbosity=2)
