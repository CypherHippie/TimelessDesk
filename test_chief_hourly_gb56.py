"""GB-56 unit tests: hourly daytime Telegram status report (08:00-22:00 CST inclusive).
Offline (Telegram send is stubbed), temp DB only."""
import os, sys, tempfile, time, unittest
from datetime import datetime

SRC = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb56_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
for k in ("CHIEF_HOURLY_ENABLED", "CHIEF_HOURLY_START_HOUR", "CHIEF_HOURLY_END_HOUR"):
    os.environ.pop(k, None)

import hashlib, json  # noqa: E402
import db  # noqa: E402
db.init_db()
import chief  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def at(h, m=0, d=24):
    return datetime(2026, 12, d, h, m, tzinfo=db.TZ)


class FakeChief(chief.Chief):
    def __init__(self, ok=True):
        import threading
        super().__init__(threading.Event())
        self.sent = []
        self.ok = ok

    def send(self, text, keyboard=False, html_mode=False, markup=None):
        self.sent.append({"text": text, "html_mode": html_mode, "markup": markup})
        return self.ok


def last_slot(conn):
    return conn.execute("SELECT last_hourly_report FROM desk_state WHERE id=1").fetchone()[0]


def hourly_events(conn):
    return [r[0] for r in conn.execute("SELECT detail FROM events WHERE kind='HOURLY_REPORT' ORDER BY id")]


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        chief.migrate_chief_cursors(self.conn)
        self.conn.execute("UPDATE desk_state SET last_hourly_report=NULL WHERE id=1")
        self.conn.execute("DELETE FROM events WHERE kind='HOURLY_REPORT'")
        for k in ("CHIEF_HOURLY_ENABLED", "CHIEF_HOURLY_START_HOUR", "CHIEF_HOURLY_END_HOUR"):
            os.environ.pop(k, None)


class TestWindow(Base):
    def test_defaults(self):
        self.assertEqual(chief.hourly_settings(), (True, 8, 22))

    def test_window_hours(self):
        cases = [((7, 59), False), ((8, 0), True), ((15, 0), True), ((22, 0), True),
                 ((22, 59), True), ((23, 0), False), ((0, 0), False), ((3, 30), False)]
        for (h, m), want in cases:
            self.assertEqual(chief.hourly_due(at(h, m), None), want, "%02d:%02d" % (h, m))

    def test_scheduler_window(self):
        for (h, m), want in [((7, 59), False), ((8, 0), True), ((15, 0), True), ((22, 0), True), ((23, 0), False)]:
            self.conn.execute("UPDATE desk_state SET last_hourly_report=NULL WHERE id=1")
            c = FakeChief()
            self.assertEqual(c.maybe_send_hourly(self.conn, at(h, m)), want, "%02d:%02d" % (h, m))
            self.assertEqual(len(c.sent), 1 if want else 0)

    def test_disabled(self):
        os.environ["CHIEF_HOURLY_ENABLED"] = "0"
        self.assertFalse(chief.hourly_settings()[0])
        c = FakeChief()
        for h in (8, 15, 22):
            self.assertFalse(c.maybe_send_hourly(self.conn, at(h)))
        self.assertEqual(c.sent, [])
        self.assertIsNone(last_slot(self.conn))

    def test_custom_window(self):
        os.environ["CHIEF_HOURLY_START_HOUR"] = "10"
        os.environ["CHIEF_HOURLY_END_HOUR"] = "12"
        c = FakeChief()
        self.assertFalse(c.maybe_send_hourly(self.conn, at(9)))
        self.assertTrue(c.maybe_send_hourly(self.conn, at(12, 30)))
        self.assertFalse(c.maybe_send_hourly(self.conn, at(13)))


class TestDedup(Base):
    def test_same_hour_once_across_restart(self):
        c1 = FakeChief()
        self.assertTrue(c1.maybe_send_hourly(self.conn, at(20, 1)))
        self.assertFalse(c1.maybe_send_hourly(self.conn, at(20, 30)))
        self.assertEqual(last_slot(self.conn), "2026-12-24 20")
        c2 = FakeChief()  # fresh instance = desk restart
        self.assertFalse(c2.maybe_send_hourly(self.conn, at(20, 45)))
        self.assertEqual(len(c1.sent) + len(c2.sent), 1)
        self.assertEqual(hourly_events(self.conn), ["sent 2026-12-24 20"])
        # next hour fires again
        self.assertTrue(c2.maybe_send_hourly(self.conn, at(21, 0)))
        self.assertEqual(last_slot(self.conn), "2026-12-24 21")
        # same hour next day fires
        self.assertTrue(c2.maybe_send_hourly(self.conn, at(20, 0, d=25)))
        self.assertEqual(last_slot(self.conn), "2026-12-25 20")

    def test_send_uses_html_and_keyboard(self):
        c = FakeChief()
        c.maybe_send_hourly(self.conn, at(20))
        self.assertTrue(c.sent[0]["html_mode"])
        self.assertEqual(c.sent[0]["markup"], chief.status_keyboard())
        self.assertIn("HOURLY STATUS", c.sent[0]["text"])

    def test_failed_send_keeps_slot_and_cools_down(self):
        c = FakeChief(ok=False)
        self.assertFalse(c.maybe_send_hourly(self.conn, at(20)))
        self.assertIsNone(last_slot(self.conn))
        self.assertEqual(hourly_events(self.conn), [])
        c.ok = True
        self.assertFalse(c.maybe_send_hourly(self.conn, at(20)))  # within 60s cooldown
        self.assertEqual(len(c.sent), 1)
        c._hourly_retry_until = time.time() - 1
        self.assertTrue(c.maybe_send_hourly(self.conn, at(20)))
        self.assertEqual(last_slot(self.conn), "2026-12-24 20")


