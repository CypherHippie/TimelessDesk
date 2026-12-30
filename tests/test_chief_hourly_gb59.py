"""GB-59 unit tests: hourly Telegram report health & bug-watch checks.
Offline (Telegram send is stubbed, dashboard HTTP and power status mocked), temp DB only."""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not os.path.exists(os.path.join(SRC, "chief.py")):
    SRC = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb59_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")

import db  # noqa: E402
db.init_db()
import chief  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S") + " UTC-6"


def now():
    return db.now_local()


class FakeChief(chief.Chief):
    def __init__(self):
        import threading
        super().__init__(threading.Event())
        self.sent = []

    def send(self, text, keyboard=False, html_mode=False, markup=None):
        self.sent.append(text)
        return True


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        chief.migrate_chief_cursors(self.conn)
        c = self.conn
        for t in ("positions", "decisions", "events", "lessons", "trades", "paper_nights",
                  "prediction_poly_positions", "prediction_poly_orders"):
            try:
                c.execute("DELETE FROM " + t)
            except Exception:
                pass
        c.execute("UPDATE desk_state SET mode='PAPER', live_max_usd=0, kill_switch=0, equity_usd=1333.23,"
                  " day_start_equity=1310.39, consecutive_losses=1, pause_until=NULL, market_mode='NORMAL' WHERE id=1")
        c.execute("UPDATE desk_state SET last_hourly_report=NULL WHERE id=1")
        n = time.time()
        for a in chief.AGENT_ORDER:
            c.execute("INSERT OR REPLACE INTO agent_heartbeats (agent, last_beat, last_beat_epoch, status, detail)"
                      " VALUES (?,?,?,?,?)", (a, db.ts(), n, "OK", ""))
        self.patches = [
            mock.patch.object(chief, "_gb59_dashboard", return_value={"code": 200, "ms": 14}),
            mock.patch.object(chief, "_gb59_power", return_value={"na": False, "ac": 1, "pct": 98, "no_battery": False}),
        ]
        for p in self.patches:
            p.start()
        self.conn.execute("CREATE TABLE IF NOT EXISTS prediction_poly_positions (position_id INTEGER PRIMARY KEY,"
                          " slug TEXT, coin TEXT, timeframe TEXT, direction TEXT, start_ts REAL, end_ts REAL, created_at TEXT)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS prediction_poly_orders (id INTEGER PRIMARY KEY, timeframe TEXT, status TEXT)")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.conn.close()

    def report(self):
        return chief.build_hourly(chief.snapshot())

    def decide(self, dt, sleeve="PERPS", action="SKIP", reason="x", symbol="SOL"):
        self.conn.execute("INSERT INTO decisions (created_at, sleeve, symbol, action, reason) VALUES (?,?,?,?,?)",
                          (fmt(dt), sleeve, symbol, action, reason))

    def pos(self, sleeve, symbol, side, status, pnl=None, opened=None, closed=None, size=100.0, exit_reason=None):
        cur = self.conn.execute(
            "INSERT INTO positions (sleeve, symbol, side, status, pnl_usd, opened_at, closed_at, entry_price,"
            " size_usd, mode, stop_price, exit_reason) VALUES (?,?,?,?,?,?,?,?,?,?,0,?)",
            (sleeve, symbol, side, status, pnl, fmt(opened or now()), fmt(closed) if closed else None, 1.0, size,
             "PAPER", exit_reason))
        return cur.lastrowid


