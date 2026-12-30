"""GB-37 unit tests: Polymarket entry band narrowed to 72c-78c + Pure Hold-to-Expiry
(no routine early TP, no routine early SL). Offline (no network), temp DB."""
import hashlib, json, os, sys, tempfile, time, unittest

SRC = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb37_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction  # noqa: E402,F401
import prediction_poly as pp  # noqa: E402
import killswitch  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def book(bids, asks, tick=0.01):
    return {"bids": sorted(bids, key=lambda x: -x[0]), "asks": sorted(asks, key=lambda x: x[0]),
            "ts": time.time(), "tick": tick}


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

    def cand(self, px, coin="BTC", tf="15m", side="Up"):
        now = time.time()
        return {"coin": coin, "timeframe": tf, "outcome": side, "slug": "%s-updown-%s-1" % (coin.lower(), tf),
                "question": "%s Up or Down - test" % coin, "condition_id": "cond-%s-%s-%s" % (coin, tf, side),
                "token_id": "tok1", "start_ts": now - 300, "end_ts": now + 600, "s_open": 1.0, "s_now": 1.0,
                "maker_px": px, "best_bid": px, "best_ask": px + 0.01, "p_est": 0.9, "edge": 0.15,
                "stressed_edge": 0.1, "weight": 0.0075, "fee_rate": 0.05, "tick": 0.01}

    def place(self, cands):
        return pp.place_maker_orders(self.conn, {"candidates": cands})[0]

    def open_pos(self, entry=0.75, coin="BTC", tf="15m", side="UP", end_in=300.0, size=7.5, stop_frac=0.80):
        """Insert a filled Polymarket PAPER position (+ meta) like _fill_order would."""
        now = time.time()
        sym = "poly-%s-%s-%s" % (coin, tf.upper(), side)
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
            " mint, last_price, mode, remaining_frac, realized_usd) VALUES (?,?,?,'LONG',?,?,?,'OPEN',?,?, 'PAPER',1.0,0)",
            (db.ts(), "PREDICTION", sym, entry, entry * stop_frac, size, "tok1", entry))
        pid = cur.lastrowid
        self.conn.execute(
            "INSERT INTO prediction_poly_positions (position_id, slug, coin, timeframe, direction, token_id,"
            " condition_id, start_ts, end_ts, s_open, s_entry, p_est, fee_rate, tp_price, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "%s-updown-%s-1" % (coin.lower(), tf), coin, tf, "Up" if side == "UP" else "Down", "tok1", "cond1",
             now - 600, now + end_in, 100.0, 100.0, 0.9, 0.05, pp.tp_price_for(entry), db.ts()))
        self.conn.commit()
        return pid

    def pos(self, pid):
        return self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()

    def manage_at_bid(self, bid):
        pp.fetch_clob_book = lambda t: book([(bid, 5000)], [(round(bid + 0.01, 4), 5000)])
        return pp.manage_positions(self.conn)

    def settle(self, pid, outcome_px):
        """Force expiry and a Polymarket resolution of outcome_px (1.0 win / 0.0 loss)."""
        self.conn.execute("UPDATE prediction_poly_positions SET end_ts=? WHERE position_id=?", (time.time() - 5, pid))
        self.conn.commit()
        pp.fetch_event_market = lambda slug: {"clobTokenIds": json.dumps(["tok1", "tok2"]),
                                              "outcomePrices": json.dumps([str(outcome_px), str(1.0 - outcome_px)]),
                                              "closed": True}
        return pp.manage_positions(self.conn)

    def sell_trade(self, pid):
        return self.conn.execute("SELECT * FROM trades WHERE position_id=? AND side='SELL' ORDER BY id DESC",
                                 (pid,)).fetchone()


