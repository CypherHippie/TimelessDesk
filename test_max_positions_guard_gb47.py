"""GB-47: MAX_OPEN_POSITIONS race guard. Isolated temp SQLite DBs only; never touches db.sqlite or .env. No network."""
import hashlib
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
TMP = tempfile.mkdtemp(prefix="gb47_")
LIVE_DB = os.path.join(BASE, "db.sqlite")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")

import db  # noqa: E402
import desk  # noqa: E402
import risk  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def book(px=100.0):
    return {"levels": [[{"px": str(px), "sz": "10", "n": 1}], [{"px": str(px * 1.0005), "sz": "10", "n": 1}]]}


def crossing_trades(sym):
    # a print far through any resting price -> passive maker fill immediately
    return [{"time": time.time() * 1000.0 + 60000, "px": "0.0000001"}]


class Guard(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(TMP, "t_%s.sqlite" % self._testMethodName)
        assert os.path.abspath(self.path) != os.path.abspath(LIVE_DB)
        db.DB_PATH = self.path
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        self.flash = desk.Flash.__new__(desk.Flash)
        self.flash.conn = self.conn
        self.flash.fees = None
        self.brain = desk.Brain.__new__(desk.Brain)
        self.brain.conn = self.conn
        self.brain.pending = {}
        # FLASH cursor exists (as in the running desk)
        db.consume(self.conn, "FLASH", ["flash.request", "flash.exit"])
        self.patches = [
            mock.patch.object(desk.market, "hl_book", side_effect=lambda s: book()),
            mock.patch.object(desk.market, "hl_recent_trades", side_effect=crossing_trades),
            mock.patch.object(desk.market, "hl_funding", side_effect=lambda s: 0.0),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.conn.close()

    def open_n(self, sleeve="PERPS"):
        return self.conn.execute("SELECT COUNT(*) n FROM positions WHERE status='OPEN' AND sleeve=?", (sleeve,)).fetchone()["n"]

    def open_nonpred(self):
        return self.conn.execute("SELECT COUNT(*) n FROM positions WHERE status='OPEN' AND sleeve!='PREDICTION'").fetchone()["n"]

    def skips(self, like):
        return [r["reason"] for r in self.conn.execute(
            "SELECT reason FROM decisions WHERE action='SKIP' AND reason LIKE ? ORDER BY id", (like,)).fetchall()]

    def add_pos(self, sleeve, sym):
        self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, pnl_usd)"
            " VALUES (?,?,?,?,?,?,?,'OPEN',0)", (db.ts(), sleeve, sym, "LONG", 1.0, 0.9, 10.0))

    def req(self, sym, sleeve="PERPS"):
        return {"symbol": sym, "side": "LONG", "margin_usd": 20.0, "reason": "test", "funding": 0.0}

    def test_burst_of_5_requests_opens_exactly_3(self):
        for s in ["SOL", "HYPE", "ETH", "BTC", "DOGE"]:
            db.publish(self.conn, "BRAIN", "flash.request", "PERPS", self.req(s))
        self.flash.step()
        self.assertEqual(self.open_nonpred(), 3)
        syms = sorted(r["symbol"] for r in self.conn.execute("SELECT symbol FROM positions WHERE status='OPEN'"))
        self.assertEqual(syms, ["ETH", "HYPE", "SOL"])
        sk = self.skips("FLASH: max open positions (3) reached%")
        self.assertEqual(len(sk), 2, sk)
        self.assertEqual(risk.MAX_OPEN_POSITIONS, 3)

    def test_duplicate_symbol_skipped(self):
        self.flash.open("PERPS", self.req("SOL"))
        self.assertEqual(self.open_nonpred(), 1)
        self.flash.open("PERPS", self.req("SOL"))
        self.assertEqual(self.open_nonpred(), 1)
        self.assertEqual(self.skips("FLASH: already in position (SOL)%"), ["FLASH: already in position (SOL)"])

    def test_prediction_positions_do_not_count(self):
        for s in ["poly-BTC-15M-UP", "poly-ETH-1H-DOWN", "poly-XRP-15M-UP"]:
            self.add_pos("PREDICTION", s)
        for s in ["SOL", "HYPE", "ETH", "BTC"]:
            db.publish(self.conn, "BRAIN", "flash.request", "PERPS", self.req(s))
        self.flash.step()
        self.assertEqual(self.open_nonpred(), 3)
        self.assertEqual(self.open_n("PREDICTION"), 3)
        self.assertEqual(len(self.skips("FLASH: max open positions (3) reached%")), 1)

    def test_final_recheck_before_insert_catches_slot_taken_during_wait(self):
        # simulate another writer filling the last slots while this entry waits on its limit order
        self.add_pos("PERPS", "SOL")
        self.add_pos("PERPS", "HYPE")
        calls = {"n": 0}

        def trades(sym):
            calls["n"] += 1
            if calls["n"] == 1:
                self.add_pos("PERPS", "ETH")  # third slot gets taken mid-wait
            return crossing_trades(sym)
        with mock.patch.object(desk.market, "hl_recent_trades", side_effect=trades):
            self.flash.open("PERPS", self.req("BTC"))
        self.assertEqual(self.open_nonpred(), 3)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM positions WHERE symbol='BTC'").fetchone())
        self.assertEqual(len(self.skips("FLASH: max open positions (3) reached%")), 1)
        self.assertEqual(self.conn.execute("SELECT status FROM orders ORDER BY id DESC LIMIT 1").fetchone()["status"], "CANCELLED")

    def test_existing_over_cap_positions_untouched(self):
        for s in ["SOL", "HYPE", "ETH", "BTC", "DOGE"]:
            self.add_pos("PERPS", s)
        self.flash.open("PERPS", self.req("SUI"))
        self.assertEqual(self.open_nonpred(), 5)
        self.assertEqual(len(self.skips("FLASH: max open positions (3) reached%")), 1)

    def test_brain_does_not_overqueue(self):
        for s in ["SOL", "HYPE", "ETH", "BTC", "DOGE"]:
            if self.brain.guards("PERPS", s) is None:
                db.publish(self.conn, "BRAIN", "flash.request", "PERPS", self.req(s))
        q = self.conn.execute("SELECT COUNT(*) n FROM queue_messages WHERE topic='flash.request'").fetchone()["n"]
        self.assertEqual(q, 3)
        self.assertIsNotNone(self.brain.guards("PERPS", "SOL"))  # duplicate queued symbol blocked
        self.assertIn("queued", self.brain.guards("MEMES", "SOL"))
        # FLASH handles them -> exactly 3 open, and slots free up only when positions close
        self.flash.step()
        self.assertEqual(self.open_nonpred(), 3)
        self.assertEqual(self.brain.inflight_entries(), [])
        self.assertIn("max open positions", self.brain.guards("PERPS", "SUI"))

    def test_brain_counts_resting_orders_and_partial_slots(self):
        self.add_pos("PERPS", "SOL")
        self.conn.execute("INSERT INTO orders (created_at, sleeve, symbol, side, limit_price, size_usd, status, updated_at)"
                          " VALUES (?,?,?,?,?,?,'OPEN',?)", (db.ts(), "PERPS", "HYPE", "LONG", 1.0, 10.0, db.ts()))
        self.assertIsNone(self.brain.guards("PERPS", "ETH"))
        db.publish(self.conn, "BRAIN", "flash.request", "PERPS", self.req("ETH"))
        self.assertIn("max open positions", self.brain.guards("PERPS", "BTC"))

    def test_risk_untouched(self):
        with open(os.path.join(BASE, "risk.py"), "rb") as f:
            h = hashlib.sha256(f.read()).hexdigest()
        self.assertEqual(h, RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
