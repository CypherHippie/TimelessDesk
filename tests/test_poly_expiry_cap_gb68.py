"""GB-68 unit tests: Polymarket same-expiry / same-direction anti-stacking cap.
Offline (no network), temp DB. Only prediction_poly.place_maker_orders is exercised."""
import hashlib, os, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb68_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
os.environ.pop("POLY_MAX_PER_EXPIRY_DIRECTION", None)
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction_poly as pp  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"
END_A = 1798300800.0
END_B = END_A + 900.0


def cand(coin, direction, end_ts, edge, tf="15m", maker=0.75):
    slug = "%s-updown-%s-%d" % (coin.lower(), tf, int(end_ts) - pp.TIMEFRAMES[tf])
    return {"coin": coin, "timeframe": tf, "slug": slug, "question": "%s Up or Down %s" % (coin, tf),
            "condition_id": "cond-" + slug, "start_ts": end_ts - pp.TIMEFRAMES[tf], "end_ts": end_ts,
            "s_open": 100.0, "s_now": 100.5, "outcome": direction, "token_id": "tok-" + slug + direction,
            "best_bid": maker - 0.01, "best_ask": maker + 0.01, "maker_px": maker, "p_est": 0.85,
            "edge": edge + 0.01, "stressed_edge": edge, "weight": 0.0075, "fee_rate": 0.07, "tick": 0.01}


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        for t in ("prediction_poly_orders", "prediction_poly_positions"):
            self.conn.execute("DELETE FROM " + t)
        self.conn.execute("DELETE FROM positions WHERE sleeve='PREDICTION'")
        self.conn.execute("DELETE FROM decisions WHERE sleeve='PREDICTION'")
        self.conn.execute("UPDATE desk_state SET equity_usd=1000, kill_switch=0 WHERE id=1")
        self.conn.commit()
        pp._skip_logged.clear()
        pp._LAST_CLOB.clear()
        self.saved = (pp.intel_gate, pp.clob_gate, pp.fundamentals, pp.MAX_PER_EXPIRY_DIRECTION)
        pp.intel_gate = lambda coin, d: (None, "")
        pp.clob_gate = lambda c, now=None: (None, "")
        pp.fundamentals = None
        pp.MAX_PER_EXPIRY_DIRECTION = 1

    def tearDown(self):
        pp.intel_gate, pp.clob_gate, pp.fundamentals, pp.MAX_PER_EXPIRY_DIRECTION = self.saved
        self.conn.close()

    def place(self, cands):
        return pp.place_maker_orders(self.conn, {"candidates": list(cands)}, None)

    def orders(self):
        return self.conn.execute("SELECT * FROM prediction_poly_orders ORDER BY id").fetchall()

    def skips(self):
        return self.conn.execute("SELECT * FROM decisions WHERE sleeve='PREDICTION' AND action='SKIP'"
                                 " AND reason LIKE 'Polymarket same-expiry cap%' ORDER BY id").fetchall()

    def add_open_position(self, coin, direction, end_ts, tf="15m"):
        sym = pp.pos_symbol(coin, tf, direction)
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
            " pnl_usd, entry_mint_sig) VALUES (?,?,?,'LONG',0.75,0.6,7.5,'OPEN',0,?)",
            (db.ts(), pp.SLEEVE, sym, "cond-open-" + sym))
        pid = cur.lastrowid
        self.conn.execute(
            "INSERT INTO prediction_poly_positions (position_id, slug, coin, timeframe, direction, token_id,"
            " condition_id, start_ts, end_ts, s_open, s_entry, p_est, fee_rate, tp_price, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "open-" + sym, coin, tf, direction, "tok", "cond-open-" + sym, end_ts - 900, end_ts,
             100.0, 100.0, 0.85, 0.07, 0.95, db.ts()))
        self.conn.commit()
        return pid

    def add_pending(self, coin, direction, end_ts, tf="15m"):
        slug = "pend-%s-%s-%s" % (coin, tf, direction)
        self.conn.execute(
            "INSERT INTO prediction_poly_orders (created_at, created_epoch, slug, coin, timeframe, direction,"
            " condition_id, start_ts, end_ts, limit_px, size_usd, status) VALUES (?,?,?,?,?,?,?,?,?,?,?, 'PENDING')",
            (db.ts(), time.time(), slug, coin, tf, direction, "cond-" + slug, end_ts - 900, end_ts, 0.75, 7.5))
        self.conn.commit()


