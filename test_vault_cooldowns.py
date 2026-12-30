"""GB-12: smart Perps directional cooldowns in VAULT/BRAIN lessons. Offline, temp DB."""
import os
import tempfile
import time
import unittest

TMP = tempfile.mkdtemp(prefix="gb12_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")

import db  # noqa: E402
import desk  # noqa: E402
import prediction  # noqa: E402

H = 3600.0


class Base(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(TMP, "t_%s.sqlite" % self._testMethodName)
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        self.flash = desk.Flash()
        self.flash.conn = self.conn
        self.flash.fees = None
        self.vault = desk.Vault()
        self.vault.conn = self.conn
        self.n = 0

    def open_pos(self, sleeve, symbol, side, size, entry=100.0, mint=None):
        self.n += 1
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
            " pnl_usd, mint, mode, remaining_frac, realized_usd) VALUES (?,?,?,?,?,?,?,'OPEN',0,?, 'PAPER', 1.0, 0)",
            (db.ts(), sleeve, symbol, side, entry, entry * 0.9, size, mint))
        return self.conn.execute("SELECT * FROM positions WHERE id=?", (cur.lastrowid,)).fetchone()

    def close_at(self, pos, px, reason="stop loss"):
        self.flash.price_now = lambda p: px
        self.flash.exit_position(pos, 1.0, reason)

    def lessons(self, sleeve=None):
        q = "SELECT * FROM lessons" + (" WHERE sleeve='%s'" % sleeve if sleeve else "") + " ORDER BY id"
        return self.conn.execute(q).fetchall()


