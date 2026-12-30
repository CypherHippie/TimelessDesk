"""GB-26 audit fixes. Isolated temp SQLite DBs only; never touches db.sqlite."""
import hashlib
import os
import sys
import tempfile
import time
import unittest

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
TMP = tempfile.mkdtemp(prefix="gb26_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")

import db  # noqa: E402
import killswitch  # noqa: E402
import prediction  # noqa: E402
import chief  # noqa: E402
import dashboard  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def fresh(name):
    path = os.path.join(TMP, name + ".sqlite")
    if os.path.exists(path):
        os.remove(path)
    db.DB_PATH = path
    db.init_db()
    return db.connect()


def add_pos(conn, sym, side, entry, last, size, realized=0.0, frac=1.0, sleeve="PERPS", mode="PAPER"):
    cur = conn.execute(
        "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, last_price,"
        " remaining_frac, realized_usd, fees_usd, mode) VALUES (?,?,?,?,?,?,?,'OPEN',?,?,?,?,?)",
        (db.ts(), sleeve, sym, side, entry, entry * 0.95, size, last, frac, realized, 0.0, mode))
    return cur.lastrowid


def eq(conn):
    return db.state(conn)["equity_usd"]


class KillEquity(unittest.TestCase):
    def test_kill_updates_equity_and_rows(self):
        conn = fresh("kill")
        start = eq(conn)
        # entry fees already charged (realized_usd negative), like real fills
        add_pos(conn, "SOL", "LONG", 100.0, 103.0, 200.0, realized=-0.09)
        add_pos(conn, "ETH", "SHORT", 2000.0, 2040.0, 150.0, realized=-0.0675, frac=0.5)
        add_pos(conn, "HYPE", "LONG", 30.0, 29.0, 100.0, realized=-0.045)
        for p in conn.execute("SELECT * FROM positions").fetchall():
            conn.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd, mode)"
                         " VALUES (?,?,?,?, 'BUY', 'LIMIT_FILL', ?, ?, ?, 'PAPER')",
                         (db.ts(), p["id"], p["sleeve"], p["symbol"], p["entry_price"], p["size_usd"], -(p["realized_usd"] or 0)))
        conn.execute("UPDATE desk_state SET equity_usd=equity_usd-0.2025 WHERE id=1")
        before = eq(conn)
        killswitch.trigger(conn, "gb26 test")
        rows = conn.execute("SELECT * FROM positions ORDER BY id").fetchall()
        delta = 0.0
        for p in rows:
            self.assertEqual(p["status"], "CLOSED")
            self.assertEqual(p["remaining_frac"], 0)
            self.assertAlmostEqual(p["realized_usd"], p["pnl_usd"], places=9)
            t = conn.execute("SELECT * FROM trades WHERE position_id=? AND kind='KILL_MARKET_CLOSE'", (p["id"],)).fetchone()
            sgn = 1 if p["side"] == "LONG" else -1
            delta += sgn * (t["price"] / p["entry_price"] - 1.0) * t["size_usd"] - t["fee_usd"]
        self.assertAlmostEqual(eq(conn), before + delta, places=9)
        # ledger identity: equity == start + sum(closed pnl)
        tot = conn.execute("SELECT SUM(pnl_usd) FROM positions WHERE status='CLOSED'").fetchone()[0]
        self.assertAlmostEqual(eq(conn), start + tot, places=9)
        # dashboard equity curve now applies kill closes and ends at stored equity
        pts = dashboard.equity_curve(conn, eq(conn))
        kills = [p for p in pts if str(p["label"]).startswith("KILL_MARKET_CLOSE")]
        self.assertEqual(len(kills), 3)
        self.assertTrue(all(p["applied"] for p in kills))
        self.assertAlmostEqual(pts[-2]["equity"], eq(conn), places=6)
        conn.close()

    def test_kill_matches_flatten(self):
        res = {}
        for name, fn in (("k", lambda c: killswitch.trigger(c, "x")), ("f", lambda c: killswitch.flatten_all(c, "x"))):
            conn = fresh("cmp_" + name)
            add_pos(conn, "SOL", "LONG", 100.0, 97.0, 300.0, realized=-0.135)
            add_pos(conn, "BTC", "SHORT", 50000.0, 49000.0, 250.0, realized=-0.1125, frac=0.25)
            conn.execute("UPDATE desk_state SET equity_usd=equity_usd-0.2475 WHERE id=1")
            fn(conn)
            res[name] = (eq(conn), [tuple(r) for r in conn.execute(
                "SELECT symbol, status, pnl_usd, realized_usd, remaining_frac FROM positions ORDER BY id")])
            conn.close()
        self.assertAlmostEqual(res["k"][0], res["f"][0], places=9)
        self.assertEqual(res["k"][1], res["f"][1])
        for r in res["f"][1]:
            self.assertEqual(r[4], 0)
            self.assertAlmostEqual(r[2], r[3], places=9)

    def test_live_rows_do_not_move_paper_equity(self):
        conn = fresh("live")
        add_pos(conn, "SOL", "LONG", 100.0, 90.0, 100.0, mode="LIVE")
        before = eq(conn)
        killswitch.trigger(conn, "x")
        self.assertAlmostEqual(eq(conn), before, places=9)
        conn.close()


