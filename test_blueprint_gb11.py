"""Comprehensive offline unit tests for GB-11 blueprint upgrades:
  Group 1: Data validation, 7-gate backtest_gate (t-stat + DSR), trial journal, registry
  Group 2: 3-tier controls (/stop, /flat, /kill), P1 7d chop filter, P3 OI flow filter,
           weekly -6% loss limit, 24h max Perp hold, macro blackout +/-15m
  Group 3: L1 semi-auto pending approvals, 7-day 25% Pilot sizing, LIVE auto-demotion
"""
import json
import math
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import backtest_gate as bg
import db
import desk
import killswitch
import macro_calendar
import market
import nightly_research
import prediction


def _make_clean_bars(n=200, start_ms=1760000000000, base_px=100.0):
    bars = []
    px = base_px
    for i in range(n):
        step = 0.002 * math.sin(i * 0.25)
        nxt = px * (1.0 + step)
        hi = max(px, nxt) * 1.003
        lo = min(px, nxt) * 0.997
        bars.append({"t": start_ms + i * 3600000, "o": px, "h": hi, "l": lo, "c": nxt, "v": 1000.0 + i})
        px = nxt
    return bars


class TestGroup1Backtest7Gate(unittest.TestCase):
    def test_validate_candles_catches_all_corruptions(self):
        good = _make_clean_bars(50)
        self.assertTrue(bg.validate_candles(good)["ok"])

        # 1. Non-monotonic timestamps
        bad_ts = _make_clean_bars(30)
        bad_ts[10]["t"] = bad_ts[9]["t"]
        r = bg.validate_candles(bad_ts)
        self.assertFalse(r["ok"])
        self.assertTrue(any("non-monotonic" in x for x in r["issues"]))

        # 2. Negative volume
        bad_vol = _make_clean_bars(30)
        bad_vol[5]["v"] = -12.0
        r = bg.validate_candles(bad_vol)
        self.assertFalse(r["ok"])
        self.assertTrue(any("negative volume" in x for x in r["issues"]))

        # 3. Huge gap (> 6 missing 1h bars)
        bad_gap = _make_clean_bars(30)
        for k in range(15, 30):
            bad_gap[k]["t"] += 10 * 3600000
        r = bg.validate_candles(bad_gap)
        self.assertFalse(r["ok"])
        self.assertTrue(any("gap of" in x for x in r["issues"]))

        # 4. Bad print (>10 sigma and >30%)
        bad_px = _make_clean_bars(40)
        bad_px[20]["c"] = bad_px[19]["c"] * 2.5
        r = bg.validate_candles(bad_px)
        self.assertFalse(r["ok"])
        self.assertTrue(any("bad print" in x for x in r["issues"]))

    def test_t_stat_and_dsr_math(self):
        # Strong consistent positive returns -> high t-stat and high DSR
        good_rets = [0.002 + (0.0005 if i % 2 == 0 else -0.0002) for i in range(1440)]
        t_val = bg.compute_t_stat(good_rets, total_hours=1440)
        self.assertGreater(t_val, 3.0)
        dsr_1 = bg.compute_dsr(good_rets, n_trials=1)
        dsr_100 = bg.compute_dsr(good_rets, n_trials=100)
        self.assertGreaterEqual(dsr_1, 0.95)
        self.assertLessEqual(dsr_100, dsr_1)

        # Noisy zero-mean returns -> low t-stat and lower DSR as trials increase
        noisy = [0.001 if i % 2 == 0 else -0.00095 for i in range(500)]
        self.assertLess(bg.compute_t_stat(noisy, total_hours=500), 3.0)
        self.assertGreater(bg.compute_dsr(noisy, n_trials=1), bg.compute_dsr(noisy, n_trials=200))

    def test_7_gates_trial_journal_and_registry(self):
        bars = _make_clean_bars(300)
        with tempfile.TemporaryDirectory() as tmp:
            jdir = os.path.join(tmp, "journal")
            rdir = os.path.join(tmp, "registry")
            res1 = bg.evaluate("BTC", bars, strategy="desk_perp", journal_dir=jdir, registry_dir=rdir, record_trial=True)
            self.assertEqual(len(res1["gates"]), 7)
            gate_names = [g["gate"] for g in res1["gates"]]
            self.assertIn("t_statistic", gate_names)
            self.assertIn("deflated_sharpe", gate_names)
            self.assertEqual(res1["n_trials_to_date"], 1)

            res2 = bg.evaluate("ETH", bars, strategy="desk_perp", journal_dir=jdir, registry_dir=rdir, record_trial=True)
            self.assertEqual(res2["n_trials_to_date"], 2)
            self.assertEqual(bg.count_trials_to_date(jdir), 2)

            # Registry must NOT contain rejected strategies
            with open(os.path.join(rdir, "approved.json"), "r", encoding="utf-8") as f:
                reg = json.load(f)
            self.assertEqual(reg["approved"], [])

            # Passing synthetic result MUST be recorded in approved.json
            bg.update_registry({"verdict": "PASS", "strategy": "test_strat", "coin": "BTC",
                                "return_2x_costs": 0.25, "max_drawdown_2x": -0.05,
                                "t_stat": 4.2, "dsr": 0.99, "n_trials_to_date": 3}, registry_dir=rdir)
            with open(os.path.join(rdir, "approved.json"), "r", encoding="utf-8") as f:
                reg2 = json.load(f)
            self.assertEqual(len(reg2["approved"]), 1)
            self.assertEqual(reg2["approved"][0]["strategy"], "test_strat")

            # Brief builder sanity check
            brief = nightly_research.build_brief([res1, res2])
            self.assertEqual(brief["ideas_tested"], 2)
            self.assertEqual(brief["approved_count"], 0)
            self.assertIsNotNone(brief["top_reject"])