class TestBand(Base):
    def test_constants(self):
        self.assertEqual(pp.ENTRY_PRICE_MIN, 0.72)
        self.assertEqual(pp.ENTRY_PRICE_MAX, 0.78)
        self.assertTrue(pp.HOLD_TO_EXPIRY)
        self.assertTrue(pp.PAPER_ONLY)

    def test_071_rejected(self):
        self.assertIsNotNone(pp.price_band_gate(0.71))
        self.assertIn("0.72-0.78", pp.price_band_gate(0.71))
        self.assertEqual(self.place([self.cand(0.71)]), 0)

    def test_072_accepted(self):
        self.assertIsNone(pp.price_band_gate(0.72))
        self.assertEqual(self.place([self.cand(0.72)]), 1)

    def test_075_accepted(self):
        self.assertIsNone(pp.price_band_gate(0.75))
        self.assertEqual(self.place([self.cand(0.75)]), 1)

    def test_078_accepted(self):
        self.assertIsNone(pp.price_band_gate(0.78))
        self.assertEqual(self.place([self.cand(0.78)]), 1)

    def test_079_rejected(self):
        self.assertIsNotNone(pp.price_band_gate(0.79))
        self.assertEqual(self.place([self.cand(0.79)]), 0)

    def test_old_band_lower_part_rejected(self):
        for px in (0.60, 0.65, 0.70, 0.719):
            self.assertIsNotNone(pp.price_band_gate(px), px)

    def test_pending_order_below_72_cancelled_before_fill(self):
        now = time.time()
        self.conn.execute(
            "INSERT INTO prediction_poly_orders (created_at, created_epoch, slug, coin, timeframe, direction, question,"
            " token_id, condition_id, start_ts, end_ts, s_open, s_entry, limit_px, size_usd, p_est, edge, stressed_edge,"
            " fee_rate, tick, status, status_epoch) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING', ?)",
            (db.ts(), now, "btc-updown-15m-1", "BTC", "15m", "Up", "q", "tok1", "cond1", now - 300, now + 500,
             100.0, 100.0, 0.66, 6.0, 0.8, 0.12, 0.08, 0.05, 0.01, now))
        self.conn.commit()
        pp.fetch_clob_book = lambda t: book([(0.65, 5000)], [(0.66, 5000)])
        pp.manage_orders(self.conn)
        self.assertEqual(len(pp.open_poly(self.conn)), 0)
        self.assertEqual(self.conn.execute("SELECT status FROM prediction_poly_orders").fetchone()[0], "EXPIRED")


class TestHoldToExpiry(Base):
    def test_plus_25_and_35_do_not_take_profit(self):
        pid = self.open_pos(entry=0.72)
        for gain in (0.25, 0.30, 0.35):
            self.manage_at_bid(round(min(0.99, 0.72 * (1 + gain)), 4))
            self.assertEqual(self.pos(pid)["status"], "OPEN", gain)
        self.manage_at_bid(0.99)
        self.assertEqual(self.pos(pid)["status"], "OPEN")
        self.assertIsNone(self.sell_trade(pid))

    def test_old_tp_price_does_not_exit(self):
        pid = self.open_pos(entry=0.75)   # old TP would be min(0.9375, 0.79) = 0.79
        self.manage_at_bid(pp.tp_price_for(0.75))
        self.assertEqual(self.pos(pid)["status"], "OPEN")

    def test_minus_20_30_50_do_not_stop(self):
        pid = self.open_pos(entry=0.75)
        for drop in (0.20, 0.25, 0.30, 0.50, 0.90):
            self.manage_at_bid(round(0.75 * (1 - drop), 4))
            self.assertEqual(self.pos(pid)["status"], "OPEN", drop)
        self.assertIsNone(self.sell_trade(pid))

    def test_old_stored_30pct_stop_does_not_exit(self):
        pid = self.open_pos(entry=0.75, stop_frac=0.70)
        self.manage_at_bid(0.40)
        self.assertEqual(self.pos(pid)["status"], "OPEN")

    def test_last_price_still_tracked_while_holding(self):
        pid = self.open_pos(entry=0.75)
        self.manage_at_bid(0.60)
        self.assertAlmostEqual(self.pos(pid)["last_price"], 0.60)

    def test_toggle_off_restores_routine_exits(self):
        old = pp.HOLD_TO_EXPIRY
        try:
            pp.HOLD_TO_EXPIRY = False
            pid = self.open_pos(entry=0.75)
            self.manage_at_bid(0.75 * 0.75)
            self.assertEqual(self.pos(pid)["status"], "CLOSED")
        finally:
            pp.HOLD_TO_EXPIRY = old


