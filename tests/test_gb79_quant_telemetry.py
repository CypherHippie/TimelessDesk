"""GB-79 tests: measurement-only quant telemetry (markouts, Spearman IC, Perps alpha vs BTC beta)."""
import os
import sqlite3
import sys
import tempfile
import time
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import quant_telemetry as Q  # noqa: E402
import scorecard  # noqa: E402


def mk():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE positions (id INTEGER PRIMARY KEY AUTOINCREMENT, opened_at TEXT, closed_at TEXT, sleeve TEXT,
        symbol TEXT, side TEXT, entry_price REAL, size_usd REAL, status TEXT, pnl_usd REAL, mint TEXT,
        filled_at TEXT, last_price REAL);
    CREATE TABLE desk_state (id INTEGER PRIMARY KEY, equity_usd REAL, mode TEXT, live_max_usd REAL);
    INSERT INTO desk_state VALUES (1, 1551.88, 'PAPER', 0);
    CREATE TABLE excluded_bug_positions (position_id INTEGER PRIMARY KEY, category TEXT, reason TEXT, pnl_usd REAL, excluded_at TEXT);
    CREATE TABLE prediction_poly_positions (position_id INTEGER PRIMARY KEY, slug TEXT, coin TEXT, timeframe TEXT,
        direction TEXT, token_id TEXT, end_ts REAL);
    CREATE TABLE prediction_poly_orders (id INTEGER PRIMARY KEY, created_at TEXT, direction TEXT, edge REAL,
        stressed_edge REAL, status TEXT, note TEXT);
    CREATE TABLE decisions (id INTEGER PRIMARY KEY, created_at TEXT, sleeve TEXT, symbol TEXT, action TEXT, reason TEXT);
    """)
    return c


def snap(c):
    return ([tuple(r) for r in c.execute("SELECT * FROM positions ORDER BY id")],
            [tuple(r) for r in c.execute("SELECT * FROM desk_state")])


class Schema(unittest.TestCase):
    def test_columns(self):
        c = mk()
        Q.ensure_table(c)
        cols = [r[1] for r in c.execute("PRAGMA table_info(fill_markouts)")]
        for col in ["id", "position_id", "sleeve", "symbol", "coin", "timeframe", "side", "fill_price", "fill_epoch",
                    "fill_time_cst", "hour_cst", "band", "token_id", "status"]:
            self.assertIn(col, cols)
        for tag in ("10s", "60s", "300s"):
            for p in ("mid_", "markout_%s_bps", "markout_%s_cents", "captured_%s_at"):
                self.assertIn(p % tag if "%s" in p else p + tag, cols)


class Recording(unittest.TestCase):
    def test_records_and_is_idempotent_and_read_only_on_trades(self):
        c = mk()
        c.execute("INSERT INTO positions (id, opened_at, sleeve, symbol, side, entry_price, size_usd, status, filled_at)"
                  " VALUES (1, 'x', 'PERPS', 'SOL', 'LONG', 60.0, 500, 'OPEN', 'x')")
        c.execute("INSERT INTO positions (id, opened_at, sleeve, symbol, side, entry_price, size_usd, status, filled_at, mint)"
                  " VALUES (2, 'x', 'PERPS', 'ETH', 'SHORT', 1500.0, 500, 'OPEN', 'x', NULL)")
        c.execute("INSERT INTO positions (id, opened_at, sleeve, symbol, side, entry_price, size_usd, status, filled_at, mint)"
                  " VALUES (3, 'x', 'PREDICTION', 'poly-BTC-15M-DOWN', 'LONG', 0.75, 11, 'OPEN', 'x', 'tok3')")
        c.execute("INSERT INTO prediction_poly_positions VALUES (3, 's', 'BTC', '15m', 'Down', 'tok3', 9e9)")
        c.execute("INSERT INTO positions (id, opened_at, sleeve, symbol, side, entry_price, size_usd, status, filled_at, mint)"
                  " VALUES (4, 'x', 'PREDICTION', 'poly-ETH-1H-UP', 'LONG', 0.78, 11, 'OPEN', 'x', 'tok4')")
        before = snap(c)
        t0 = 1_800_000_000.0
        self.assertTrue(Q.record_fill_markout(c, 1, fill_epoch=t0))
        self.assertTrue(Q.record_fill_markout(c, 2, fill_epoch=t0))
        self.assertTrue(Q.record_fill_markout(c, 3, fill_epoch=t0))
        self.assertTrue(Q.record_fill_markout(c, 4, fill_epoch=t0))
        Q.record_fill_markout(c, 1, fill_epoch=t0 + 5)  # duplicate ignored
        rows = {r["position_id"]: dict(r) for r in c.execute("SELECT * FROM fill_markouts")}
        self.assertEqual(len(rows), 4)
        self.assertEqual((rows[1]["sleeve"], rows[1]["side"], rows[1]["timeframe"], rows[1]["band"]), ("PERPS", "LONG", "PERP", "PERP"))
        self.assertEqual(rows[2]["side"], "SHORT")
        self.assertEqual((rows[3]["sleeve"], rows[3]["side"], rows[3]["coin"], rows[3]["timeframe"], rows[3]["band"], rows[3]["token_id"]),
                         ("PREDICTION", "DOWN", "BTC", "15m", "73-77c", "tok3"))
        self.assertEqual((rows[4]["side"], rows[4]["band"], rows[4]["timeframe"]), ("UP", "78c", "1h"))
        self.assertEqual(rows[1]["status"], "PENDING")
        self.assertTrue(rows[1]["fill_time_cst"].endswith("UTC-6"))
        self.assertEqual(snap(c), before)

    def test_never_raises(self):
        c = sqlite3.connect(":memory:")  # no positions table at all
        self.assertFalse(Q.record_fill_markout(c, None))
        Q.record_fill_markout(c, 5, sleeve="PERPS", symbol="BTC", side="LONG", fill_price=1.0)


class Capture(unittest.TestCase):
    def setUp(self):
        self.c = mk()
        c = self.c
        for pid, sym, side, px in ((1, "SOL", "LONG", 100.0), (2, "ETH", "SHORT", 100.0)):
            c.execute("INSERT INTO positions (id, sleeve, symbol, side, entry_price, size_usd, status, last_price)"
                      " VALUES (?, 'PERPS', ?, ?, ?, 500, 'OPEN', ?)", (pid, sym, side, px, px))
        c.execute("INSERT INTO positions (id, sleeve, symbol, side, entry_price, size_usd, status, mint, last_price)"
                  " VALUES (3, 'PREDICTION', 'poly-BTC-15M-UP', 'LONG', 0.75, 11, 'OPEN', 'tok', 0.75)")
        c.execute("INSERT INTO positions (id, sleeve, symbol, side, entry_price, size_usd, status, mint, last_price)"
                  " VALUES (4, 'PREDICTION', 'poly-SOL-1H-DOWN', 'LONG', 0.74, 11, 'OPEN', 'tok4', 0.74)")
        self.t0 = 1_800_000_000.0
        for pid in (1, 2, 3, 4):
            Q.record_fill_markout(c, pid, fill_epoch=self.t0)
        self.mids = {1: 101.0, 2: 101.0, 3: 0.73, 4: 0.76}

    def pf(self, row):
        return self.mids[row["position_id"]]

    def row(self, pid):
        return dict(self.c.execute("SELECT * FROM fill_markouts WHERE position_id=?", (pid,)).fetchone())

    def test_horizons_and_signs(self):
        before = snap(self.c)
        Q.capture_due_markouts(self.c, now=self.t0 + 5, price_fn=self.pf)
        self.assertIsNone(self.row(1)["mid_10s"])
        Q.capture_due_markouts(self.c, now=self.t0 + 10, price_fn=self.pf)
        r = self.row(1)
        self.assertAlmostEqual(r["markout_10s_bps"], 100.0, places=3)   # LONG, mid up -> favourable
        self.assertIsNone(r["mid_60s"])
        self.assertAlmostEqual(self.row(2)["markout_10s_bps"], -100.0, places=3)  # SHORT, mid up -> picked off
        r3 = self.row(3)
        self.assertAlmostEqual(r3["markout_10s_cents"], -2.0, places=6)  # poly bought token mid fell 2c
        self.assertAlmostEqual(r3["markout_10s_bps"], (0.73 - 0.75) / 0.75 * 10000, places=3)
        self.assertAlmostEqual(self.row(4)["markout_10s_cents"], 2.0, places=6)
        self.assertEqual(r["status"], "PENDING")
        Q.capture_due_markouts(self.c, now=self.t0 + 61, price_fn=self.pf)
        self.assertIsNotNone(self.row(1)["mid_60s"])
        self.assertEqual(self.row(1)["status"], "PENDING")
        Q.capture_due_markouts(self.c, now=self.t0 + 300, price_fn=self.pf)
        for pid in (1, 2, 3, 4):
            self.assertEqual(self.row(pid)["status"], "DONE")
            self.assertIsNotNone(self.row(pid)["captured_300s_at"])
        self.assertEqual(snap(self.c), before)

    def test_closed_before_horizon_finishes_without_stale_price(self):
        self.c.execute("UPDATE positions SET status='CLOSED', closed_at=? WHERE id=1", (Q._cst_str(self.t0 + 30),))
        Q.capture_due_markouts(self.c, now=self.t0 + 11, price_fn=self.pf)
        Q.capture_due_markouts(self.c, now=self.t0 + 301, price_fn=self.pf)
        r = self.row(1)
        self.assertIsNotNone(r["mid_10s"])
        self.assertIsNone(r["mid_60s"])
        self.assertIsNone(r["mid_300s"])
        self.assertEqual(r["status"], "DONE")

    def test_missing_price_retries_then_gives_up(self):
        Q.capture_due_markouts(self.c, now=self.t0 + 12, price_fn=lambda row: None)
        self.assertEqual(self.row(1)["status"], "PENDING")
        Q.capture_due_markouts(self.c, now=self.t0 + 3601, price_fn=lambda row: None)
        self.assertEqual(self.row(1)["status"], "DONE")


class Spearman(unittest.TestCase):
    def test_positive(self):
        r = Q.spearman([1, 2, 3, 4, 5, 6], [2, 4, 5, 8, 9, 12])
        self.assertEqual(r["ic"], 1.0)
        self.assertEqual(r["n"], 6)

    def test_negative(self):
        self.assertEqual(Q.spearman([1, 2, 3, 4, 5], [5, 4, 3, 2, 1])["ic"], -1.0)

    def test_ties_average_ranks(self):
        self.assertEqual(Q._avg_ranks([10, 20, 20, 30]), [1.0, 2.5, 2.5, 4.0])
        r = Q.spearman([1, 2, 2, 3, 4, 5], [1, 2, 3, 2, 5, 4])
        # ranks x: 1, 2.5, 2.5, 4, 5, 6 ; y: 1, 2.5, 4, 2.5, 6, 5 -> pearson
        rx = [1.0, 2.5, 2.5, 4.0, 5.0, 6.0]
        ry = [1.0, 2.5, 4.0, 2.5, 6.0, 5.0]
        self.assertAlmostEqual(r["ic"], round(Q._pearson(rx, ry), 4))

    def test_insufficient_and_zero_variance(self):
        r = Q.spearman([1, 2, 3], [1, 2, 3])
        self.assertIsNone(r["ic"])
        self.assertEqual(r["n"], 3)
        r = Q.spearman([1, 1, 1, 1, 1], [1, 2, 3, 4, 5])
        self.assertIsNone(r["ic"])
        self.assertIn("zero variance", r["note"])

    def test_none_pairs_skipped(self):
        r = Q.spearman([1, 2, None, 3, 4, 5], [1, 2, 3, 3, 4, 5])
        self.assertEqual(r["n"], 5)


class AlphaBeta(unittest.TestCase):
    def _setup(self, btc_moves, noise=None):
        c = mk()
        base = Q.parse_cst("2026-12-24 00:00:00 UTC-6")
        # hourly candles: price path defined by cumulative moves per hour
        candles = []
        px = 100.0
        for h in range(0, 60):
            o = px
            px = px * (1 + btc_moves(h))
            candles.append((int((base + h * 3600) * 1000), o, px))
        return c, candles, base

    def test_exact_alpha_beta(self):
        # BTC hourly return alternating; each trade spans exactly one hour boundary-aligned window
        moves = lambda h: 0.01 if h % 2 == 0 else -0.005  # noqa: E731
        c, candles, base = self._setup(moves)
        alpha, beta = 0.002, 1.5
        for i in range(10):
            h = i
            t_open = base + h * 3600
            t_close = base + (h + 1) * 3600
            rb = moves(h)
            rt = alpha + beta * rb
            size = 100.0
            c.execute("INSERT INTO positions (id, sleeve, symbol, side, entry_price, size_usd, status, pnl_usd, opened_at, filled_at, closed_at)"
                      " VALUES (?, 'PERPS', 'ETH', 'LONG', 1, ?, 'CLOSED', ?, ?, ?, ?)",
                      (i + 1, size, rt * size, Q._cst_str(t_open), Q._cst_str(t_open), Q._cst_str(t_close)))
        # excluded trade must be ignored
        c.execute("INSERT INTO positions (id, sleeve, symbol, side, entry_price, size_usd, status, pnl_usd, opened_at, filled_at, closed_at)"
                  " VALUES (99, 'PERPS', 'ETH', 'LONG', 1, 100, 'CLOSED', -50, ?, ?, ?)",
                  (Q._cst_str(base), Q._cst_str(base), Q._cst_str(base + 3600)))
        c.execute("INSERT INTO excluded_bug_positions VALUES (99, 'X', 'x', -50, 'x')")
        before = snap(c)
        out = Q.perps_alpha_beta(c, candles=candles)
        self.assertEqual(out["n"], 10)
        self.assertAlmostEqual(out["beta_to_btc"], beta, places=3)
        self.assertAlmostEqual(out["alpha_per_trade_pct"], alpha * 100, places=3)
        self.assertAlmostEqual(out["r_squared"], 1.0, places=3)
        total = sum(r[0] for r in c.execute("SELECT pnl_usd FROM positions WHERE id != 99"))
        self.assertAlmostEqual(out["total_perps_pnl_usd"], total, places=3)
        self.assertAlmostEqual(out["alpha_pnl_usd"] + out["btc_beta_pnl_usd"], out["total_perps_pnl_usd"], places=3)
        self.assertEqual(snap(c), before)

    def test_zero_variance_guard(self):
        c, candles, base = self._setup(lambda h: 0.0)
        for i in range(5):
            t_open = base + i * 3600
            c.execute("INSERT INTO positions (id, sleeve, symbol, side, entry_price, size_usd, status, pnl_usd, opened_at, filled_at, closed_at)"
                      " VALUES (?, 'PERPS', 'ETH', 'LONG', 1, 100, 'CLOSED', 1, ?, ?, ?)",
                      (i + 1, Q._cst_str(t_open), Q._cst_str(t_open), Q._cst_str(t_open + 1800)))
        out = Q.perps_alpha_beta(c, candles=candles)
        self.assertIsNone(out["beta_to_btc"])
        self.assertIsNone(out["alpha_per_trade_pct"])

    def test_no_cache(self):
        c = mk()
        out = Q.perps_alpha_beta(c, cache_path=os.path.join(tempfile.gettempdir(), "no_such_btc_cache_gb79.json"))
        self.assertIsNone(out["beta_to_btc"])


class Metrics(unittest.TestCase):
    def test_compute_all_views_block_and_ic(self):
        c = mk()
        c.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, sleeve TEXT, symbol TEXT, position_id INTEGER, fee_usd REAL, created_at TEXT)")
        for i in range(6):
            pid = 10 + i
            sym = "poly-BTC-15M-UP"
            c.execute("INSERT INTO positions (id, sleeve, symbol, side, entry_price, size_usd, status, pnl_usd, opened_at, closed_at)"
                      " VALUES (?, 'PREDICTION', ?, 'LONG', 0.75, 10, 'CLOSED', ?, 'a', 'b')", (pid, sym, float(i - 2)))
            c.execute("INSERT INTO prediction_poly_orders (created_at, direction, edge, stressed_edge, status, note)"
                      " VALUES (?, 'Up', ?, ?, 'FILLED', ?)", ("2026-12-26 10:00:0%d UTC-6" % i, 0.05 + i * 0.01, 0.04 + i * 0.01,
                                                               "filled -> position #%d" % pid))
        before = snap(c)
        m = Q.compute_quant_metrics(c)
        self.assertTrue(m["measurement_only"])
        self.assertEqual(m["information_coefficient"]["poly_edge"]["n"], 6)
        self.assertEqual(m["information_coefficient"]["poly_edge"]["ic"], 1.0)
        self.assertEqual(m["fill_markouts"]["total"], 0)
        self.assertEqual(snap(c), before)
        # read-only connection must not fail (dashboard opens db mode=ro)
        path = os.path.join(tempfile.mkdtemp(), "ro.sqlite")
        d = sqlite3.connect(path)
        d.executescript("\n".join(c.iterdump()))
        d.close()
        ro = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
        ro.row_factory = sqlite3.Row
        m2 = Q.compute_quant_metrics(ro)
        self.assertNotIn("error", m2["information_coefficient"])
        ro.close()


if __name__ == "__main__":
    unittest.main()