class TestHealthLocks(Base):
    def test_agents_and_locks_ok(self):
        txt = self.report()
        self.assertIn("<b>10/10</b> OK", txt)
        self.assertIn("risk.py <b>OK ✅</b>", txt)
        self.assertIn("DB <b>OK ✅</b>", txt)
        self.assertIn("Dashboard: <b>200</b> · 14 ms ✅", txt)
        self.assertIn("Locks: LIVE_MAX_USD $0.00 · Poly live OFF ✅", txt)

    def test_risk_mismatch_flagged(self):
        with mock.patch.object(chief, "_gb59_risk_sha", return_value="deadbeef"):
            self.assertIn("risk.py <b>MISMATCH 🚨</b>", self.report())

    def test_dashboard_down(self):
        with mock.patch.object(chief, "_gb59_dashboard", return_value={"code": None, "ms": 2001, "err": "URLError"}):
            self.assertIn("Dashboard: <b>no reply</b> ⚠️ (URLError)", self.report())

    def test_dashboard_real_call_refused_is_safe(self):
        # nothing listens on this port -> error dict, no exception, bounded by the 2s timeout
        t0 = time.time()
        r = chief._gb59_dashboard.__wrapped__("http://127.0.0.1:9/api/state", 2.0) \
            if hasattr(chief._gb59_dashboard, "__wrapped__") else None
        if r is None:
            self.patches[0].stop()
            try:
                r = chief._gb59_dashboard("http://127.0.0.1:9/api/state", 2.0)
            finally:
                self.patches[0].start()
        self.assertIsNone(r["code"])
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(chief.GB59_DASH_TIMEOUT_S, 2.0)

    def test_quick_check_error(self):
        with mock.patch.object(chief, "_gb59_quick_check", side_effect=RuntimeError("boom")):
            txt = self.report()
        self.assertIn("DB <b>unknown</b>", txt)
        self.assertIn("HOURLY STATUS", txt)


class TestPower(Base):
    def test_linux_na(self):
        self.patches[1].stop()
        try:
            if os.name != "nt":
                self.assertEqual(chief._gb59_power(), {"na": True})
                self.assertIn("Power: N/A (not Windows)", self.report())
        finally:
            self.patches[1].start()

    def _fake_ctypes(self, ac, pct, flag=0, ok=1):
        import ctypes as real

        class K:
            @staticmethod
            def GetSystemPowerStatus(ref):
                s = ref._obj
                s.ACLineStatus = ac
                s.BatteryLifePercent = pct
                s.BatteryFlag = flag
                return ok

        class W:
            kernel32 = K()
        fake = mock.MagicMock()
        fake.Structure = real.Structure
        fake.c_byte = real.c_byte
        fake.c_ulong = real.c_ulong
        fake.byref = real.byref
        fake.windll = W()
        return fake

    def _power_with(self, fake):
        self.patches[1].stop()
        try:
            with mock.patch.dict(sys.modules, {"ctypes": fake}), mock.patch.object(chief.os, "name", "nt"):
                return chief._gb59_power(), self.report()
        finally:
            self.patches[1].start()

    def test_windows_ac_mocked(self):
        p, txt = self._power_with(self._fake_ctypes(1, 98))
        self.assertEqual(p["ac"], 1)
        self.assertEqual(p["pct"], 98)
        self.assertIn("Power: <b>AC · battery 98%</b> ✅", txt)

    def test_windows_on_battery_low(self):
        p, txt = self._power_with(self._fake_ctypes(0, 22))
        self.assertIn("Power: <b>BATTERY 22%</b> ⚠️ LOW BATTERY", txt)

    def test_windows_on_battery_ok_still_flagged_unplugged(self):
        p, txt = self._power_with(self._fake_ctypes(0, 80))
        self.assertIn("BATTERY 80%</b> ⚠️ LOW BATTERY", txt)

    def test_windows_call_fails(self):
        self.patches[1].stop()
        try:
            with mock.patch.object(chief, "_gb59_power", side_effect=OSError("wmi")):
                self.assertIn("Power: unknown", self.report())
        finally:
            self.patches[1].start()