class TestSettlement(Base):
    def test_win_settles_at_1_fee_0_no_cooldown(self):
        pid = self.open_pos(entry=0.75, coin="ETH", size=7.5)
        self.manage_at_bid(0.95)          # spike: holds
        notes = self.settle(pid, 1.0)
        p = self.pos(pid)
        self.assertIn("settled #%d" % pid, notes)
        self.assertEqual(p["status"], "CLOSED")
        self.assertAlmostEqual(p["last_price"], 1.0)
        self.assertIn("settled -> $1.00", p["exit_reason"])
        self.assertAlmostEqual(p["pnl_usd"], (1.0 / 0.75 - 1.0) * 7.5, places=6)
        self.assertGreater(p["pnl_usd"], 0)
        self.assertEqual(self.sell_trade(pid)["fee_usd"], 0.0)
        self.assertEqual(pp.coin_loss_cooldown(self.conn, "ETH"), 0.0)

    def test_loss_settles_at_0_fee_0_triggers_1h_coin_cooldown(self):
        pid = self.open_pos(entry=0.75, coin="SOL", size=7.5)
        self.manage_at_bid(0.30)          # crash: holds
        self.assertEqual(self.pos(pid)["status"], "OPEN")
        self.settle(pid, 0.0)
        p = self.pos(pid)
        self.assertEqual(p["status"], "CLOSED")
        self.assertAlmostEqual(p["last_price"], 0.0)
        self.assertIn("settled -> $0.00", p["exit_reason"])
        self.assertAlmostEqual(p["pnl_usd"], -7.5, places=6)
        self.assertEqual(self.sell_trade(pid)["fee_usd"], 0.0)
        cd = pp.coin_loss_cooldown(self.conn, "SOL")
        self.assertGreater(cd, 3500)
        self.assertLessEqual(cd, 3600)
        self.assertEqual(pp.coin_loss_cooldown(self.conn, "BTC"), 0.0)
        # cooldown blocks the same coin on both timeframes, other coins still allowed
        self.assertEqual(self.place([self.cand(0.75, "SOL", "15m"), self.cand(0.75, "SOL", "1h", "Down")]), 0)
        self.assertEqual(self.place([self.cand(0.75, "XRP")]), 1)

    def test_not_settled_before_expiry(self):
        pid = self.open_pos(entry=0.75, end_in=300)
        pp.fetch_event_market = lambda slug: {"clobTokenIds": json.dumps(["tok1", "tok2"]),
                                              "outcomePrices": json.dumps(["1", "0"]), "closed": True}
        self.manage_at_bid(0.99)
        self.assertEqual(self.pos(pid)["status"], "OPEN")


class TestSafetyControls(Base):
    def test_manual_flat_still_closes_poly(self):
        pid = self.open_pos(entry=0.75)
        self.manage_at_bid(0.70)
        killswitch.flatten_all(self.conn, reason="GB-37 test FLAT", by="test")
        p = self.pos(pid)
        self.assertEqual(p["status"], "CLOSED")
        self.assertTrue((p["exit_reason"] or "").startswith("FLAT"))

    def test_kill_switch_still_closes_poly(self):
        pid = self.open_pos(entry=0.75)
        self.manage_at_bid(0.70)
        killswitch.trigger(self.conn, "GB-37 test kill", fetch_prices=False)
        p = self.pos(pid)
        self.assertEqual(p["status"], "CLOSED")
        self.assertTrue((p["exit_reason"] or "").startswith("KILL SWITCH"))
        self.conn.execute("UPDATE desk_state SET kill_switch=0 WHERE id=1")
        self.conn.commit()