class TestMigration(Base):
    def test_idempotent_and_compatible(self):
        chief.migrate_chief_cursors(self.conn)
        chief.migrate_chief_cursors(self.conn)
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(desk_state)")]
        self.assertEqual(cols.count("last_hourly_report"), 1)
        for col in ("last_morning_report", "equity_usd", "live_max_usd", "mode"):
            self.assertIn(col, cols)
        self.assertEqual(self.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")


class TestReport(Base):
    def _seed(self):
        c = self.conn
        c.execute("DELETE FROM positions")
        c.execute("UPDATE desk_state SET mode='PAPER', live_max_usd=0, kill_switch=0, equity_usd=1369.55,"
                  " day_start_equity=1301.66, consecutive_losses=0 WHERE id=1")
        today = db.now_local().strftime("%Y-%m-%d")
        rows = [
            ("PERPS", "SOL", "SHORT", "CLOSED", 5.0, today + " 10:00:00 UTC-6"),
            ("PERPS", "A<B&C", "LONG", "CLOSED", -2.0, today + " 11:00:00 UTC-6"),
            ("PREDICTION", "poly-ETH-15M-UP", "LONG", "CLOSED", 3.06, today + " 19:45:04 UTC-6"),
        ]
        for s, sym, side, st, pnl, ca in rows:
            c.execute("INSERT INTO positions (sleeve, symbol, side, status, pnl_usd, closed_at, opened_at,"
                      " entry_price, size_usd, mode, stop_price) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                      (s, sym, side, st, pnl, ca, today + " 09:00:00 UTC-6", 1.0, 100.0, "PAPER"))
        c.execute("INSERT INTO positions (sleeve, symbol, side, status, opened_at, entry_price, last_price,"
                  " size_usd, mode, stop_price) VALUES ('PERPS','ETH','SHORT','OPEN',?,1531.0,1568.3,476.0,'PAPER',0)",
                  (today + " 12:00:00 UTC-6",))
        now = time.time()
        for a in chief.AGENT_ORDER:
            c.execute("INSERT OR REPLACE INTO agent_heartbeats (agent, last_beat, last_beat_epoch, status, detail)"
                      " VALUES (?,?,?,?,?)", (a, db.ts(), now, "OK", ""))
        with open(os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"], "w") as f:
            json.dump({"ts": now, "markets_count": 12, "aligned_count": 3, "vetoed_count": 1,
                       "markets": [{"tf": t} for t in ("15m", "1h", "4h") for _ in range(4)]}, f)

    def test_report_contents(self):
        self._seed()
        txt = chief.build_hourly(chief.snapshot(), at(20, 5))
        self.assertIn("⏱ <b>TIMELESS DESK · HOURLY STATUS</b> · 20:05 CST", txt)
        self.assertIn("Mode <b>PAPER</b>", txt)
        self.assertIn("LIVE_MAX_USD <b>$0.00</b>", txt)
        self.assertIn("Kill switch <b>OFF ✅</b>", txt)
        self.assertIn("<b>10/10</b> OK", txt)
        self.assertIn("Equity <b>$1,369.55</b>", txt)
        self.assertIn("+$67.89", txt)
        self.assertIn("Closed today: <b>3</b> · 2W / 1L", txt)
        self.assertIn("Perps: 1W / 1L", txt)
        self.assertIn("Polymarket: 1W / 0L", txt)
        self.assertIn("<b>#", txt)
        self.assertIn("ETH SHORT", txt)
        self.assertIn("-$11.60", txt)  # (1531/1568.3-1)*476 short -> loss
        self.assertIn("poly-ETH-15M-UP", txt)
        self.assertIn("<b>12</b> live markets (15M 4 / 1H 4 / 4H 4)", txt)
        self.assertLess(len(txt), chief.TG_LIMIT)
        # escaping: raw '<' / '&' from data must be escaped
        self.assertIn("A&lt;B&amp;C", txt)
        self.assertNotIn("A<B&C", txt)

    def test_method_and_missing_snapshot_file(self):
        self._seed()
        try:
            os.remove(os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"])
        except OSError:
            pass
        c = FakeChief()
        txt = c.hourly_report(self.conn)
        self.assertIn("HOURLY STATUS", txt)
        self.assertIn("Polymarket 15M/1H/4H", txt)
        self.assertLess(len(txt), chief.TG_LIMIT)

    def test_hourly_command(self):
        self._seed()
        c = FakeChief()
        c.handle_text(self.conn, "/hourly")
        self.assertEqual(len(c.sent), 1)
        self.assertIn("HOURLY STATUS", c.sent[0]["text"])
        self.assertEqual(c.sent[0]["markup"], chief.status_keyboard())


class TestSafety(unittest.TestCase):
    def test_risk_unchanged(self):
        with open(os.path.join(SRC, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)

    def test_chief_never_logs_token(self):
        with open(os.path.join(SRC, "chief.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("print(self._token", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
