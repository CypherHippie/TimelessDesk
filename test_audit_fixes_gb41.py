"""GB-41 audit fixes. Isolated temp SQLite DBs and temp dirs only; never touches db.sqlite."""
import hashlib
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
TMP = tempfile.mkdtemp(prefix="gb41_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")

import db  # noqa: E402
import chief  # noqa: E402
import supervisor  # noqa: E402
import dashboard  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def fresh(name):
    path = os.path.join(TMP, name + ".sqlite")
    if os.path.exists(path):
        os.remove(path)
    db.DB_PATH = path
    db.init_db()
    return db.connect()


def cur(conn, name):
    r = conn.execute("SELECT last_id FROM queue_cursors WHERE consumer=?", (name,)).fetchone()
    return None if r is None else r["last_id"]


def set_cur(conn, name, last):
    conn.execute("INSERT OR REPLACE INTO queue_cursors (consumer, last_id) VALUES (?,?)", (name, last))


def ins(conn, topic, age_s=60):
    return db.publish(conn, "T", topic, "DESK", {"t": topic}) if age_s == 0 else conn.execute(
        "INSERT INTO queue_messages (created_at, sender, topic, sleeve, payload_json, processed, created_epoch)"
        " VALUES (?,?,?,?,?,0,?)", (db.ts(), "T", topic, "DESK", "{}", time.time() - age_s)).lastrowid


class ConsumeAdvances(unittest.TestCase):
    def test_advances_when_no_topic_matches(self):
        conn = fresh("adv1")
        set_cur(conn, "CHIEF_ALERTS", 0)
        for _ in range(50):
            ins(conn, "hound.scan")
        mx = conn.execute("SELECT MAX(id) FROM queue_messages").fetchone()[0]
        got = db.consume(conn, "CHIEF_ALERTS", ["chief.alert"])
        self.assertEqual(got, [])
        self.assertEqual(cur(conn, "CHIEF_ALERTS"), mx)
        conn.close()

    def test_advances_past_trailing_non_matches(self):
        conn = fresh("adv2")
        set_cur(conn, "FLASH", 0)
        a = ins(conn, "flash.request")
        for _ in range(10):
            ins(conn, "echo.score")
        mx = conn.execute("SELECT MAX(id) FROM queue_messages").fetchone()[0]
        got = db.consume(conn, "FLASH", ["flash.request", "flash.exit"])
        self.assertEqual([m["id"] for m in got], [a])
        self.assertEqual(cur(conn, "FLASH"), mx)
        conn.close()

    def test_limit_never_skips_unread_matches(self):
        conn = fresh("adv3")
        set_cur(conn, "C", 0)
        ids = [ins(conn, "x.m") for _ in range(5)]
        ins(conn, "other")
        got = db.consume(conn, "C", ["x.m"], limit=2)
        self.assertEqual([m["id"] for m in got], ids[:2])
        self.assertEqual(cur(conn, "C"), ids[1])
        got = db.consume(conn, "C", ["x.m"], limit=2)
        self.assertEqual([m["id"] for m in got], ids[2:4])
        got = db.consume(conn, "C", ["x.m"], limit=2)
        self.assertEqual([m["id"] for m in got], ids[4:])
        mx = conn.execute("SELECT MAX(id) FROM queue_messages").fetchone()[0]
        self.assertEqual(cur(conn, "C"), mx)
        self.assertEqual(db.consume(conn, "C", ["x.m"], limit=2), [])
        conn.close()

    def test_prune_after_idle_consumer(self):
        conn = fresh("adv4")
        set_cur(conn, "CHIEF_ALERTS", 0)
        for _ in range(12000):
            ins(conn, "hound.scan")
        r = db.prune_queue_messages(conn)
        self.assertEqual(r["after"], 12000)  # cursor still at 0 protects everything
        db.consume(conn, "CHIEF_ALERTS", ["chief.alert"])
        r = db.prune_queue_messages(conn)
        self.assertEqual(r["after"], 10000)
        conn.close()