class TestGapSoak(Base):
    def test_no_gap(self):
        n = now()
        for i in range(30):
            self.decide(n - timedelta(minutes=i * 10))
        txt = self.report()
        self.assertIn("Gap 24h: No gaps ✅", txt)

    def test_big_gap_flagged(self):
        n = now()
        self.decide(n - timedelta(hours=6))
        self.decide(n - timedelta(hours=6) + timedelta(minutes=1))
        # 4h37m freeze
        self.decide(n - timedelta(hours=6) + timedelta(minutes=1) + timedelta(hours=4, minutes=37))
        t = n - timedelta(hours=1)
        while t < n:
            self.decide(t)
            t += timedelta(minutes=5)
        self.decide(n)
        txt = self.report()
        self.assertIn("Gap 24h: <b>4h37m</b> ⚠️", txt)

    def test_gap_error(self):
        with mock.patch.object(chief, "_gb59_gap", side_effect=ValueError):
            self.assertIn("Gap 24h: unknown", self.report())

    def test_soak_and_crash_restarts(self):
        c = self.conn
        c.execute("INSERT INTO paper_nights (night, started_at, clean) VALUES ('2026-12-23', '2026-12-23 20:00:00 UTC-6', 1)")
        c.execute("INSERT INTO paper_nights (night, started_at, clean) VALUES ('2026-12-24', '2026-12-24 20:00:00 UTC-6', 0)")
        n = now()
        for d, k in (("desk.py", "RESTART_AFTER_CRASH"), ("dashboard.py", "RESTART_AFTER_CRASH"),
                     ("desk.py", "RESTART_AFTER_CRASH")):
            c.execute("INSERT INTO events (created_at, kind, detail) VALUES (?,?,?)",
                      (fmt(n - timedelta(hours=2)), k, d + " restarted pid=1"))
        c.execute("INSERT INTO events (created_at, kind, detail) VALUES (?,?,?)",
                  (fmt(n - timedelta(hours=30)), "RESTART_AFTER_CRASH", "desk.py restarted pid=1"))
        txt = self.report()
        self.assertIn("Clean PAPER nights: <b>1/3</b> · last night 12-24 not clean", txt)
        self.assertIn("Crash restarts 24h: <b>3</b> (desk 2 · dash 1) ⚠️", txt)


class TestGuardrailsCooldowns(Base):
    def test_guardrails_summary(self):
        txt = self.report()
        self.assertIn("Daily +1.74%", txt)
        self.assertIn("7d ", txt)
        self.assertIn("DD ", txt)
        self.assertIn("Losses 1/3", txt)
        self.assertIn("Largest pos ", txt)
        self.assertIn("Tripped: <b>none ✅</b>", txt)

    def test_guardrail_tripped(self):
        self.conn.execute("UPDATE desk_state SET consecutive_losses=3 WHERE id=1")
        self.pos("PERPS", "ETH", "LONG", "OPEN", size=900.0)
        txt = self.report()
        self.assertIn("Loss streak", txt.split("Tripped:")[1].split("\n")[0])
        self.assertIn("Largest position", txt.split("Tripped:")[1].split("\n")[0])

    def test_guardrails_error(self):
        with mock.patch.object(chief, "_gb59_guardrails", side_effect=KeyError):
            self.assertIn("Guardrails: unknown", self.report())

    def test_no_cooldowns(self):
        self.assertIn("Cooldowns: None active ✅", self.report())

    def test_active_cooldowns(self):
        n = time.time()
        self.conn.execute("INSERT INTO lessons (created_at, sleeve, symbol, lesson, check_rule) VALUES (?,?,?,?,?)",
                          (db.ts(), "PERPS", "DOGE", "loss", "perps_cooldown:DOGE:SHORT:%.0f:%.0f" % (n + 3600, n)))
        self.conn.execute("INSERT INTO lessons (created_at, sleeve, symbol, lesson, check_rule) VALUES (?,?,?,?,?)",
                          (db.ts(), "PERPS", "SOL", "loss", "perps_cooldown:SOL:LONG:%.0f:%.0f" % (n - 10, n - 7200)))
        self.pos("PREDICTION", "poly-ETH-15M-UP", "LONG", "CLOSED", pnl=-3.0, closed=now() - timedelta(minutes=20))
        self.pos("PREDICTION", "poly-SOL-1H-UP", "LONG", "CLOSED", pnl=-3.0, closed=now() - timedelta(hours=3))
        txt = self.report()
        self.assertIn("Cooldowns: <b>2 active</b>", txt)
        self.assertIn("PERPS DOGE SHORT", txt)
        self.assertIn("POLY ETH loss", txt)
        self.assertNotIn("SOL LONG", txt)
        self.assertNotIn("POLY SOL loss", txt)

    def test_protection_counts(self):
        n = now()
        today = n.strftime("%Y-%m-%d")
        self.decide(n, "PREDICTION", "SKIP", "Polymarket 1h loss cooldown on ETH (46m left)")
        self.decide(n, "PERPS", "SKIP", "SKIP: lesson #92 cooldown SHORT DOGE until 05:54 UTC-6")
        self.decide(n - timedelta(hours=26), "PERPS", "SKIP", "SKIP: lesson #1 cooldown SHORT DOGE")
        self.decide(n, "PREDICTION", "SKIP", "Polymarket SKIP: CLOB pressure veto: UP vs book pressure -0.64")
        self.pos("PERPS", "ETH", "SHORT", "CLOSED", pnl=-16.65, closed=n, exit_reason="ALARM: blind for 5.1s > 5s")
        self.pos("PERPS", "SOL", "SHORT", "CLOSED", pnl=-1, closed=n - timedelta(hours=30),
                 exit_reason="ALARM: blind for 9.8s > 5s")
        txt = self.report()
        self.assertIn("Cooldown skips 2 / 2 · CLOB vetoes 1 / 1", txt)
        self.assertIn("Blind-feed exits 1 / 1 ⚠️", txt)