class TestGroup2ControlsAndFilters(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.sqlite")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_stop_pauses_entries_but_keeps_stops_and_flat_closes_without_kill(self):
        self.assertFalse(db.get_entries_paused(self.conn))
        db.set_entries_paused(self.conn, True, by="test")
        self.assertTrue(db.get_entries_paused(self.conn))

        # Both Brain.guards and prediction.entry_block block new entries
        b = desk.Brain()
        b.conn = self.conn
        self.assertIn("entries paused", b.guards("PERPS", "BTC"))
        self.assertIn("entries paused", prediction.entry_block(self.conn))

        # Open a position manually and verify flatten_all closes it WITHOUT tripping kill_switch
        self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd,"
            " status, pnl_usd, mode, last_price, remaining_frac, realized_usd)"
            " VALUES (?,?,?,?,?,?,?,'OPEN',0,'PAPER',?,1.0,0.0)",
            (db.ts(), "PERPS", "BTC", "LONG", 100000.0, 95000.0, 100.0, 101000.0),
        )
        res = killswitch.flatten_all(self.conn, reason="test flat", by="test")
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["closed"]), 1)
        self.assertEqual(db.state(self.conn)["kill_switch"], 0)
        rem = self.conn.execute("SELECT COUNT(*) n FROM positions WHERE status='OPEN'").fetchone()["n"]
        self.assertEqual(rem, 0)

        db.set_entries_paused(self.conn, False, by="test")
        self.assertFalse(db.get_entries_paused(self.conn))

    def test_p1_7d_chop_and_p3_oi_flow_filters(self):
        # P1: tight 3% 7d range (< 6%)
        tight = [{"h": 101.5, "l": 98.5, "c": 100.0} for _ in range(168)]
        r7_tight = market.range_7d_pct("TEST_TIGHT", candles=tight)
        self.assertLess(r7_tight, 6.0)

        # Wide 12% 7d range (>= 6%)
        wide = [{"h": 112.0, "l": 100.0, "c": 105.0} for _ in range(168)]
        r7_wide = market.range_7d_pct("TEST_WIDE", candles=wide)
        self.assertGreaterEqual(r7_wide, 6.0)

        # P3: OI rising +2.5% while price falling -1.2% over 30 min -> blocks LONG
        market._oi_history.pop("TEST_OI", None)
        t0 = 1760000000.0
        market.record_oi_snapshot("TEST_OI", 10000.0, 100.0, now=t0)
        market.record_oi_snapshot("TEST_OI", 10250.0, 98.8, now=t0 + 1800.0)
        st = market.oi_flow_state("TEST_OI", now=t0 + 1800.0)
        self.assertTrue(st["ready"])
        self.assertTrue(st["block_long"])

        # OI rising +2.5% while price rising +1.5% -> does NOT block LONG
        market._oi_history.pop("TEST_OI2", None)
        market.record_oi_snapshot("TEST_OI2", 10000.0, 100.0, now=t0)
        market.record_oi_snapshot("TEST_OI2", 10250.0, 101.5, now=t0 + 1800.0)
        st2 = market.oi_flow_state("TEST_OI2", now=t0 + 1800.0)
        self.assertTrue(st2["ready"])
        self.assertFalse(st2["block_long"])

    def test_weekly_loss_limit_and_24h_max_hold(self):
        # Insert closed loss of -$65 on $1000 equity (-6.5% <= -6%)
        now_s = db.ts()
        self.conn.execute(
            "INSERT INTO positions (opened_at, closed_at, sleeve, symbol, side, entry_price, stop_price, size_usd,"
            " status, pnl_usd, mode, exit_reason) VALUES (?,?,?,?,?,?,?,?,'CLOSED',?,'PAPER','stop hit')",
            (now_s, now_s, "PERPS", "SOL", "LONG", 100.0, 95.0, 100.0, -65.0),
        )
        act = desk.check_weekly_and_demotion(self.conn)
        self.assertEqual(act["action"], "PAUSE_WEEKLY_PAPER")
        self.assertTrue(db.get_entries_paused(self.conn))

        # 24h max Perp hold exit in Alarm.watch
        old_open = (db.now_local() - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S UTC-6")
        self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd,"
            " status, pnl_usd, mode, last_price) VALUES (?,?,?,?,?,?,?,'OPEN',0,'PAPER',100.0)",
            (old_open, "PERPS", "ETH", "LONG", 100.0, 95.0, 100.0),
        )
        pos = self.conn.execute("SELECT * FROM positions WHERE status='OPEN'").fetchone()
        alarm = desk.Alarm()
        alarm.conn = self.conn
        exits = []
        alarm.exit = lambda p, why: exits.append((p["id"], why))
        alarm.watch(pos)
        self.assertEqual(len(exits), 1)
        self.assertIn("max hold time (24h)", exits[0][1])

    def test_macro_blackout_window(self):
        evs = [{"name": "FOMC Rate Decision", "category": "FOMC", "utc": "2027-01-27T19:00:00Z"}]
        inside_before = datetime(2027, 1, 27, 18, 50, 0, tzinfo=timezone.utc)
        inside_after = datetime(2027, 1, 27, 19, 10, 0, tzinfo=timezone.utc)
        outside = datetime(2027, 1, 27, 19, 30, 0, tzinfo=timezone.utc)
        blk1, name1 = macro_calendar.in_macro_blackout(now_utc=inside_before, window_min=15, events=evs)
        blk2, name2 = macro_calendar.in_macro_blackout(now_utc=inside_after, window_min=15, events=evs)
        blk3, name3 = macro_calendar.in_macro_blackout(now_utc=outside, window_min=15, events=evs)
        self.assertTrue(blk1)
        self.assertEqual(name1, "FOMC Rate Decision")
        self.assertTrue(blk2)
        self.assertFalse(blk3)
        self.assertIsNone(name3)