class ChiefCursors(unittest.TestCase):
    def test_alert_does_not_skip_approval(self):
        conn = fresh("chief1")
        set_cur(conn, "CHIEF_ALERTS", 0)
        set_cur(conn, "CHIEF_APPROVALS", 0)
        ap = db.publish(conn, "FLASH", "chief.approval", "PERPS", {"approval_id": 7})
        al = db.publish(conn, "MONITOR", "chief.alert", "DESK", {"text": "hi"})
        alerts = db.consume(conn, "CHIEF_ALERTS", ["chief.alert"])
        self.assertEqual([m["id"] for m in alerts], [al])
        approvals = db.consume(conn, "CHIEF_APPROVALS", ["chief.approval"])
        self.assertEqual([m["id"] for m in approvals], [ap])
        self.assertEqual(approvals[0]["payload"]["approval_id"], 7)
        conn.close()

    def test_approval_does_not_skip_alert(self):
        conn = fresh("chief2")
        set_cur(conn, "CHIEF_ALERTS", 0)
        set_cur(conn, "CHIEF_APPROVALS", 0)
        al = db.publish(conn, "MONITOR", "chief.alert", "DESK", {"text": "hi"})
        db.publish(conn, "FLASH", "chief.approval", "PERPS", {"approval_id": 8})
        db.consume(conn, "CHIEF_APPROVALS", ["chief.approval"])
        self.assertEqual([m["id"] for m in db.consume(conn, "CHIEF_ALERTS", ["chief.alert"])], [al])
        conn.close()

    def test_run_loop_uses_split_cursors(self):
        src = open(os.path.join(BASE, "chief.py"), encoding="utf-8").read()
        self.assertIn('db.consume(conn, "CHIEF_ALERTS", ["chief.alert"])', src)
        self.assertIn('db.consume(conn, "CHIEF_APPROVALS", ["chief.approval"])', src)
        self.assertNotIn('db.consume(conn, "CHIEF",', src)


class LegacyChiefMigration(unittest.TestCase):
    def _stuck(self, conn):
        first = None
        for _ in range(12000):
            i = ins(conn, "hound.scan", age_s=3600)
            first = first or i
        set_cur(conn, "CHIEF", first - 1)
        set_cur(conn, "FLASH", 10 ** 9)
        return first

    def test_legacy_pins_until_migrated(self):
        conn = fresh("mig1")
        self._stuck(conn)
        r = db.prune_queue_messages(conn)
        self.assertEqual(r["deleted"], 0)
        chief.migrate_chief_cursors(conn)
        self.assertIsNone(cur(conn, "CHIEF"))
        mx = conn.execute("SELECT MAX(id) FROM queue_messages").fetchone()[0]
        self.assertEqual(cur(conn, "CHIEF_ALERTS"), mx)   # old rows are 1h old: outside 5-min lookback
        self.assertEqual(cur(conn, "CHIEF_APPROVALS"), mx)
        r = db.prune_queue_messages(conn)
        self.assertEqual(r["after"], 10000)
        conn.close()

    def test_prune_drops_orphan_legacy_row(self):
        conn = fresh("mig2")
        self._stuck(conn)
        set_cur(conn, "CHIEF_ALERTS", 10 ** 9)
        self.assertEqual(db.prune_queue_messages(conn)["deleted"], 0)  # CHIEF_APPROVALS missing: keep legacy
        set_cur(conn, "CHIEF_APPROVALS", 10 ** 9)
        r = db.prune_queue_messages(conn)
        self.assertIsNone(cur(conn, "CHIEF"))
        self.assertEqual(r["after"], 10000)
        conn.close()

    def test_recent_messages_still_seen_after_migration(self):
        conn = fresh("mig3")
        set_cur(conn, "CHIEF", 0)
        ins(conn, "hound.scan", age_s=3600)
        ap = db.publish(conn, "FLASH", "chief.approval", "PERPS", {"approval_id": 9})
        chief.migrate_chief_cursors(conn)
        got = db.consume(conn, "CHIEF_APPROVALS", ["chief.approval"])
        self.assertEqual([m["id"] for m in got], [ap])
        conn.close()

    def test_migration_idempotent(self):
        conn = fresh("mig4")
        chief.migrate_chief_cursors(conn)
        set_cur(conn, "CHIEF_ALERTS", 5)
        chief.migrate_chief_cursors(conn)
        self.assertEqual(cur(conn, "CHIEF_ALERTS"), 5)
        self.assertIsNone(cur(conn, "CHIEF"))
        conn.close()


class HoldLabel(unittest.TestCase):
    def _snap(self):
        return {"opens": [
            {"sleeve": "PREDICTION", "symbol": "poly-btc-updown-15m [UP]", "question": "BTC up?", "side": "LONG",
             "entry_price": 0.75, "last_price": 0.80, "stop_price": 0.60, "size_usd": 10.0, "opened_at": db.ts()},
            {"sleeve": "PERPS", "symbol": "SOL", "side": "LONG", "entry_price": 100.0, "last_price": 101.0,
             "stop_price": 95.0, "size_usd": 50.0, "margin_usd": 10.0, "opened_at": db.ts()},
        ]}

    def test_hold_label_when_on(self):
        with mock.patch.object(chief, "poly_hold_to_expiry", return_value=True):
            txt = chief.build_positions(self._snap())
        self.assertIn("HOLD TO EXPIRY ($1.00 / $0.00)", txt)
        self.assertNotIn("take-profit", txt)
        self.assertIn("TP tiers hit", txt)  # perps unchanged

    def test_old_label_when_off(self):
        with mock.patch.object(chief, "poly_hold_to_expiry", return_value=False):
            txt = chief.build_positions(self._snap())
        self.assertIn("take-profit", txt)
        self.assertNotIn("HOLD TO EXPIRY", txt)

    def test_flag_matches_source(self):
        import re
        src = open(os.path.join(BASE, "prediction_poly.py"), encoding="utf-8").read()
        m = re.search(r"^HOLD_TO_EXPIRY\s*=\s*(True|False)", src, re.M)
        self.assertEqual(chief.poly_hold_to_expiry(), bool(m) and m.group(1) == "True")