class PolyFees(unittest.TestCase):
    def test_close_records_exit_fee_once(self):
        conn = fresh("poly")
        entry_fee = 0.05
        cur = conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, last_price,"
            " remaining_frac, realized_usd, fees_usd, mode) VALUES (?, 'PREDICTION', 'BTC-15M-UP', 'LONG', 0.65, 0.45, 6.5,"
            " 'OPEN', 0.65, 1.0, ?, ?, 'PAPER')", (db.ts(), -entry_fee, entry_fee))
        pid = cur.lastrowid
        conn.execute("UPDATE desk_state SET equity_usd=equity_usd-? WHERE id=1", (entry_fee,))
        before = eq(conn)
        pos = conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        exit_px, fee = 0.45, 0.07
        realized = prediction.close_paper(conn, pos, exit_px, "stop loss (taker market sell)", fee)
        p = conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        gross = (exit_px / 0.65 - 1.0) * 6.5
        self.assertEqual(p["status"], "CLOSED")
        self.assertAlmostEqual(p["fees_usd"], entry_fee + fee, places=9)
        self.assertAlmostEqual(p["pnl_usd"], -entry_fee + gross - fee, places=9)
        self.assertAlmostEqual(realized, p["pnl_usd"], places=9)
        self.assertAlmostEqual(eq(conn), before + gross - fee, places=9)
        conn.close()


class Prune(unittest.TestCase):
    def _ins(self, conn, age_s):
        conn.execute("INSERT INTO queue_messages (created_at, sender, topic, sleeve, payload_json, processed, created_epoch)"
                     " VALUES (?,?,?,?,?,0,?)", (db.ts(), "T", "t.x", "DESK", "{}", time.time() - age_s))

    def test_prune_old_keeps_recent(self):
        conn = fresh("prune1")
        for _ in range(3000):
            self._ins(conn, 3 * 86400)   # 3 days old
        for _ in range(500):
            self._ins(conn, 60)          # recent
        r = db.prune_queue_messages(conn)
        self.assertEqual(r["before"], 3500)
        self.assertEqual(r["after"], 2000)   # newest 2000 kept (includes all 500 recent)
        recent = conn.execute("SELECT COUNT(*) FROM queue_messages WHERE created_epoch >= ?", (time.time() - 3600,)).fetchone()[0]
        self.assertEqual(recent, 500)
        conn.close()

    def test_prune_caps_and_protects_cursors(self):
        conn = fresh("prune2")
        for _ in range(12000):
            self._ins(conn, 60)
        conn.execute("INSERT INTO queue_cursors (consumer, last_id) VALUES ('SLOW', 1500)")
        r = db.prune_queue_messages(conn)
        self.assertEqual(r["after"], 10500)  # cannot delete past the slow consumer's cursor (id 1500)
        conn.execute("UPDATE queue_cursors SET last_id=11999 WHERE consumer='SLOW'")
        r = db.prune_queue_messages(conn)
        self.assertEqual(r["after"], 10000)
        self.assertEqual(conn.execute("SELECT MAX(id) FROM queue_messages").fetchone()[0], 12000)
        conn.close()

    def test_small_table_untouched(self):
        conn = fresh("prune3")
        for _ in range(100):
            self._ins(conn, 10 * 86400)
        r = db.prune_queue_messages(conn)
        self.assertEqual(r["deleted"], 0)
        self.assertEqual(r["after"], 100)
        conn.close()


class ChiefPoll(unittest.TestCase):
    def test_timeout_config(self):
        c, r = chief.Chief.POLL_HTTP_TIMEOUT
        self.assertGreaterEqual(c, 10)
        self.assertGreater(r, chief.Chief.POLL_LONG_POLL_SECONDS)
        self.assertEqual(tuple(chief.Chief.POLL_BACKOFF_SECONDS), (2, 5, 10, 15))

    def test_backoff_on_errors(self):
        import threading
        ch = chief.Chief.__new__(chief.Chief)
        ch._token = "x"
        ch.owner = "1"
        ch.offset = None
        ch._last_desc = ""
        logs = []
        ch._log = lambda m: logs.append(m)
        calls = []

        def fake_call(method, payload=None, timeout=None, errors=None):
            calls.append((payload.get("timeout"), timeout))
            errors.append("ConnectTimeout")
            return None
        ch._call = fake_call
        conn = fresh("chief")
        ch.poll(conn)
        self.assertEqual(calls[0], (15, (10, 30)))
        self.assertEqual(ch._poll_failures, 1)
        d1 = ch._poll_backoff_until - time.time()
        self.assertTrue(1.0 < d1 <= 2.0, d1)
        ch.poll(conn)               # still backing off: no new call
        self.assertEqual(len(calls), 1)
        for expect in (5, 10, 15, 15):
            ch._poll_backoff_until = 0
            ch.poll(conn)
            d = ch._poll_backoff_until - time.time()
            self.assertTrue(expect - 1 < d <= expect, (expect, d))
        self.assertEqual(len(logs), 1)  # repeated failures don't spam the log
        ch._poll_backoff_until = 0
        ch._call = lambda method, payload=None, timeout=None, errors=None: {"ok": True, "result": []}
        ch.poll(conn)
        self.assertEqual(ch._poll_failures, 0)
        conn.close()


class RiskUntouched(unittest.TestCase):
    def test_sha(self):
        with open(os.path.join(BASE, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
