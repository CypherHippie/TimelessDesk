"""GB-64 unit tests: Perps entry veto from live Polymarket 1H odds + dashboard alignment badge.
Offline, temp DB only. Never touches the live db.sqlite, never places or settles orders."""
import hashlib, os, sys, tempfile, time, unittest
from datetime import datetime, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb64_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")

import db  # noqa: E402
import desk  # noqa: E402
import prediction  # noqa: E402
import prediction_poly as pp  # noqa: E402
import dashboard  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def end_iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


class Base(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(TMP, "t_%s.sqlite" % self._testMethodName)
        self._prev_db = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        prediction.ensure_tables(self.conn)
        pp.ensure_tables(self.conn)
        self.conn.execute("DELETE FROM prediction_markets")
        self.conn.execute("UPDATE desk_state SET equity_usd=1300, mode='PAPER', live_max_usd=0, kill_switch=0,"
                          " market_mode='CALM', pause_until=NULL WHERE id=1")
        self.brain = desk.Brain.__new__(desk.Brain)
        self.brain.conn = self.conn
        self.brain.pending = {}
        self.patches = [
            mock.patch.object(desk.market, "hl_funding", side_effect=lambda s: 0.0),
            mock.patch.object(desk.market, "btc_trend_pct", side_effect=lambda *a, **k: {"r4_pct": 0.0}),
            mock.patch.object(desk.market, "donchian_signal_1h", side_effect=lambda *a, **k: "ABSTAIN"),
            mock.patch.object(desk.market, "range_7d_pct", side_effect=lambda *a, **k: 10.0),
            mock.patch.object(desk.market, "oi_flow_state", side_effect=lambda *a, **k: {"block_long": False}),
            mock.patch.object(desk.market, "atr_pct_1h", side_effect=lambda *a, **k: 0.01),
            mock.patch.object(desk, "btc_regime_blocks_entry", side_effect=lambda *a, **k: (False, "")),
            mock.patch.object(desk.macro_calendar, "in_macro_blackout", side_effect=lambda *a, **k: (False, None)),
            mock.patch.object(desk, "intel", None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.conn.close()
        db.DB_PATH = self._prev_db

    def mkt(self, coin, up, age=5.0, end_in=1800.0, tf="1h"):
        now = time.time()
        rank = self.conn.execute("SELECT COALESCE(MAX(rank),0)+1 FROM prediction_markets").fetchone()[0]
        self.conn.execute(
            "INSERT INTO prediction_markets (rank, scanned_at, scanned_epoch, market_id, slug, outcome, yes_price,"
            " no_price, end_date, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rank, db.ts(), now - age, coin + "-" + tf, "%s-updown-%s-%d" % (coin.lower(), tf, int(now - 600)),
             "Up", up, None if up is None else 1.0 - up, end_iso(now + end_in), "FILTERED"))

    def run_brain(self, coin, side):
        d = {"vault": {"verdict": "PASS", "reasons": [], "funding": 0.0}, "flag": {"direction": side}}
        tally = {"side": side, "p": 0.9, "long": 5 if side == "LONG" else 0, "short": 5 if side == "SHORT" else 0,
                 "active": 5, "abstain": 3, "reason": ""}
        with mock.patch.object(desk, "perps_vote_tally", return_value=tally):
            self.brain.perps(coin, d)
        return self.conn.execute("SELECT sleeve, symbol, action, reason FROM decisions ORDER BY id DESC LIMIT 1").fetchone()

    def flash_reqs(self):
        return self.conn.execute("SELECT COUNT(*) FROM queue_messages WHERE topic='flash.request' AND sleeve='PERPS'").fetchone()[0]

    def perps_pos(self, sym, side):
        self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, mode,"
            " last_price) VALUES (?, 'PERPS', ?, ?, 10, 9, 100, 'OPEN', 'PAPER', 10)", (db.ts(), sym, side))

    def poly_pos(self, coin, d, tf="1H"):
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, mode)"
            " VALUES (?, 'PREDICTION', ?, 'LONG', 0.75, 0.6, 30, 'OPEN', 'PAPER')",
            (db.ts(), "poly-%s-%s-%s" % (coin, tf, d)))
        pid = cur.lastrowid
        now = time.time()
        self.conn.execute(
            "INSERT INTO prediction_poly_positions (position_id, slug, coin, timeframe, direction, start_ts, end_ts)"
            " VALUES (?,?,?,?,?,?,?)", (pid, "x", coin, tf.lower(), d.title(), now - 60, now + 1800))
        return pid

    def state_pos(self, sym):
        st = dashboard.build_state()
        for p in st["positions"]:
            if p["sleeve"] == "PERPS" and p["symbol"] == sym:
                return p
        raise AssertionError("no open perps " + sym)


