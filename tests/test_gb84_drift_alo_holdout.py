"""GB-84 tests: CUSUM_Mild drift throttle, Alo fill-rate / missed-breakout telemetry,
SHA-256 trial dedup + one-look sealed 30% holdout in backtest_gate."""
import hashlib
import os
import sqlite3
import sys
import tempfile
import time
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import drift_guard as DG  # noqa: E402
import quant_telemetry as Q  # noqa: E402
import backtest_gate as bg  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def mk():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE positions (id INTEGER PRIMARY KEY AUTOINCREMENT, opened_at TEXT, closed_at TEXT, sleeve TEXT,
        symbol TEXT, side TEXT, entry_price REAL, size_usd REAL, status TEXT, pnl_usd REAL, mint TEXT,
        filled_at TEXT, last_price REAL);
    CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, kind TEXT, detail TEXT);
    CREATE TABLE excluded_bug_positions (position_id INTEGER PRIMARY KEY, category TEXT, reason TEXT, pnl_usd REAL, excluded_at TEXT);
    """)
    return c


def add_closed(c, ret, sleeve="PERPS", size=500.0, excluded=False, status="CLOSED", pid=None):
    n = c.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    ts = "2026-12-%02d %02d:00:00 UTC-6" % (1 + n // 24, n % 24)
    cur = c.execute("INSERT INTO positions (opened_at, closed_at, sleeve, symbol, side, entry_price, size_usd, status, pnl_usd)"
                    " VALUES (?,?,?,?,?,?,?,?,?)", (ts, ts, sleeve, "SOL", "LONG", 60.0, size, status, ret * size))
    pid = cur.lastrowid
    if excluded:
        c.execute("INSERT INTO excluded_bug_positions (position_id) VALUES (?)", (pid,))
    return pid


def events(c):
    return [r[0] for r in c.execute("SELECT detail FROM events WHERE kind='DRIFT_THROTTLE' ORDER BY id")]


class DriftCore(unittest.TestCase):
    def test_cusum_mild_params(self):
        g = DG.new_guard()
        self.assertEqual((g.h_warn, g.h_severe, g.warn_mult, g.severe_mult, g.slack_k), (3.5, 6.5, 0.5, 0.25, 0.2))

    def test_transitions_and_recovery(self):
        g = DG.new_guard()
        for _ in range(15):
            g.update(0.004)
        self.assertEqual(g.current_multiplier(), 1.0)
        seen = []
        for _ in range(25):
            g.update(-0.015)
            m = g.current_multiplier()
            if not seen or seen[-1] != m:
                seen.append(m)
        self.assertEqual(seen, [1.0, 0.5, 0.25])
        for _ in range(15):
            g.update(0.02)
        self.assertEqual(g.state, "NORMAL")
        self.assertEqual(g.current_multiplier(), 1.0)

    def test_clamp(self):
        self.assertEqual(DG.clamp_multiplier(1.5), 1.0)
        self.assertEqual(DG.clamp_multiplier(0.0), 0.25)
        self.assertEqual(DG.clamp_multiplier(0.5), 0.5)
        self.assertEqual(DG.clamp_multiplier(None), 1.0)
        self.assertEqual(DG.clamp_multiplier(float("nan")), 1.0)
        self.assertEqual(DG.clamp_multiplier("x"), 1.0)


class DriftPersistence(unittest.TestCase):
    def test_empty_db_starts_normal(self):
        c = mk()
        st = DG.sync(c)
        self.assertTrue(st["ok"])
        self.assertEqual(st["multiplier"], 1.0)
        self.assertEqual(DG.sizing_multiplier(c), 1.0)
        self.assertIsNotNone(c.execute("SELECT 1 FROM sqlite_master WHERE name='drift_guard_state'").fetchone())

    def test_db_transitions_logged_and_idempotent(self):
        c = mk()
        for _ in range(15):
            add_closed(c, 0.004)
        self.assertEqual(DG.sizing_multiplier(c), 1.0)
        mults = []
        for _ in range(25):
            add_closed(c, -0.015)
            mults.append(DG.sizing_multiplier(c))
        self.assertIn(0.5, mults)
        self.assertEqual(mults[-1], 0.25)
        ev = events(c)
        self.assertTrue(any("1.00x -> 0.50x" in e for e in ev), ev)
        self.assertTrue(any("0.50x -> 0.25x" in e for e in ev), ev)
        n_before = DG.sync(c)["n_trades"]
        DG.sync(c)
        self.assertEqual(DG.sync(c)["n_trades"], n_before)
        self.assertEqual(n_before, 40)
        for _ in range(15):
            add_closed(c, 0.02)
        self.assertEqual(DG.sizing_multiplier(c), 1.0)
        self.assertTrue(any("-> 1.00x" in e for e in events(c)))

    def test_survives_reconnect(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.sqlite")
            c = sqlite3.connect(p)
            c.executescript("CREATE TABLE positions (id INTEGER PRIMARY KEY AUTOINCREMENT, opened_at TEXT, closed_at TEXT,"
                            " sleeve TEXT, symbol TEXT, side TEXT, entry_price REAL, size_usd REAL, status TEXT, pnl_usd REAL);"
                            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, kind TEXT, detail TEXT);")
            for _ in range(15):
                add_closed(c, 0.004)
            for _ in range(25):
                add_closed(c, -0.015)
            c.commit()
            m1 = DG.sizing_multiplier(c)
            blob = c.execute("SELECT state_json FROM drift_guard_state").fetchone()[0]
            c.close()
            c2 = sqlite3.connect(p)
            self.assertEqual(DG.sizing_multiplier(c2), m1)
            self.assertEqual(c2.execute("SELECT state_json FROM drift_guard_state").fetchone()[0], blob)
            self.assertEqual(m1, 0.25)
            c2.close()

    def test_excludes_bug_positions_open_and_other_sleeves(self):
        c = mk()
        for _ in range(15):
            add_closed(c, 0.004)
        for _ in range(25):
            add_closed(c, -0.05, excluded=True)
        for _ in range(5):
            add_closed(c, -0.05, sleeve="PREDICTION")
            add_closed(c, -0.05, sleeve="MEMES")
        add_closed(c, -0.05, status="OPEN")
        st = DG.sync(c)
        self.assertEqual(st["n_trades"], 15)
        self.assertEqual(st["multiplier"], 1.0)

    def test_later_exclusion_rebuilds(self):
        c = mk()
        for _ in range(15):
            add_closed(c, 0.004)
        ids = [add_closed(c, -0.015) for _ in range(25)]
        self.assertEqual(DG.sizing_multiplier(c), 0.25)
        for pid in ids:
            c.execute("INSERT INTO excluded_bug_positions (position_id) VALUES (?)", (pid,))
        st = DG.sync(c)
        self.assertTrue(st["rebuilt"])
        self.assertEqual(st["n_trades"], 15)
        self.assertEqual(st["multiplier"], 1.0)

    def test_corrupt_state_never_raises(self):
        c = mk()
        for _ in range(15):
            add_closed(c, 0.004)
        DG.sync(c)
        c.execute("UPDATE drift_guard_state SET state_json='{not json'")
        st = DG.sync(c)
        self.assertTrue(st["ok"])
        self.assertTrue(st["rebuilt"])
        self.assertEqual(st["n_trades"], 15)
        self.assertLessEqual(DG.sizing_multiplier(c), 1.0)
        bad = sqlite3.connect(":memory:")  # no positions table at all
        self.assertEqual(DG.sizing_multiplier(bad), 1.0)


class DeskIntegration(unittest.TestCase):
    def test_desk_applies_multiplier_above_risk_and_hooks(self):
        src = open(os.path.join(BASE, "desk.py"), encoding="utf-8").read()
        self.assertIn("drift_guard.sizing_multiplier(self.conn)", src)
        i_cap = src.index('size = min(float(p["margin_usd"]), st["equity_usd"] * risk.max_fraction_for_mode')
        i_mult = src.index("drift_guard.sizing_multiplier(self.conn)")
        i_order = src.index("INSERT INTO orders (created_at, sleeve, symbol, side, limit_price")
        self.assertLess(i_cap, i_mult)
        self.assertLess(i_mult, i_order)
        self.assertIn("if drift_mult < 1.0:", src)
        self.assertIn("self._drift_sync(pos)", src)
        self.assertGreaterEqual(src.count("self._alo_log("), 6)
        self.assertIn("kill switch ON: FLASH stopped", src)

    def test_risk_untouched(self):
        h = hashlib.sha256(open(os.path.join(BASE, "risk.py"), "rb").read()).hexdigest()
        self.assertEqual(h, RISK_SHA)
        dg = open(os.path.join(BASE, "drift_guard.py"), encoding="utf-8").read()
        self.assertNotIn("import risk", dg)
        self.assertNotIn("import risk", dg)


class AloTelemetry(unittest.TestCase):
    def test_fill_cancel_rates(self):
        c = mk()
        t0 = time.time() - 1000
        Q.record_alo_attempt(c, 1, "SOL", "LONG", "PAPER", 60.0, 60.01, "FILLED", quote_epoch=t0, outcome_epoch=t0 + 0.5)
        Q.record_alo_attempt(c, 2, "SOL", "LONG", "PAPER", 60.0, 60.01, "FILLED", quote_epoch=t0, outcome_epoch=t0 + 0.4)
        Q.record_alo_attempt(c, 3, "ETH", "SHORT", "PAPER", 1500.0, 1499.5, "EXPIRED", quote_epoch=t0, outcome_epoch=t0 + 3)
        Q.record_alo_attempt(c, 4, "ETH", "SHORT", "PAPER", 1500.0, 1499.5, "CANCELLED", quote_epoch=t0, outcome_epoch=t0 + 1)
        Q.record_alo_attempt(c, 5, "BTC", "LONG", "LIVE", 60000.0, 60001.0, "REJECTED", quote_epoch=t0, outcome_epoch=t0 + 0.2)
        # GB-90: default summary is PAPER only; LIVE attempts are reported separately.
        s = Q.alo_fill_summary(c)
        self.assertEqual((s["attempts"], s["filled"], s["expired"], s["canceled"], s["rejected"]), (4, 2, 1, 1, 0))
        self.assertEqual(s["fill_rate_pct"], 50.0)
        self.assertEqual(s["cancel_rate_pct"], 50.0)
        live = Q.alo_fill_summary(c, mode="LIVE")
        self.assertEqual((live["attempts"], live["filled"], live["rejected"]), (1, 0, 1))
        both = Q.alo_fill_summary(c, mode="ALL")
        self.assertEqual(both["by_mode"]["PAPER"]["attempts"], 4)
        self.assertEqual(both["by_mode"]["LIVE"]["attempts"], 1)
        row = c.execute("SELECT latency_ms, quote_time_cst, markout_status FROM alo_entry_telemetry WHERE order_id=1").fetchone()
        self.assertAlmostEqual(row[0], 500.0, places=0)
        self.assertIn("UTC-6", row[1])
        self.assertEqual(row[2], "N/A")
        summ = Q.get_summary(c)
        self.assertIn("alo_fill_telemetry", summ)
        self.assertEqual(summ["alo_fill_telemetry"]["attempts"], 4)
        self.assertIn("fill_markouts", summ)

    def test_post_cancel_missed_breakout_markouts(self):
        c = mk()
        t0 = time.time() - 1000
        Q.record_alo_attempt(c, 3, "ETH", "SHORT", "PAPER", 1500.0, 1500.0, "EXPIRED", quote_epoch=t0, outcome_epoch=t0)
        Q.record_alo_attempt(c, 4, "SOL", "LONG", "PAPER", 60.0, 60.0, "EXPIRED", quote_epoch=t0, outcome_epoch=t0)
        Q.record_alo_attempt(c, 5, "SOL", "LONG", "PAPER", 60.0, 60.0, "FILLED", quote_epoch=t0, outcome_epoch=t0)
        prices = {"ETH": 1490.0, "SOL": 60.6}
        self.assertEqual(Q.capture_due_alo_markouts(c, now=t0 + 30, price_fn=lambda s: prices[s]), 0)
        self.assertEqual(Q.capture_due_alo_markouts(c, now=t0 + 61, price_fn=lambda s: prices[s]), 2)
        r = c.execute("SELECT missed_60s_bps, mid_300s, markout_status FROM alo_entry_telemetry WHERE order_id=3").fetchone()
        self.assertAlmostEqual(r[0], (1500.0 - 1490.0) / 1500.0 * 10000.0, places=3)  # SHORT: drop = missed breakout
        self.assertIsNone(r[1])
        self.assertEqual(Q.capture_due_alo_markouts(c, now=t0 + 301, price_fn=lambda s: prices[s]), 2)
        r2 = c.execute("SELECT missed_60s_bps, missed_300s_bps, markout_status FROM alo_entry_telemetry WHERE order_id=4").fetchone()
        self.assertAlmostEqual(r2[0], 100.0, places=3)  # LONG: +1% rise
        self.assertEqual(r2[2], "DONE")
        f = c.execute("SELECT mid_60s, markout_status FROM alo_entry_telemetry WHERE order_id=5").fetchone()
        self.assertIsNone(f[0])
        s = Q.alo_fill_summary(c)
        self.assertEqual(s["missed_breakout_60s_n"], 2)
        self.assertAlmostEqual(s["avg_missed_breakout_300s_bps"], (66.6667 + 100.0) / 2, places=2)

    def test_missing_mid_retries_and_gives_up(self):
        c = mk()
        t0 = time.time() - 10000
        Q.record_alo_attempt(c, 9, "SOL", "LONG", "PAPER", 60.0, 60.0, "EXPIRED", quote_epoch=t0, outcome_epoch=t0)
        Q.capture_due_alo_markouts(c, now=t0 + 400, price_fn=lambda s: None)
        self.assertEqual(c.execute("SELECT markout_status FROM alo_entry_telemetry").fetchone()[0], "PENDING")
        Q.capture_due_alo_markouts(c, now=t0 + 300 + 3601, price_fn=lambda s: None)
        self.assertEqual(c.execute("SELECT markout_status FROM alo_entry_telemetry").fetchone()[0], "DONE")

    def test_record_never_raises(self):
        bad = sqlite3.connect(":memory:")
        bad.execute("CREATE TABLE alo_entry_telemetry (id INTEGER)")
        self.assertIsNone(Q.record_alo_attempt(bad, 1, "SOL", "LONG", "PAPER", "bad", None, "FILLED"))
        self.assertEqual(Q.capture_due_alo_markouts(bad), 0)

    def test_background_loop_calls_alo_capture(self):
        src = open(os.path.join(BASE, "quant_telemetry.py"), encoding="utf-8").read()
        self.assertIn("capture_due_alo_markouts(c)", src)


class SealedHoldout(unittest.TestCase):
    def series(self, mu, n=600, seed=3):
        import random
        rng = random.Random(seed)
        return [rng.gauss(mu, 0.01) for _ in range(n)]

    def test_fingerprint_deterministic_and_dedup(self):
        a = self.series(0.001)
        self.assertEqual(bg.fingerprint_returns(a), bg.fingerprint_returns(list(a)))
        self.assertNotEqual(bg.fingerprint_returns(a), bg.fingerprint_returns(self.series(0.002)))
        b = [x + 1e-12 for x in a]  # below 8-decimal rounding -> same stream
        self.assertEqual(bg.fingerprint_returns(a), bg.fingerprint_returns(b))
        with tempfile.TemporaryDirectory() as d:
            r1 = bg.evaluate_dev_sealed("a", a, journal_dir=d)
            r2 = bg.evaluate_dev_sealed("a_again", a, journal_dir=d)
            self.assertFalse(r1["deduped"])
            self.assertTrue(r2["deduped"])
            self.assertEqual(bg.count_distinct_dev_trials(d), 1)
            bg.evaluate_dev_sealed("b", self.series(0.002), journal_dir=d)
            self.assertEqual(bg.count_distinct_dev_trials(d), 2)
            self.assertEqual(len(bg.load_trials_csv(d)), 2)
            self.assertTrue(os.path.exists(os.path.join(d, "trials.csv")))

    def test_dev_split_is_70pct(self):
        a = list(range(100))
        dev, hold = bg.split_dev_holdout(a)
        self.assertEqual((len(dev), len(hold)), (70, 30))

    def test_one_look_holdout(self):
        with tempfile.TemporaryDirectory() as d:
            a = self.series(0.004, seed=7)
            bg.evaluate_dev_sealed("edge", a, journal_dir=d)
            self.assertFalse(bg.is_holdout_opened(d))
            rec = bg.open_sealed_holdout("edge", a, journal_dir=d, force_audit=True)
            self.assertIn(rec["final_verdict"], ("PASS", "REJECT"))
            self.assertTrue(os.path.exists(os.path.join(d, "opened.txt")))
            with self.assertRaises(bg.HoldoutAlreadyOpenedError):
                bg.open_sealed_holdout("edge", a, journal_dir=d, force_audit=True)
            with self.assertRaises(bg.HoldoutAlreadyOpenedError):
                bg.open_sealed_holdout("other", self.series(0.01), journal_dir=d, force_audit=True)

    def test_failing_candidate_does_not_spend_look(self):
        with tempfile.TemporaryDirectory() as d:
            noise = self.series(0.0, seed=11)
            ev = bg.evaluate_dev_sealed("noise", noise, journal_dir=d)
            self.assertFalse(ev["passed_dev_gate"])
            with self.assertRaises(bg.HoldoutGateError):
                bg.open_sealed_holdout("noise", noise, journal_dir=d)
            self.assertFalse(bg.is_holdout_opened(d))

    def test_existing_evaluate_backward_compatible(self):
        import inspect
        sig = inspect.signature(bg.evaluate)
        for k in ("coin", "bars", "strategy", "btc_bars", "n_trials", "journal_dir", "registry_dir", "record_trial"):
            self.assertIn(k, sig.parameters)
        with tempfile.TemporaryDirectory() as d:
            bars = []
            px = 100.0
            for i in range(400):
                px *= 1.0 + (0.002 if i % 7 < 4 else -0.0015)
                bars.append({"t": 1700000000000 + i * 3600000, "o": px, "h": px * 1.002, "l": px * 0.998, "c": px, "v": 10.0})
            r1 = bg.evaluate("BTC", bars, strategy="desk_perp", journal_dir=d, registry_dir=d, record_trial=True)
            r2 = bg.evaluate("BTC", bars, strategy="desk_perp", journal_dir=d, registry_dir=d, record_trial=True)
            self.assertEqual(r1["n_trials_to_date"], 1)
            self.assertEqual(r2["n_trials_to_date"], 2)
            self.assertIn("unseen_30pct_sharpe_2x", r2)
            self.assertFalse(os.path.exists(os.path.join(d, "opened.txt")))


if __name__ == "__main__":
    unittest.main()