class TestProtectionsUnchanged(unittest.TestCase):
    def test_other_constants(self):
        self.assertEqual(pp.MAX_WEIGHT_PER_TRADE, 0.0075)
        self.assertEqual(pp.MAX_OPEN_POLY, 3)
        self.assertEqual(pp.LOSS_COOLDOWN_SECONDS, 3600.0)
        self.assertEqual(pp.MIN_ELAPSED["15m"], 120.0)
        self.assertEqual(pp.MIN_T_LEFT["15m"], 120.0)
        self.assertEqual(pp.CLOB_VETO_THRESHOLD, 0.45)
        self.assertIsNotNone(pp.time_gate("15m", 60))
        self.assertIsNotNone(pp.time_gate("15m", 850))


def fake_market(coin, tf, now):
    secs = pp.TIMEFRAMES[tf]
    st = pp.window_start(now, secs)
    return {"coin": coin, "timeframe": tf, "slug": pp.slug_for(coin, tf, st),
            "question": "%s Up or Down" % coin, "condition_id": "cid", "start_ts": float(st),
            "end_ts": float(st + secs), "up_token": coin + tf + "U", "down_token": coin + tf + "D",
            "fee_rate": 0.07, "tick": 0.01, "volume": 1.0, "liquidity": 1.0, "active": True, "accepting": True}


class TestIntelBand(Base):
    def build(self, now, up_bid):
        markets = [fake_market(c, tf, now) for c in pp.COINS for tf in pp.TIMEFRAMES]
        recs = []
        for m in markets:
            ub = book([(up_bid, 900), (round(up_bid - 0.05, 2), 400)], [(round(up_bid + 0.01, 2), 200)])
            dbk = book([(round(0.99 - up_bid, 2), 300)], [(round(1.0 - up_bid, 2), 700)])
            candles = {int(x["start_ts"]): (100.0, 100.5) for x in markets}
            sp = {"px": 100.4, "candles": candles, "source": "test", "fetched": now, "sigma": 1e-4, "momentum": 0.0}
            recs.append(pp._poly_market_intel(m, ub, dbk, sp, now))
        rows = [{"coin": m["coin"], "timeframe": m["timeframe"], "status": "NO_EDGE", "reason": "no edge"}
                for m in markets]
        return {"rows": rows, "candidates": [], "fetched": 8, "missing": [], "passed": 8, "priced": 16,
                "latency_s": 0.5, "scanned_epoch": now, "_intel_ctx": {"markets": recs, "missing": []}}

    def test_snapshot_reports_72_78_band(self):
        now = time.time()
        snap = pp.build_poly_intel(self.conn, self.build(now, 0.75), None, now)
        self.assertEqual(snap["band"], [0.72, 0.78])
        b = {(r["coin"], r["tf"]): r for r in snap["markets"]}[("BTC", "15m")]
        self.assertTrue(b["in_band"])
        self.assertTrue(pp.write_poly_intel(snap))
        with open(os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"]) as f:
            self.assertEqual(json.load(f)["band"], [0.72, 0.78])

    def test_65c_is_off_band_with_dynamic_reason(self):
        now = time.time()
        snap = pp.build_poly_intel(self.conn, self.build(now, 0.65), None, now)
        self.assertEqual(snap["band"], [0.72, 0.78])
        for r in snap["markets"]:
            self.assertFalse(r["in_band"], r["coin"])
        reasons = " ".join(r.get("oracle_reason") or "" for r in snap["markets"])
        self.assertNotIn("60c-78c", reasons)
        if "outside" in reasons:
            self.assertIn("72c-78c", reasons)

    def test_dashboard_band_label_dynamic(self):
        src = open(os.path.join(SRC, "dashboard.py"), encoding="utf-8").read()
        self.assertNotIn("Band 60–78¢", src)
        self.assertNotIn("60-78¢", src)
        self.assertIn("P.band", src)

    def test_no_hardcoded_old_band_in_poly_source(self):
        src = open(os.path.join(SRC, "prediction_poly.py"), encoding="utf-8").read()
        self.assertNotIn("60c-78c", src)


class TestRiskUntouched(unittest.TestCase):
    def test_risk_sha(self):
        h = hashlib.sha256(open(os.path.join(SRC, "risk.py"), "rb").read()).hexdigest()
        self.assertEqual(h, RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