class TestCap(Base):
    def test_default_constant_is_one(self):
        self.assertEqual(self.saved[3], 1)

    def test_two_same_direction_same_end_one_scan_keeps_higher_edge(self):
        # lower edge listed first on purpose: best edge must still be evaluated first
        low = cand("SOL", "Up", END_A, 0.06)
        high = cand("BTC", "Up", END_A, 0.09)
        placed, _ = self.place([low, high])
        self.assertEqual(placed, 1)
        o = self.orders()
        self.assertEqual(len(o), 1)
        self.assertEqual(o[0]["coin"], "BTC")
        sk = self.skips()
        self.assertEqual(len(sk), 1)
        self.assertEqual(sk[0]["symbol"], "poly-SOL-15M-UP")
        self.assertIn("already 1 UP bet for window ending", sk[0]["reason"])

    def test_three_same_direction_only_best_taken(self):
        placed, _ = self.place([cand("XRP", "Down", END_A, 0.05), cand("ETH", "Down", END_A, 0.08),
                                cand("SOL", "Down", END_A, 0.07)])
        self.assertEqual(placed, 1)
        self.assertEqual([r["coin"] for r in self.orders()], ["ETH"])
        self.assertEqual(len(self.skips()), 2)

    def test_open_position_blocks_same_direction_same_end(self):
        self.add_open_position("BTC", "Up", END_A)
        placed, _ = self.place([cand("SOL", "Up", END_A, 0.08)])
        self.assertEqual(placed, 0)
        self.assertEqual(len(self.orders()), 0)
        sk = self.skips()
        self.assertEqual(len(sk), 1)
        self.assertIn("already 1 UP bet", sk[0]["reason"])

    def test_pending_order_blocks_same_direction_same_end(self):
        self.add_pending("ETH", "Down", END_A)
        placed, _ = self.place([cand("XRP", "Down", END_A, 0.08)])
        self.assertEqual(placed, 0)
        self.assertEqual(len(self.orders()), 1)  # only the pre-existing pending order
        sk = self.skips()
        self.assertEqual(len(sk), 1)
        self.assertIn("already 1 DOWN bet", sk[0]["reason"])

    def test_expired_order_does_not_block(self):
        self.add_pending("ETH", "Down", END_A)
        self.conn.execute("UPDATE prediction_poly_orders SET status='EXPIRED'")
        self.conn.commit()
        placed, _ = self.place([cand("XRP", "Down", END_A, 0.08)])
        self.assertEqual(placed, 1)
        self.assertEqual(len(self.skips()), 0)

    def test_closed_position_does_not_block(self):
        pid = self.add_open_position("BTC", "Up", END_A)
        self.conn.execute("UPDATE positions SET status='CLOSED', closed_at=? WHERE id=?",
                          ("2020-01-01 00:00:00", pid))
        self.conn.commit()
        placed, _ = self.place([cand("SOL", "Up", END_A, 0.08)])
        self.assertEqual(placed, 1)

    def test_opposite_direction_same_end_allowed(self):
        self.add_open_position("BTC", "Up", END_A)
        placed, _ = self.place([cand("SOL", "Down", END_A, 0.08)])
        self.assertEqual(placed, 1)
        self.assertEqual(len(self.skips()), 0)

    def test_opposite_directions_same_scan_allowed(self):
        placed, _ = self.place([cand("BTC", "Up", END_A, 0.09), cand("SOL", "Down", END_A, 0.08)])
        self.assertEqual(placed, 2)
        self.assertEqual(len(self.skips()), 0)

    def test_same_direction_different_end_allowed(self):
        self.add_open_position("BTC", "Up", END_A)
        placed, _ = self.place([cand("SOL", "Up", END_B, 0.08)])
        self.assertEqual(placed, 1)
        self.assertEqual(len(self.skips()), 0)

    def test_same_direction_different_end_same_scan_allowed(self):
        placed, _ = self.place([cand("BTC", "Up", END_A, 0.09), cand("BTC", "Up", END_B, 0.08, tf="1h")])
        self.assertEqual(placed, 2)

    def test_fractional_end_ts_matches_integer(self):
        self.add_open_position("BTC", "Up", END_A + 0.4)
        placed, _ = self.place([cand("SOL", "Up", END_A, 0.08)])
        self.assertEqual(placed, 0)

    def test_blocked_higher_edge_does_not_use_slot(self):
        # highest-edge candidate fails the price band -> next same-direction candidate may still be taken
        bad = cand("BTC", "Up", END_A, 0.10, maker=0.85)
        ok = cand("SOL", "Up", END_A, 0.07)
        placed, _ = self.place([bad, ok])
        self.assertEqual(placed, 1)
        self.assertEqual([r["coin"] for r in self.orders()], ["SOL"])

    def test_zero_disables_cap(self):
        pp.MAX_PER_EXPIRY_DIRECTION = 0
        self.add_open_position("BTC", "Up", END_A)
        placed, _ = self.place([cand("SOL", "Up", END_A, 0.08), cand("ETH", "Up", END_A, 0.07)])
        self.assertEqual(placed, 2)
        self.assertEqual(len(self.skips()), 0)

    def test_env_zero_parsed(self):
        self.assertEqual(int(os.environ.get("POLY_MAX_PER_EXPIRY_DIRECTION", "1")), 1)
        src = open(os.path.join(SRC, "prediction_poly.py"), encoding="utf-8").read()
        self.assertIn('MAX_PER_EXPIRY_DIRECTION = int(os.environ.get("POLY_MAX_PER_EXPIRY_DIRECTION", "1"))', src)

    def test_shadow_log_untouched(self):
        src = open(os.path.join(SRC, "prediction_poly.py"), encoding="utf-8").read()
        start = src.index("def shadow_4h_log")
        end = src.index("\ndef ", start + 10)
        self.assertNotIn("MAX_PER_EXPIRY_DIRECTION", src[start:end])
        self.assertNotIn("expiry_direction_counts", src[start:end])

    def test_risk_unchanged(self):
        h = hashlib.sha256(open(os.path.join(SRC, "risk.py"), "rb").read()).hexdigest()
        self.assertEqual(h, RISK_SHA)


if __name__ == "__main__":
    unittest.main()
