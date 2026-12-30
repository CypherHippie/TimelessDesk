"""GB-17: D2 Perps exits (BE after +3%, 50% at +4%, rest at +8%). Offline, temp DB, no network."""
import hashlib
import os
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix="gb17d2_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")

import db  # noqa: E402
import desk  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


class D2(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(TMP, "t_%s.sqlite" % self._testMethodName)
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        self.cash = desk.Cashout()
        self.cash.conn = self.conn
        self.flash = desk.Flash()
        self.flash.conn = self.conn
        self.flash.fees = None
        self.alarm = desk.Alarm()
        self.alarm.conn = self.conn
        self.alarm.last_meme_check = {}

    def open_pos(self, sleeve, side, entry=100.0, stop=None, size=300.0):
        if stop is None:
            stop = entry * (0.95 if side == "LONG" else 1.05)
        c = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, pnl_usd,"
            " tier_hit, peak_price, fees_usd, mode, last_price, remaining_frac, realized_usd)"
            " VALUES (?,?,?,?,?,?,?,'OPEN',0,0,?,0,'PAPER',?,1.0,0)",
            (db.ts(), sleeve, "SOL" if sleeve == "PERPS" else "MEME", side, entry, stop, size, entry, entry))
        return c.lastrowid

    def tick(self, pid, px):
        self.conn.execute("UPDATE positions SET last_price=? WHERE id=?", (px, pid))
        self.cash.step()
        # FLASH executes queued exit requests at the live price (stubbed, no network)
        msgs = db.consume(self.conn, "FLASH", ["flash.exit"])
        for m in msgs:
            p = m["payload"]
            pos = self.conn.execute("SELECT * FROM positions WHERE id=? AND status='OPEN'", (p["position_id"],)).fetchone()
            if pos:
                self.flash.price_now = lambda _pos, _px=px: _px
                self.flash.exit_position(pos, p.get("fraction", 1.0), p.get("reason", "exit"))
        return [m["payload"] for m in msgs]

    def pos(self, pid):
        return dict(self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone())

    def equity(self):
        return float(db.state(self.conn)["equity_usd"])

    def run_side(self, side):
        up = 1 if side == "LONG" else -1
        pid = self.open_pos("PERPS", side)
        eq0 = self.equity()
        # +2%: nothing
        self.assertEqual(self.tick(pid, 100 + up * 2), [])
        p = self.pos(pid)
        self.assertAlmostEqual(p["stop_price"], 100 - up * 5)
        self.assertEqual(p["tier_hit"], 0)
        # +3%: breakeven stop
        self.assertEqual(self.tick(pid, 100 + up * 3), [])
        p = self.pos(pid)
        self.assertAlmostEqual(p["stop_price"], 100.0)
        self.assertEqual(p["tier_hit"], 0)
        # pull back to +1%: stop stays at breakeven (peak armed it), no exit request from CASHOUT
        self.assertEqual(self.tick(pid, 100 + up * 1), [])
        self.assertAlmostEqual(self.pos(pid)["stop_price"], 100.0)
        # +4%: bank 50%
        msgs = self.tick(pid, 100 + up * 4)
        self.assertEqual(len(msgs), 1)
        self.assertAlmostEqual(msgs[0]["fraction"], 0.5)
        self.assertIn("D2 partial TP +4%", msgs[0]["reason"])
        p = self.pos(pid)
        self.assertEqual(p["status"], "OPEN")
        self.assertEqual(p["tier_hit"], 1)
        self.assertAlmostEqual(p["remaining_frac"], 0.5)
        self.assertAlmostEqual(p["stop_price"], 100.0)
        fee = 150.0 * 0.00045
        self.assertAlmostEqual(p["realized_usd"], 150.0 * 0.04 - fee, places=6)
        self.assertAlmostEqual(self.equity() - eq0, 150.0 * 0.04 - fee, places=6)
        # +4% again: no duplicate partial
        self.assertEqual(self.tick(pid, 100 + up * 4.5), [])
        self.assertAlmostEqual(self.pos(pid)["remaining_frac"], 0.5)
        # +8%: close the rest
        msgs = self.tick(pid, 100 + up * 8)
        self.assertEqual(len(msgs), 1)
        self.assertIn("D2 full TP +8%", msgs[0]["reason"])
        p = self.pos(pid)
        self.assertEqual(p["status"], "CLOSED")
        self.assertIn("D2 full TP +8%", p["exit_reason"])
        fee2 = 150.0 * 0.00045
        self.assertAlmostEqual(p["pnl_usd"], 150.0 * 0.04 - fee + 150.0 * 0.08 - fee2, places=6)
        self.assertAlmostEqual(self.equity() - eq0, p["pnl_usd"], places=6)
        exits = self.conn.execute("SELECT size_usd FROM trades WHERE position_id=? AND kind='EXIT' ORDER BY id", (pid,)).fetchall()
        self.assertEqual([round(r[0], 6) for r in exits], [150.0, 150.0])

    def test_long(self):
        self.run_side("LONG")

    def test_short(self):
        self.run_side("SHORT")

    def test_jump_straight_past_8(self):
        pid = self.open_pos("PERPS", "LONG")
        msgs = self.tick(pid, 109.0)
        self.assertEqual(len(msgs), 2)
        p = self.pos(pid)
        self.assertEqual(p["status"], "CLOSED")
        self.assertIn("D2 full TP +8%", p["exit_reason"])

    def test_never_loosens_tighter_stop(self):
        # LONG with stop already locked in profit at 102 -> +3% must not move it back to 100
        pid = self.open_pos("PERPS", "LONG", stop=102.0)
        self.tick(pid, 103.5)
        self.assertAlmostEqual(self.pos(pid)["stop_price"], 102.0)
        pid2 = self.open_pos("PERPS", "SHORT", stop=98.0)
        self.tick(pid2, 96.5)
        self.assertAlmostEqual(self.pos(pid2)["stop_price"], 98.0)
        self.assertIsNone(desk.tighten_stop_to_breakeven("LONG", 100.0, 101.0))
        self.assertEqual(desk.tighten_stop_to_breakeven("SHORT", 100.0, 101.0), 100.0)

    def test_hard_stop_minus5_untouched(self):
        import risk
        self.assertEqual(risk.STOP_LOSS_PCT, -0.05)
        pid = self.open_pos("PERPS", "LONG")
        self.assertEqual(self.tick(pid, 95.5), [])
        self.assertAlmostEqual(self.pos(pid)["stop_price"], 95.0)
        self.assertEqual(self.pos(pid)["status"], "OPEN")
        self.assertEqual(desk.MAX_PERP_HOLD_HOURS, 24.0)
        self.assertEqual(desk.COUNTER_TREND_TIGHT_STOP_PCT, 0.025)

    def test_memes_keep_tier_logic(self):
        pid = self.open_pos("MEMES", "LONG")
        self.assertEqual(self.tick(pid, 104.0), [])
        p = self.pos(pid)
        self.assertEqual(p["tier_hit"], 0)
        self.assertAlmostEqual(p["stop_price"], 95.0)
        msgs = self.tick(pid, 125.0)
        self.assertEqual(len(msgs), 1)
        self.assertIn("CASHOUT tier 1", msgs[0]["reason"])

    def test_risk_sha(self):
        with open(os.path.join(BASE, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