class TestEntryVeto(Base):
    def test_direct_coin_veto_eth_long(self):
        self.mkt("ETH", 0.26)  # DOWN 74%
        row = self.run_brain("ETH", "LONG")
        self.assertEqual(row["action"], "SKIP")
        self.assertEqual(row["sleeve"], "PERPS")
        self.assertIn("Poly 1H veto: ETH 1H DOWN 74% (>70%) opposes ETH LONG", row["reason"])
        self.assertEqual(self.flash_reqs(), 0)

    def test_alt_btc_proxy_veto_tao_long(self):
        self.mkt("BTC", 0.27)  # DOWN 73%
        row = self.run_brain("TAO", "LONG")
        self.assertEqual(row["action"], "SKIP")
        self.assertIn("Poly 1H veto: BTC 1H DOWN 73% (>70%, proxy) opposes TAO LONG", row["reason"])
        self.assertEqual(self.flash_reqs(), 0)

    def test_short_veto_sol_short(self):
        self.mkt("SOL", 0.75)  # UP 75%
        row = self.run_brain("SOL", "SHORT")
        self.assertEqual(row["action"], "SKIP")
        self.assertIn("Poly 1H veto: SOL 1H UP 75% (>70%) opposes SOL SHORT", row["reason"])
        self.assertEqual(self.flash_reqs(), 0)

    def test_allowed_068(self):
        self.mkt("ETH", 0.32)
        self.run_brain("ETH", "LONG")
        self.assertEqual(self.flash_reqs(), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM decisions WHERE reason LIKE '%Poly 1H veto%'").fetchone()[0], 0)

    def test_allowed_boundary_070(self):
        self.mkt("ETH", 0.30)
        self.run_brain("ETH", "LONG")
        self.assertEqual(self.flash_reqs(), 1)

    def test_allowed_aligned(self):
        self.mkt("XRP", 0.78)
        self.run_brain("XRP", "LONG")
        self.assertEqual(self.flash_reqs(), 1)

    def test_short_allowed_when_down(self):
        self.mkt("BTC", 0.20)
        self.run_brain("DOGE", "SHORT")
        self.assertEqual(self.flash_reqs(), 1)

    def test_fail_open_missing(self):
        self.run_brain("ETH", "LONG")
        self.assertEqual(self.flash_reqs(), 1)

    def test_fail_open_stale(self):
        self.mkt("ETH", 0.10, age=181.0)
        self.run_brain("ETH", "LONG")
        self.assertEqual(self.flash_reqs(), 1)
        self.assertEqual(desk.poly_1h_odds(self.conn, "ETH")["reason"], "stale")

    def test_fail_open_expired(self):
        self.mkt("ETH", 0.10, end_in=-5.0)
        self.run_brain("ETH", "LONG")
        self.assertEqual(self.flash_reqs(), 1)
        self.assertEqual(desk.poly_1h_odds(self.conn, "ETH")["reason"], "expired")

    def test_fail_open_on_db_error(self):
        self.mkt("ETH", 0.10)
        with mock.patch.object(desk, "poly_1h_odds", side_effect=RuntimeError("boom")):
            self.run_brain("ETH", "LONG")
        self.assertEqual(self.flash_reqs(), 1)

    def test_only_1h_market_used(self):
        self.mkt("ETH", 0.05, tf="15m")
        self.mkt("ETH", 0.60)
        self.run_brain("ETH", "LONG")
        self.assertEqual(self.flash_reqs(), 1)

    def test_threshold_constant(self):
        self.assertAlmostEqual(desk.PERPS_POLY_1H_VETO_PROB, 0.70)

    def test_polymarket_code_untouched(self):
        src = open(os.path.join(SRC, "prediction_poly.py"), "rb").read()
        self.assertEqual(hashlib.sha256(src).hexdigest(),
                         "36e6edd9a36282d4d6fa88a1aecde67550a6fbe4d5dcb2f09352c3b5c76befda")
        self.assertNotIn("perps_poly_1h_veto", src.decode("utf-8"))


class TestDashboardAlignment(Base):
    def test_conflict_direct(self):
        self.perps_pos("BTC", "SHORT")
        self.mkt("BTC", 0.955)
        a = self.state_pos("BTC")["poly_alignment"]
        self.assertEqual(a["status"], "CONFLICT")
        self.assertEqual(a["ref_coin"], "BTC")
        self.assertFalse(a["is_proxy"])
        self.assertAlmostEqual(a["opposing_prob"], 0.955)
        self.assertEqual(a["label"], "POLY 1H CONFLICT · BTC 96% UP")

    def test_aligned_proxy(self):
        self.perps_pos("TAO", "LONG")
        self.mkt("BTC", 0.955)
        a = self.state_pos("TAO")["poly_alignment"]
        self.assertEqual(a["status"], "ALIGNED")
        self.assertTrue(a["is_proxy"])
        self.assertEqual(a["ref_coin"], "BTC")
        self.assertIn("ALIGNED", a["label"])
        self.assertIn("proxy", a["label"])

    def test_neutral(self):
        self.perps_pos("ETH", "LONG")
        self.mkt("ETH", 0.54)
        a = self.state_pos("ETH")["poly_alignment"]
        self.assertEqual(a["status"], "NEUTRAL")
        self.assertEqual(a["label"], "POLY 1H NEUTRAL · ETH 54% UP")

    def test_unavailable_stale_and_missing(self):
        self.perps_pos("SOL", "LONG")
        self.mkt("SOL", 0.9, age=400)
        self.assertEqual(self.state_pos("SOL")["poly_alignment"]["status"], "UNAVAILABLE")
        self.perps_pos("XRP", "LONG")
        self.assertEqual(self.state_pos("XRP")["poly_alignment"]["status"], "UNAVAILABLE")

    def test_same_coin_opposing_poly_forces_conflict(self):
        self.perps_pos("ETH", "LONG")
        self.mkt("ETH", 0.80)  # aligned odds
        self.poly_pos("ETH", "DOWN", "15M")
        a = self.state_pos("ETH")["poly_alignment"]
        self.assertEqual(a["status"], "CONFLICT")
        self.assertTrue(a["opposing_open_poly"])
        self.assertEqual(a["opposing_open_poly_symbol"], "poly-ETH-15M-DOWN")

    def test_same_direction_poly_does_not_conflict(self):
        self.perps_pos("ETH", "LONG")
        self.mkt("ETH", 0.80)
        self.poly_pos("ETH", "UP")
        a = self.state_pos("ETH")["poly_alignment"]
        self.assertEqual(a["status"], "ALIGNED")
        self.assertFalse(a["opposing_open_poly"])

    def test_poly_positions_have_no_alignment(self):
        self.poly_pos("ETH", "UP")
        st = dashboard.build_state()
        for p in st["positions"]:
            if p["sleeve"] == "PREDICTION":
                self.assertNotIn("poly_alignment", p)

    def test_lookup_matches_desk(self):
        self.mkt("BTC", 0.61)
        for s in ("BTC", "TAO", "DOGE"):
            a, b = desk.poly_1h_odds(self.conn, s), dashboard.gb64_poly_1h_odds(self.conn, s)
            for k in ("available", "ref_coin", "is_proxy", "up_prob", "down_prob", "reason"):
                self.assertEqual(a[k], b[k], (s, k))

    def test_html_badge_and_settle_buttons(self):
        html = dashboard.PAGE if hasattr(dashboard, "PAGE") else open(os.path.join(SRC, "dashboard.py"), encoding="utf-8").read()
        self.assertIn("function pa64Badge(p)", html)
        self.assertIn("pa64Badge(p)", html)
        self.assertIn("pa64-conflict", html)
        self.assertIn("pa64-aligned", html)
        self.assertEqual(html.count("settleCtl(p,j)"), 2)  # definition + call inside hudCard (Perps and Poly cards)
        self.assertIn("stl63Poly", html)
        self.assertIn("CONFIRM?", html)

    def test_risk_unchanged(self):
        self.assertEqual(hashlib.sha256(open(os.path.join(SRC, "risk.py"), "rb").read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main()