class TestPolyAndSync(Base):
    def _poly(self, pid, end_epoch):
        self.conn.execute("INSERT INTO prediction_poly_positions (position_id, slug, coin, timeframe, direction,"
                          " start_ts, end_ts, created_at) VALUES (?,?,?,?,?,?,?,?)",
                          (pid, "s", "ETH", "15m", "Up", end_epoch - 900, end_epoch, db.ts()))

    def test_timeframes_and_4h_zero_fills(self):
        n = now()
        self.pos("PREDICTION", "poly-ETH-15M-UP", "LONG", "CLOSED", pnl=3.0, closed=n)
        self.pos("PREDICTION", "poly-SOL-15M-UP", "LONG", "CLOSED", pnl=-2.0, closed=n)
        self.pos("PREDICTION", "poly-BTC-1H-DOWN", "LONG", "CLOSED", pnl=4.5, closed=n)
        self.decide(n, "PREDICTION", "SCAN", "Polymarket 15m/1h/4h crypto: 12 markets scanned")
        txt = self.report()
        self.assertIn("15M: 2 closed · 1W/1L · +$1.00", txt)
        self.assertIn("1H: 1 closed · 1W/0L · +$4.50", txt)
        self.assertIn("4H: no closed trades", txt)
        self.assertIn("4H status: scans today 1", txt)
        self.assertIn("4H still 0 fills", txt)

    def test_settlement_lag(self):
        n = now()
        for lag in (30, 150, 222):
            end = n - timedelta(hours=1)
            pid = self.pos("PREDICTION", "poly-ETH-15M-UP", "LONG", "CLOSED", pnl=1.0,
                           closed=end + timedelta(seconds=lag),
                           exit_reason="Polymarket window settled -> $1.00 (Polymarket resolution), fee 0")
            self._poly(pid, end.timestamp())
        txt = self.report()
        self.assertRegex(txt, r"max <b>22[12]s</b>")
        self.assertIn("&gt;120s: <b>2</b> ⚠️", txt)

    def test_stuck_positions(self):
        self.assertIn("Stuck/orphan: OK ✅", self.report())
        n = now()
        pid = self.pos("PREDICTION", "poly-ETH-15M-UP", "LONG", "OPEN", opened=n - timedelta(hours=2))
        self._poly(pid, (n - timedelta(hours=1)).timestamp())
        self.conn.execute("INSERT INTO positions (sleeve, symbol, side, status, opened_at, closed_at, entry_price,"
                          " size_usd, mode, stop_price) VALUES ('PERPS','SOL','LONG','OPEN',?,?,1,10,'PAPER',0)",
                          (fmt(n), fmt(n)))
        txt = self.report()
        self.assertIn("Stuck/orphan: <b>2</b> ⚠️", txt)


