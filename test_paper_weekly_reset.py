"""GB-23: PAPER-only weekly loss window reset. Offline, temp DBs."""
import hashlib
import os
import tempfile
import unittest
from datetime import timedelta

TMP = tempfile.mkdtemp(prefix="gb23_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")

import db  # noqa: E402
import desk  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC-6")


class PaperWeeklyReset(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(TMP, "t_%s.sqlite" % self._testMethodName)
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        self.conn.execute("UPDATE desk_state SET equity_usd=1000, day_start_equity=1000, mode='PAPER',"
                          " live_max_usd=0, kill_switch=0 WHERE id=1")

    def tearDown(self):
        self.conn.close()

    def add_closed(self, pnl, when, mode="PAPER"):
        s = fmt(when)
        self.conn.execute(
            "INSERT INTO positions (opened_at, closed_at, sleeve, symbol, side, entry_price, stop_price, size_usd,"
            " status, pnl_usd, mode, exit_reason) VALUES (?,?,?,?,?,?,?,?,'CLOSED',?,?,'stop hit')",
            (s, s, "PERPS", "SOL", "LONG", 100.0, 95.0, 100.0, pnl, mode))

    def old_loss(self, mode="PAPER"):
        self.add_closed(-70.0, db.now_local() - timedelta(hours=2), mode)

    def set_reset(self, when):
        db._add_col(self.conn, "desk_state", "paper_weekly_reset_at", "TEXT")
        self.conn.execute("UPDATE desk_state SET paper_weekly_reset_at=? WHERE id=1", (fmt(when),))

    def events(self, kind):
        return self.conn.execute("SELECT COUNT(*) FROM events WHERE kind=?", (kind,)).fetchone()[0]

    def positions_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]

    def test_baseline_old_loss_pauses(self):
        self.old_loss()
        wk = db.weekly_realized_pnl_pct(self.conn)
        self.assertAlmostEqual(wk["pnl_pct"], -0.07, places=4)
        self.assertEqual(desk.check_weekly_and_demotion(self.conn)["action"], "PAUSE_WEEKLY_PAPER")
        self.assertTrue(db.get_entries_paused(self.conn))

    def test_paper_resume_clears_old_losses_and_stays_resumed(self):
        self.old_loss()
        desk.check_weekly_and_demotion(self.conn)
        self.assertTrue(db.get_entries_paused(self.conn))
        n = self.positions_count()
        db.set_entries_paused(self.conn, False, by="dashboard")
        self.assertIsNotNone(db.get_paper_weekly_reset_at(self.conn))
        self.assertEqual(self.events("PAPER_WEEKLY_RESET"), 1)
        wk = db.weekly_realized_pnl_pct(self.conn)
        self.assertEqual(wk["closed_count"], 0)
        self.assertEqual(wk["pnl_usd"], 0.0)
        self.assertEqual(wk["weekly_reset_at"], db.get_paper_weekly_reset_at(self.conn))
        for _ in range(3):
            self.assertIsNone(desk.check_weekly_and_demotion(self.conn)["action"])
        self.assertFalse(db.get_entries_paused(self.conn))
        self.assertEqual(self.positions_count(), n)  # history kept

    def test_telegram_resume_also_resets(self):
        self.old_loss()
        desk.check_weekly_and_demotion(self.conn)
        db.set_entries_paused(self.conn, False, by="telegram")
        self.assertIsNone(desk.check_weekly_and_demotion(self.conn)["action"])
        self.assertFalse(db.get_entries_paused(self.conn))

    def test_new_losses_after_reset_still_trigger(self):
        self.old_loss()
        desk.check_weekly_and_demotion(self.conn)
        db.set_entries_paused(self.conn, False, by="dashboard")
        # simulate the reset having happened 1 hour ago, then a new -6.5% loss 30 min ago
        self.set_reset(db.now_local() - timedelta(hours=1))
        self.add_closed(-30.0, db.now_local() - timedelta(minutes=30))
        self.assertIsNone(desk.check_weekly_and_demotion(self.conn)["action"])  # -3% new only, old -7% ignored
        self.add_closed(-35.0, db.now_local() - timedelta(minutes=10))
        wk = db.weekly_realized_pnl_pct(self.conn)
        self.assertEqual(wk["closed_count"], 2)
        self.assertAlmostEqual(wk["pnl_pct"], -0.065, places=4)
        self.assertEqual(desk.check_weekly_and_demotion(self.conn)["action"], "PAUSE_WEEKLY_PAPER")
        self.assertTrue(db.get_entries_paused(self.conn))

    def test_reset_older_than_7_days_uses_rolling_window(self):
        self.add_closed(-70.0, db.now_local() - timedelta(days=8))
        self.set_reset(db.now_local() - timedelta(days=9))
        self.old_loss()
        wk = db.weekly_realized_pnl_pct(self.conn)
        self.assertEqual(wk["closed_count"], 1)
        self.assertAlmostEqual(wk["pnl_pct"], -0.07, places=4)

    def test_paper_faucet_resets_window(self):
        self.old_loss()
        desk.check_weekly_and_demotion(self.conn)
        self.assertTrue(db.get_entries_paused(self.conn))
        code, res = db.paper_faucet(self.conn, "add", 500)
        self.assertEqual(code, 200)
        self.assertIsNotNone(db.get_paper_weekly_reset_at(self.conn))
        self.assertEqual(self.events("PAPER_WEEKLY_RESET"), 1)  # no duplicate from the faucet's unpause
        self.assertFalse(db.get_entries_paused(self.conn))
        self.assertIsNone(desk.check_weekly_and_demotion(self.conn)["action"])
        self.assertFalse(db.get_entries_paused(self.conn))
        self.assertEqual(db.weekly_realized_pnl_pct(self.conn)["closed_count"], 0)

    def test_live_ignores_reset_and_resume_does_not_reset(self):
        self.conn.execute("UPDATE desk_state SET mode='LIVE', live_max_usd=100, live_equity_usd=1000 WHERE id=1")
        self.old_loss(mode="LIVE")
        self.set_reset(db.now_local() - timedelta(minutes=5))
        wk = db.weekly_realized_pnl_pct(self.conn)
        self.assertEqual(wk["closed_count"], 1)
        self.assertAlmostEqual(wk["pnl_pct"], -0.07, places=4)
        self.assertIsNone(wk["weekly_reset_at"])
        before = db.get_paper_weekly_reset_at(self.conn)
        db.set_entries_paused(self.conn, False, by="dashboard")
        db.set_entries_paused(self.conn, False, by="telegram")
        self.assertEqual(db.get_paper_weekly_reset_at(self.conn), before)
        self.assertEqual(self.events("PAPER_WEEKLY_RESET"), 0)
        self.assertIsNone(db.paper_weekly_reset(self.conn, by="test"))
        act = desk.check_weekly_and_demotion(self.conn)
        self.assertEqual(act["action"], "AUTO_DEMOTE_WEEKLY")
        self.assertEqual(db.get_runtime_mode(self.conn)["mode"], "PAPER")

    def test_live_faucet_rejected_no_reset(self):
        self.conn.execute("UPDATE desk_state SET mode='LIVE', live_max_usd=100 WHERE id=1")
        code, _ = db.paper_faucet(self.conn, "add", 500)
        self.assertEqual(code, 403)
        self.assertIsNone(db.get_paper_weekly_reset_at(self.conn))

    def test_risk_untouched(self):
        with open(os.path.join(BASE, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