class TestGroup3L1PilotAndAutoDemotion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test_g3.sqlite")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_l1_pending_approval_lifecycle(self):
        aid1 = db.create_pending_approval(self.conn, "PERPS", "BTC", "LONG", 100000.0, 95000.0, 25.0,
                                          reason="test", payload={"symbol": "BTC", "side": "LONG", "margin_usd": 25.0},
                                          ttl_seconds=300)
        pending = db.list_pending_approvals(self.conn, status="PENDING")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["id"], aid1)

        # Approve
        res = db.decide_pending_approval(self.conn, aid1, "APPROVED", decided_by="test")
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "APPROVED")
        # Consume once
        consumed = db.consume_approved_entries(self.conn, sleeve="PERPS")
        self.assertEqual(len(consumed), 1)
        self.assertEqual(db.consume_approved_entries(self.conn, sleeve="PERPS"), [])

        # Reject
        aid2 = db.create_pending_approval(self.conn, "PERPS", "SOL", "SHORT", 150.0, 157.5, 20.0, ttl_seconds=300)
        r2 = db.decide_pending_approval(self.conn, aid2, "REJECTED", decided_by="test")
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["status"], "REJECTED")

        # Expiry
        aid3 = db.create_pending_approval(self.conn, "PERPS", "ETH", "LONG", 3000.0, 2850.0, 20.0, ttl_seconds=10)
        future = db.now_local() + timedelta(seconds=60)
        exp_cnt = db.expire_pending_approvals(self.conn, now=future)
        self.assertEqual(exp_cnt, 1)
        r3 = db.decide_pending_approval(self.conn, aid3, "APPROVED", decided_by="test", now=future)
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["status"], "EXPIRED")

    def test_7day_pilot_sizing_and_auto_demotion(self):
        # Arm LIVE L1
        self.conn.execute("UPDATE desk_state SET live_equity_usd=100.0 WHERE id=1")
        db.set_runtime_mode(self.conn, "LIVE", 100.0, changed_by="test", live_level="L1")
        rm = db.get_runtime_mode(self.conn)
        self.assertEqual(rm["mode"], "LIVE")
        self.assertEqual(rm["live_level"], "L1")
        self.assertTrue(rm["pilot_active"])
        self.assertAlmostEqual(rm["pilot_size_mult"], 0.25)

        # After 8 days, pilot_size_mult returns to 1.0
        ps_after = db.pilot_status(self.conn, now=db.now_local() + timedelta(days=8))
        self.assertFalse(ps_after["pilot_active"])
        self.assertAlmostEqual(ps_after["pilot_size_mult"], 1.0)

        # Auto-demotion on -15% live drawdown (100 -> 85)
        self.conn.execute("UPDATE desk_state SET live_peak_equity=100.0, live_equity_usd=85.0 WHERE id=1")
        act = desk.check_weekly_and_demotion(self.conn)
        self.assertEqual(act["action"], "AUTO_DEMOTE_DRAWDOWN")
        rm2 = db.get_runtime_mode(self.conn)
        self.assertEqual(rm2["mode"], "PAPER")
        self.assertEqual(rm2["live_max_usd"], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