class TestSyncDiskExpiry(Base):
    def test_brief_disk(self):
        txt = self.report()
        self.assertIn("Brief: <b>", txt)
        self.assertIn("Disk ", txt)

    def test_disk_low_flag(self):
        with mock.patch.object(chief, "_gb59_disk", return_value={"free_gb": 9.5, "root": "C:"}):
            self.assertIn("Disk C: free: <b>9.5 GB</b> ⚠️ LOW", self.report())

    def test_expiry_dynamic_from_readiness(self):
        exp = time.time() + 30 * 3600
        rd = {"checked_epoch": time.time(), "account_summary": {"api_agent": {
            "name": "timeless.desk", "valid_until_ms": exp * 1000, "valid_until_local": "2026-12-26 20:48:20 UTC-6"}}}
        self.conn.execute("UPDATE desk_state SET live_readiness_json=? WHERE id=1", (json.dumps(rd),))
        txt = self.report()
        self.assertIn("HL API <code>timeless.desk</code>: <b>30.0h left</b> ⚠️", txt)
        rd["account_summary"]["api_agent"]["valid_until_ms"] = (time.time() + 100 * 3600) * 1000
        self.conn.execute("UPDATE desk_state SET live_readiness_json=? WHERE id=1", (json.dumps(rd),))
        txt = self.report()
        self.assertIn("until 2026-12-26 20:48 ✅", txt)
        self.assertNotIn("h left</b>", txt)

    def test_expiry_missing(self):
        self.conn.execute("UPDATE desk_state SET live_readiness_json=NULL WHERE id=1")
        self.assertIn("HL API agent expiry: unknown", self.report())


class TestResilience(Base):
    def test_every_check_failing_still_reports(self):
        names = ["_gb59_risk_sha", "_gb59_quick_check", "_gb59_dashboard", "_gb59_power", "_gb59_gap", "_gb59_soak",
                 "_gb59_guardrails", "_gb59_cooldowns", "_gb59_protection", "_gb59_poly_tf", "_gb59_settle_lag",
                 "_gb59_stuck", "_gb59_brief", "_gb59_disk", "_gb59_api_expiry"]
        ps = [mock.patch.object(chief, nm, side_effect=RuntimeError("x")) for nm in names]
        for p in ps:
            p.start()
        try:
            txt = self.report()
        finally:
            for p in ps:
                p.stop()
        self.assertIn("HOURLY STATUS", txt)
        self.assertIn("Equity <b>$1,333.23</b>", txt)
        for s in ("risk.py <b>unknown</b>", "DB <b>unknown</b>", "Dashboard: unknown", "Power: unknown",
                  "Gap 24h: unknown", "Soak: unknown", "Guardrails: unknown", "Cooldowns: unknown",
                  "Protection: unknown", "Timeframes: unknown", "Settlement lag 24h: unknown",
                  "Stuck/orphan: unknown", "Brief: unknown", "Disk: unknown", "HL API agent expiry: unknown"):
            self.assertIn(s, txt)
        self.assertLess(len(txt), 4096)

    def test_db_unreadable_for_checks(self):
        with mock.patch.object(chief, "ro_connect", wraps=chief.ro_connect) as m:
            snap = chief.snapshot()
            m.side_effect = RuntimeError("locked")
            lines = chief.gb59_lines(snap)
        self.assertIn("Gap 24h: unknown", "\n".join(lines))

    def test_gb59_lines_never_raises(self):
        with mock.patch.object(chief, "gb59_health", side_effect=RuntimeError("x")):
            self.assertIn("err (RuntimeError)", "\n".join(chief.gb59_lines({})))

    def test_length_under_limit_worst_case(self):
        n = now()
        for i in range(8):
            self.pos("PERPS", "SYM%d" % i, "LONG", "OPEN", size=50)
        for i in range(6):
            self.conn.execute("INSERT INTO lessons (created_at, sleeve, symbol, lesson, check_rule) VALUES (?,?,?,?,?)",
                              (db.ts(), "PERPS", "C%d" % i, "l", "perps_cooldown:C%d:SHORT:%.0f:%.0f" % (i, time.time() + 9999, time.time())))
        txt = self.report()
        self.assertLess(len(txt), 4096)
        self.assertLessEqual(len(txt), chief.SAFE_LEN + 20)

    def test_schedule_unchanged_and_dedup(self):
        self.assertEqual(chief.hourly_settings(), (True, 8, 22))
        c = FakeChief()
        at = datetime(2026, 12, 25, 12, 0, tzinfo=db.TZ)
        self.assertTrue(c.maybe_send_hourly(self.conn, at))
        self.assertFalse(c.maybe_send_hourly(self.conn, at))
        self.assertIn("Health &amp; locks", c.sent[0])
        self.assertEqual(self.conn.execute("SELECT last_hourly_report FROM desk_state WHERE id=1").fetchone()[0],
                         "2026-12-25 12")
        c.handle_text(self.conn, "/hourly")
        self.assertEqual(len(c.sent), 2)

    def test_risk_unchanged(self):
        with open(os.path.join(SRC, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