class PlannedRestart(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sup_", dir=TMP)
        self.events = []

    def _child(self):
        ch = supervisor.Child("desk.py", "desk.py", "desk.pid", "desk.stdout.log")
        ch.pidfile = os.path.join(self.dir, "desk.pid")
        ch.logfile = os.path.join(self.dir, "desk.stdout.log")
        return ch

    def _restart(self, ch):
        fake = mock.Mock()
        fake.pid = 4242
        with mock.patch.object(supervisor.subprocess, "Popen", return_value=fake), \
                mock.patch.object(supervisor, "log"), \
                mock.patch.object(supervisor, "db_event", side_effect=lambda k, d: self.events.append(k)), \
                mock.patch.object(supervisor, "BASE", self.dir):
            ch.start()   # first start
            ch.start()   # restart

    def test_real_crash(self):
        self._restart(self._child())
        self.assertEqual(self.events, ["RESTART_AFTER_CRASH"])

    def test_planned_per_child_marker_consumed(self):
        p = os.path.join(self.dir, "planned_restart_desk.py.flag")
        open(p, "w").close()
        self._restart(self._child())
        self.assertEqual(self.events, ["RESTART_PLANNED"])
        self.assertFalse(os.path.exists(p))

    def test_planned_shared_marker(self):
        open(os.path.join(self.dir, "planned_restart.flag"), "w").close()
        self._restart(self._child())
        ch2 = supervisor.Child("dashboard.py", "dashboard.py", "dashboard.pid", "d.log")
        ch2.pidfile = os.path.join(self.dir, "dashboard.pid")
        ch2.logfile = os.path.join(self.dir, "d.log")
        self._restart(ch2)
        self.assertEqual(self.events, ["RESTART_PLANNED", "RESTART_PLANNED"])

    def test_stale_marker_is_crash(self):
        p = os.path.join(self.dir, "planned_restart_desk.py.flag")
        open(p, "w").close()
        old = time.time() - 600
        os.utime(p, (old, old))
        self._restart(self._child())
        self.assertEqual(self.events, ["RESTART_AFTER_CRASH"])
        self.assertFalse(os.path.exists(p))

    def test_other_child_marker_ignored(self):
        open(os.path.join(self.dir, "planned_restart_dashboard.py.flag"), "w").close()
        self._restart(self._child())
        self.assertEqual(self.events, ["RESTART_AFTER_CRASH"])


class ClosedTotal(unittest.TestCase):
    def test_state_exposes_total_and_ui_uses_it(self):
        conn = fresh("closed")
        for i in range(45):
            conn.execute("INSERT INTO positions (opened_at, closed_at, sleeve, symbol, side, entry_price, stop_price,"
                         " size_usd, status, last_price, remaining_frac, realized_usd, fees_usd, pnl_usd, mode)"
                         " VALUES (?,?, 'PERPS', 'SOL', 'LONG', 100, 95, 10, 'CLOSED', 101, 0, 0.1, 0, 0.1, 'PAPER')",
                         (db.ts(), db.ts()))
        conn.close()
        st = dashboard.build_state() if hasattr(dashboard, "build_state") else None
        if st is None:
            names = [n for n in dir(dashboard) if n.startswith("build") or n.endswith("state")]
            self.fail("no state builder found: %s" % names)
        self.assertEqual(len(st["closed_positions"]), 30)
        self.assertEqual(st["counts"]["closed_positions_total"], 45)
        src = open(os.path.join(BASE, "dashboard.py"), encoding="utf-8").read()
        self.assertIn("<span>Closed Trades</span><b>'+esc(closedTotal(j))", src)
        self.assertIn("c.closed_positions_total", src)
        self.assertNotIn("<span>Closed Trades</span><b>'+esc((j.closed_positions||[]).length)", src)


class RiskUntouched(unittest.TestCase):
    def test_sha(self):
        with open(os.path.join(BASE, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
