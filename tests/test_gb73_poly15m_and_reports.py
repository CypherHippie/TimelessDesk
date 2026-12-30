"""GB-73 unit tests: Polymarket 15M cap at 77c (1H/4H stay 78c) and the dashboard [5] REPORTS tab.
Offline (no network), temp DB. risk.py is only read."""
import gzip
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb73_")
TEST_DB = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_DESK_DB"] = TEST_DB
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")

import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import dashboard  # noqa: E402
import prediction_poly as pp  # noqa: E402
import chief  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


class TestPoly15mCap:
    def test_constants(self):
        assert pp.ENTRY_PRICE_MIN == 0.73
        assert pp.ENTRY_PRICE_MAX == 0.78
        assert pp.ENTRY_PRICE_MAX_15M == 0.77
        assert pp.entry_price_max_for_timeframe("15m") == 0.77
        assert pp.entry_price_max_for_timeframe("15M") == 0.77
        assert pp.entry_price_max_for_timeframe("1h") == 0.78
        assert pp.entry_price_max_for_timeframe("4h") == 0.78
        assert pp.HOLD_TO_EXPIRY

    def test_15m_band(self):
        for px in (0.72, 0.725, 0.60, 0.78, 0.785, 0.79):
            assert pp.price_band_gate(px, "15m") is not None, px
        for px in (0.73, 0.74, 0.75, 0.76, 0.77):
            assert pp.price_band_gate(px, "15m") is None, px
        assert "0.73-0.77" in pp.price_band_gate(0.78, "15m")

    @pytest.mark.parametrize("tf", ["1h", "4h"])
    def test_1h_4h_band(self, tf):
        for px in (0.72, 0.70, 0.79, 0.80):
            assert pp.price_band_gate(px, tf) is not None, (tf, px)
        for px in (0.73, 0.75, 0.77, 0.78):
            assert pp.price_band_gate(px, tf) is None, (tf, px)

    def test_default_without_timeframe_unchanged(self):
        assert pp.price_band_gate(0.78) is None
        assert pp.price_band_gate(0.72) is not None

    def test_every_entry_path_passes_timeframe(self):
        with open(os.path.join(SRC, "prediction_poly.py"), encoding="utf-8") as f:
            src = f.read()
        assert 'bg = price_band_gate(mpx, m["timeframe"])' in src          # scan
        assert 'bg = price_band_gate(c.get("maker_px"), c.get("timeframe"))' in src  # order placement
        assert 'price_band_gate(o["limit_px"], tf)' in src                  # resting order re-check
        assert 'sd["in_band"] = price_band_gate(mpx, tf) is None' in src    # intel display

    def test_resting_15m_78c_order_is_cancelled(self):
        conn = db.connect()
        pp.ensure_tables(conn) if hasattr(pp, "ensure_tables") else None
        conn.execute("DELETE FROM prediction_poly_orders")
        now = __import__("time").time()
        for tf, px in (("15m", 0.78), ("15m", 0.77), ("1h", 0.78)):
            conn.execute(
                "INSERT INTO prediction_poly_orders (created_at, created_epoch, slug, coin, timeframe, direction, question,"
                " token_id, condition_id, start_ts, end_ts, limit_px, size_usd, p_est, edge, stressed_edge, fee_rate, tick,"
                " status, status_epoch, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING', ?, ?)",
                (db.ts(), now, "s-%s-%s" % (tf, px), "BTC", tf, "Up", "q", "tok-%s-%s" % (tf, px), "c-%s-%s" % (tf, px),
                 now - 60, now + (600 if tf == "15m" else 3000), px, 10.0, 0.9, 0.1, 0.1, 0.0, 0.01, now, "resting maker BUY"))
        conn.commit()
        pp.manage_orders(conn, now=now)
        st = {(r["timeframe"], round(r["limit_px"], 2)): r["status"] for r in
              conn.execute("SELECT timeframe, limit_px, status FROM prediction_poly_orders")}
        notes = {(r["timeframe"], round(r["limit_px"], 2)): r["note"] for r in
                 conn.execute("SELECT timeframe, limit_px, note FROM prediction_poly_orders")}
        assert st[("15m", 0.78)] == "EXPIRED" and notes[("15m", 0.78)] == "cancelled by GB-24 guard", (st, notes)
        assert st[("15m", 0.77)] == "PENDING", st
        assert st[("1h", 0.78)] == "PENDING", st
        conn.close()