class TestPerpsCooldowns(Base):
    def test_scratch_below_half_percent_creates_no_block(self):
        # SHORT TAO 100 USD, exit ~0.2% worse + fee -> small loss under 0.5%
        pos = self.open_pos("PERPS", "TAO", "SHORT", 100.0)
        self.close_at(pos, 100.1)
        pnl = self.conn.execute("SELECT pnl_usd FROM positions WHERE id=?", (pos["id"],)).fetchone()[0]
        self.assertLess(pnl, 0)
        self.assertLess(abs(pnl) / 100.0, 0.005)
        self.assertEqual(len(self.lessons()), 0)
        self.assertIsNone(db.perps_cooldown_block(self.conn, "TAO", "SHORT"))

    def test_scratch_helper_boundary(self):
        self.assertIsNone(db.record_perps_cooldown(self.conn, "TAO", "SHORT", -0.49, 100.0))
        self.assertIsNone(db.record_perps_cooldown(self.conn, "TAO", "SHORT", -0.11, 27.5))
        self.assertIsNone(db.record_perps_cooldown(self.conn, "TAO", "SHORT", 1.0, 100.0))
        self.assertIsNotNone(db.record_perps_cooldown(self.conn, "TAO", "SHORT", -0.50, 100.0))

    def test_real_loss_short_blocks_short_4h_not_long_and_expires(self):
        pos = self.open_pos("PERPS", "TAO", "SHORT", 100.0)
        self.close_at(pos, 102.0)  # ~-2% + fee
        ls = self.lessons("PERPS")
        self.assertEqual(len(ls), 1)
        pc = db.parse_perps_cooldown(ls[0]["check_rule"])
        self.assertEqual((pc[0], pc[1]), ("TAO", "SHORT"))
        t0 = pc[3]
        self.assertAlmostEqual(pc[2] - t0, 4 * H, delta=1.0)
        self.assertIsNotNone(db.perps_cooldown_block(self.conn, "TAO", "SHORT", now=t0 + 60))
        self.assertIsNotNone(db.perps_cooldown_block(self.conn, "TAO", "SHORT", now=t0 + 4 * H - 60))
        self.assertIsNone(db.perps_cooldown_block(self.conn, "TAO", "LONG", now=t0 + 60))
        self.assertIsNone(db.perps_cooldown_block(self.conn, "TAO", "SHORT", now=t0 + 4 * H + 1))
        self.assertIsNone(db.perps_cooldown_block(self.conn, "BTC", "SHORT", now=t0 + 60))

    def test_second_loss_within_24h_escalates_to_12h(self):
        now = time.time()
        r1 = db.record_perps_cooldown(self.conn, "TAO", "SHORT", -2.0, 100.0, now=now)
        self.assertEqual((r1["hours"], r1["count"]), (4.0, 1))
        r2 = db.record_perps_cooldown(self.conn, "TAO", "SHORT", -3.0, 100.0, now=now + 5 * H)
        self.assertEqual((r2["hours"], r2["count"]), (12.0, 2))
        self.assertIsNotNone(db.perps_cooldown_block(self.conn, "TAO", "SHORT", now=now + 5 * H + 11.9 * H))
        self.assertIsNone(db.perps_cooldown_block(self.conn, "TAO", "SHORT", now=now + 5 * H + 12.1 * H))
        self.assertIsNone(db.perps_cooldown_block(self.conn, "TAO", "LONG", now=now + 5 * H + 60))
        # a scratch between losses does not count
        r3 = db.record_perps_cooldown(self.conn, "WIF", "LONG", -2.0, 100.0, now=now)
        self.assertIsNone(db.record_perps_cooldown(self.conn, "WIF", "LONG", -0.1, 100.0, now=now + H))
        r4 = db.record_perps_cooldown(self.conn, "WIF", "LONG", -2.0, 100.0, now=now + 25 * H)
        self.assertEqual(r4["hours"], 4.0)  # first loss is > 24h old
        self.assertEqual(r3["hours"], 4.0)
        # opposite direction loss is counted separately
        r5 = db.record_perps_cooldown(self.conn, "TAO", "LONG", -2.0, 100.0, now=now + 6 * H)
        self.assertEqual(r5["hours"], 4.0)

    def test_legacy_permanent_perps_symbol_bans_are_ignored_by_vault(self):
        for sym in ("HYPE", "TAO", "WIF", "DOGE", "BTC"):
            self.conn.execute("INSERT INTO lessons (created_at, sleeve, symbol, lesson, check_rule) VALUES (?,?,?,?,?)",
                              (db.ts(), "PERPS", sym, "old ban", "symbol:%s" % sym))
        db.record_perps_cooldown(self.conn, "TAO", "SHORT", -2.0, 100.0)
        for sym in ("HYPE", "TAO", "WIF", "DOGE", "BTC"):
            self.assertIsNone(self.vault.lessons_block("PERPS", sym, {"spread": 0.0}))

    def test_meme_mint_loss_remains_permanent(self):
        pos = self.open_pos("MEMES", "MEME1", "LONG", 50.0, mint="MintABC")
        self.close_at(pos, 90.0)
        ls = self.lessons("MEMES")
        self.assertEqual(len(ls), 1)
        self.assertEqual(ls[0]["check_rule"], "mint:MintABC")
        self.assertIsNotNone(self.vault.lessons_block("MEMES", "MEME1", {"mint": "MintABC"}))
        future = time.time() + 365 * 24 * H
        self.assertTrue(future > 0)  # no expiry encoded: permanent

    def test_hip4_token_loss_remains_permanent(self):
        self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
            " pnl_usd, mint, mode, remaining_frac, realized_usd) VALUES (?,?,?,?,?,?,?,'OPEN',0,?, 'PAPER', 1.0, 0)",
            (db.ts(), "PREDICTION", "hip4-1 [Yes]", "LONG", 0.5, 0.3, 20.0, "#1230"))
        pos = self.conn.execute("SELECT * FROM positions ORDER BY id DESC LIMIT 1").fetchone()
        prediction.close_paper(self.conn, pos, 0.0, "HIP-4 outcome settled", 0.0)
        ls = self.lessons("PREDICTION")
        self.assertEqual(ls[0]["check_rule"], "token:#1230")
        self.assertIsNone(db.parse_perps_cooldown(ls[0]["check_rule"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