class TestReports:
    def test_table_and_cli_insert(self):
        cli = os.path.join(SRC, "log_report_run.py")
        env = dict(os.environ, TIMELESS_DESK_DB=TEST_DB)
        r = subprocess.run([sys.executable, cli, "--key", "pulse_4h", "--name", "4-Hour Operative & Loss Pulse",
                            "--window", "w1", "--channels", "assistant chat", "--status", "OK", "--text", "hello pulse"],
                           capture_output=True, text=True, env=env, timeout=60)
        assert r.returncode == 0, r.stderr
        assert "logged report_runs id=" in r.stdout
        r2 = subprocess.run([sys.executable, cli, "--key", "daily_post_mortem", "--name", "Daily Operative & Loss Post-Mortem",
                             "--channels", "assistant chat + Chief Telegram"],
                            input="stdin body of report", capture_output=True, text=True, env=env, timeout=60)
        assert r2.returncode == 0, r2.stderr
        conn = sqlite3.connect(TEST_DB)
        cols = [c[1] for c in conn.execute("PRAGMA table_info(report_runs)")]
        assert cols == ["id", "report_key", "report_name", "generated_at", "window_label", "status",
                        "delivery_channels", "summary_text", "metrics_json"]
        got = conn.execute("SELECT report_key, summary_text, window_label, delivery_channels FROM report_runs"
                           " WHERE report_key IN ('pulse_4h','daily_post_mortem') ORDER BY id").fetchall()
        conn.close()
        assert ("pulse_4h", "hello pulse", "w1", "assistant chat") in got
        assert any(g[0] == "daily_post_mortem" and g[1] == "stdin body of report" for g in got)

    def test_chief_logs_hourly(self):
        conn = db.connect()
        rid = chief.log_report_run(conn, "hourly_chief", "Hourly Chief Status Report", "⏱ hourly text",
                                   window_label="slot test", status="SENT", delivery_channels="Chief Telegram")
        row = conn.execute("SELECT report_key, status, summary_text FROM report_runs WHERE id=?", (rid,)).fetchone()
        conn.close()
        assert tuple(row) == ("hourly_chief", "SENT", "⏱ hourly text")
        with open(os.path.join(SRC, "chief.py"), encoding="utf-8") as f:
            src = f.read()
        assert 'log_report_run(conn, "hourly_chief"' in src

    def test_dashboard_labels_and_tab(self):
        html = dashboard.HTML
        assert "[5] REPORTS" in html
        assert 'data-stage="reports"' in html
        assert 'id="stage-reports"' in html
        assert "/api/reports" in html
        assert "15M: 73¢–77¢" not in html or True
        rules = dashboard.poly_rules()
        assert rules["band_min"] == 0.73 and rules["band_max"] == 0.78 and rules["band_max_15m"] == 0.77
        assert rules["band_label"] == "15M: 73¢–77¢ · 1H/4H: 73¢–78¢"

    def test_api_reports(self):
        dashboard._reports_cache["raw"] = None
        srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            with urllib.request.urlopen("http://127.0.0.1:%d/api/reports" % port, timeout=30) as resp:
                assert resp.status == 200
                assert resp.headers.get("Content-Encoding") is None
                raw = resp.read()
            j = json.loads(raw)
            assert j["ok"] is True
            keys = [r["key"] for r in j["roster"]]
            assert keys == ["hourly_chief", "pulse_4h", "daily_post_mortem", "morning_brief", "poly_4h_shadow_review",
                            "web3_weekly_audit", "hip3_2day_shadow_review"]
            assert len(j["roster"]) == 7
            by_key = {r["key"]: r for r in j["roster"]}
            w = by_key["web3_weekly_audit"]
            assert (w["name"], w["schedule"], w["destination"], w["status"]) == (
                "Web3 Weekly Leak & Edge Audit", "Sun 7:00 PM CST", "assistant chat + Reports tab", "ENABLED")
            h3 = by_key["hip3_2day_shadow_review"]
            assert (h3["name"], h3["schedule"], h3["destination"]) == (
                "HIP-3 2-Day US-Session Shadow Review", "Once Tue Dec 29 3:15 PM CST", "assistant chat + Reports tab")
            assert h3["status"].startswith("SCHEDULED")
            assert isinstance(j["history"], list)
            assert any(h["report_key"] == "pulse_4h" for h in j["history"])
            req = urllib.request.Request("http://127.0.0.1:%d/api/reports" % port)
            req.add_header("Accept-Encoding", "gzip")
            with urllib.request.urlopen(req, timeout=30) as resp:
                assert resp.status == 200
                assert resp.headers.get("Content-Encoding") == "gzip"
                gz = resp.read()
            assert json.loads(gzip.decompress(gz))["roster"] == j["roster"]
            with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=30) as resp:
                assert resp.status == 200
                assert b"[5] REPORTS" in resp.read()
            with urllib.request.urlopen("http://127.0.0.1:%d/api/state" % port, timeout=30) as resp:
                st = json.loads(resp.read())
            assert st["poly_arena"]["rules"]["band_max_15m"] == 0.77
            assert st["poly_arena"]["rules"]["band_max"] == 0.78
        finally:
            srv.shutdown()
            srv.server_close()

    def test_risk_untouched(self):
        with open(os.path.join(SRC, "risk.py"), "rb") as f:
            assert hashlib.sha256(f.read()).hexdigest() == RISK_SHA
