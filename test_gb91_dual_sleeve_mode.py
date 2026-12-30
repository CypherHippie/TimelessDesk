"""GB-91: independent Perps and Polymarket mode controls. Offline, temporary DB, mocked exchange."""
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
TMP = tempfile.mkdtemp(prefix="gb91_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")

import db
import prediction_poly as pp
import poly_live_exec as ple
import dashboard
import killswitch
import quant_telemetry as qt

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class DualModeTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.path = os.path.join(TMP, self._testMethodName + ".sqlite")
        self.patch(db, "DB_PATH", self.path)
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        self.addCleanup(self.conn.close)
        pp.ensure_tables(self.conn)
        self.base = tempfile.mkdtemp(dir=TMP)
        self.patch(ple, "BASE", self.base)
        self.env = {"POLYMARKET_PRIVATE_KEY": "0x" + "11" * 32,
                    "POLYMARKET_FUNDER_ADDRESS": "0x" + "ab" * 20,
                    "POLYMARKET_SIGNATURE_TYPE": "1",
                    "POLYMARKET_LIVE_ENABLED": "1", "POLYMARKET_LIVE_MAX_USD": "50"}
        self.patch(ple, "_load_env", side_effect=lambda: dict(self.env))
        self.patch(pp, "PAPER_ONLY", False)
        self.patch(ple, "_STARTUP_DISK_PAPER_ONLY", False)
        self.patch(ple, "_disk_paper_only", return_value=False)
        self.patch(ple, "sdk_status", return_value=(True, "v2 test"))
        self.patch(ple, "contract_compat", return_value={"compatible": True, "reason": "V2"})
        self.geo = {"ok": True, "blocked": False, "country": "MX", "region": "VER"}
        self.patch(ple, "check_geoblock", side_effect=lambda *a, **k: dict(self.geo))
        self.wallet = {"wallet_configured": True, "pusd": 52.063692,
                       "approvals": [{"max_approved": True} for _ in ple.PUSD_SPENDERS],
                       "contract_compat": {"compatible": True, "reason": "V2"}, "clob_server_version": 2}
        self.patch(ple, "check_wallet", side_effect=lambda *a, **k: dict(self.wallet))
        self.patch(ple, "real_collateral_balance", return_value={"ok": True, "pusd": 52.063692})
        self.client = mock.Mock()
        self.client.create_order.return_value = "signed"
        self.client.post_order.return_value = {"success": True, "orderID": "0xTEST"}
        self.client.cancel_order.return_value = {"canceled": ["0xTEST"]}
        self.client.cancel_all.return_value = {"canceled": ["0xTEST"]}
        self.patch(ple, "_get_client", return_value=self.client)
        self.patch(ple, "_order_asset", side_effect=lambda token: {"token_id": str(token)})
        self.patch(dashboard, "poly_live_readiness_snapshot", return_value={"ready": False, "checks": []})
        self.patch(dashboard, "gb90_wallet_snapshot", return_value={
            "funder_address": self.env["POLYMARKET_FUNDER_ADDRESS"], "wallet_pusd": 52.063692})

        # Use lightweight SDK types so the order path is identical on both computers.
        pkg = types.ModuleType("py_clob_client_v2")
        ct = types.ModuleType("py_clob_client_v2.clob_types")
        ob = types.ModuleType("py_clob_client_v2.order_builder")
        co = types.ModuleType("py_clob_client_v2.order_builder.constants")
        ct.OrderArgs = lambda **kw: kw
        ct.OrderPayload = lambda **kw: kw
        ct.OrderType = types.SimpleNamespace(GTC="GTC", GTD="GTD", FOK="FOK", FAK="FAK")
        co.BUY = "BUY"
        self.stack.enter_context(mock.patch.dict(sys.modules, {
            "py_clob_client_v2": pkg, "py_clob_client_v2.clob_types": ct,
            "py_clob_client_v2.order_builder": ob, "py_clob_client_v2.order_builder.constants": co}))

        original_connect = socket.socket.connect

        def local_only(sock, address):
            if isinstance(address, tuple) and address[0] in ("127.0.0.1", "localhost", "::1"):
                return original_connect(sock, address)
            raise AssertionError("external network disabled in GB-91 tests")
        self.stack.enter_context(mock.patch.object(socket.socket, "connect", local_only))

        self.conn.execute("UPDATE desk_state SET live_readiness_json=? WHERE id=1", (json.dumps({
            "checked_epoch": time.time(), "checks": [{"id": "api", "label": "API", "ok": True, "hard": True}],
            "account_summary": {"ok": True, "total_equity_usd": 50.43}}),))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        dashboard._gb91_tokens.clear()
        ple.migrate_runtime_state(self.conn)

    def patch(self, obj, name, new=mock.DEFAULT, **kw):
        if new is mock.DEFAULT:
            p = mock.patch.object(obj, name, **kw)
        else:
            p = mock.patch.object(obj, name, new)
        return self.stack.enter_context(p)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def post(self, path, body, header=True):
        headers = {"Content-Type": "application/json"}
        if header:
            headers["X-Timeless-Desk"] = "1"
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.server.server_address[1], path),
                                     data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def endpoint(self, sleeve):
        return "/api/poly_mode" if sleeve == "POLYMARKET" else "/api/mode"

    def prepared(self, sleeve, target="LIVE", cap=50, **extra):
        body = dict(sleeve=sleeve, target_mode=target, **extra)
        if target == "LIVE":
            body["live_max_usd"] = cap
        code, res = self.post("/api/mode/prepare", body)
        self.assertEqual(code, 200, res)
        final = dict(body, confirmation_token=res["confirmation_token"], second_confirmation=True)
        if target == "LIVE":
            final["confirmation"] = "go live, max $%s" % cap
        return final

    def switch(self, sleeve, target="LIVE", cap=50, **extra):
        return self.post(self.endpoint(sleeve), self.prepared(sleeve, target, cap, **extra))

    def st(self):
        c = db.connect(self.path)
        try:
            return dict(db.state(c))
        finally:
            c.close()

    def perps(self):
        s = self.st()
        return s["mode"], s["live_max_usd"]

    def poly(self):
        s = self.st()
        return s["poly_mode"], s["poly_live_max_usd"], s["poly_live_max_bet_usd"]

    def reset_migration(self):
        self.conn.execute("UPDATE desk_state SET poly_mode='PAPER', poly_live_max_usd=0,"
                          " poly_live_max_bet_usd=0, poly_mode_changed_at=NULL, poly_mode_changed_by=NULL")

    def test_migration_preserves_existing_live_polymarket_and_paper_perps(self):
        for col, _ in db.POLY_MODE_COLUMNS:
            self.conn.execute("ALTER TABLE desk_state DROP COLUMN " + col)
        db.init_db(self.path)
        ple.migrate_runtime_state(self.conn)
        self.assertEqual(self.poly(), ("LIVE", 50.0, 10.0))
        self.assertEqual(self.perps(), ("PAPER", 0.0))
        before = self.st()
        db.init_db(self.path)
        ple.migrate_runtime_state(self.conn)
        self.assertEqual(self.st(), before)

    def test_migration_starts_paper_when_previously_locked(self):
        self.reset_migration()
        with mock.patch.object(pp, "PAPER_ONLY", True):
            ple.migrate_runtime_state(self.conn)
        self.assertEqual(self.poly(), ("PAPER", 0.0, 0.0))
        self.assertEqual(self.perps(), ("PAPER", 0.0))

    def test_restart_does_not_rearm_polymarket_after_user_disarmed(self):
        self.assertEqual(self.switch("POLYMARKET", "PAPER")[0], 200)
        db.init_db(self.path)
        ple.migrate_runtime_state(self.conn)
        self.assertEqual(self.poly(), ("PAPER", 0.0, 0.0))
        self.assertFalse(pp.is_poly_live_armed(self.conn))

    def test_perps_toggle_never_affects_polymarket(self):
        for initial in ("LIVE", "PAPER"):
            self.assertEqual(self.switch("POLYMARKET", initial)[0], 200)
            before = {k: v for k, v in self.st().items() if k.startswith("poly_")}
            code, res = self.switch("PERPS", "LIVE", 40)
            self.assertEqual(code, 200, res)
            self.assertEqual(self.perps(), ("LIVE", 40.0))
            self.assertEqual({k: v for k, v in self.st().items() if k.startswith("poly_")}, before)
            code, res = self.switch("PERPS", "PAPER")
            self.assertEqual(code, 200, res)
            self.assertEqual(self.perps(), ("PAPER", 0.0))
            self.assertEqual({k: v for k, v in self.st().items() if k.startswith("poly_")}, before)

    def test_polymarket_round_trip_without_restart_never_affects_perps(self):
        for perps in ("PAPER", "LIVE"):
            self.assertEqual(self.switch("PERPS", perps, 30)[0], 200)
            before = self.perps()
            self.assertEqual(self.switch("POLYMARKET", "LIVE", 50)[0], 200)
            self.assertTrue(pp.is_poly_live_armed(self.conn))
            code, res = self.switch("POLYMARKET", "PAPER")
            self.assertEqual(code, 200, res)
            self.assertEqual(self.poly(), ("PAPER", 0.0, 0.0))
            self.assertFalse(pp.is_poly_live_armed(self.conn))
            self.assertIsNone(pp._poly_live_entry_hook(self.conn, {"token_id": "1", "maker_px": .75}, 10))
            r = ple.place_maker_limit_buy(self.conn, "1", .75, 10, dry_run=False)
            self.assertFalse(r["ok"])
            self.assertEqual(r["http_posts"], 0)
            code, res = self.switch("POLYMARKET", "LIVE", 24)
            self.assertEqual(code, 200, res)
            self.assertEqual(self.poly(), ("LIVE", 24.0, 8.0))
            r = ple.place_maker_limit_buy(self.conn, "1", .75, 12, dry_run=False)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["payload"]["size_usd"], 8.0)
            self.assertEqual(self.perps(), before)
        events = self.conn.execute("SELECT detail FROM events WHERE kind='POLY_MODE_CHANGE'").fetchall()
        self.assertTrue(any("by dashboard" in e[0] and "PAPER" in e[0] for e in events))

    def test_custom_per_bet_and_shared_endpoint(self):
        body = self.prepared("POLYMARKET", "LIVE", 45, poly_live_max_bet_usd=7)
        code, res = self.post("/api/mode", body)
        self.assertEqual(code, 200, res)
        self.assertEqual(self.poly(), ("LIVE", 45.0, 7.0))
        led = dashboard.gb90_poly_live_ledger(self.conn)
        self.assertEqual((led["live_max_usd"], led["live_max_bet_usd"]), (45.0, 7.0))

    def test_double_confirmation_required_for_both_sleeves(self):
        self.assertEqual(self.switch("POLYMARKET", "PAPER")[0], 200)
        for sleeve in ("PERPS", "POLYMARKET"):
            with self.subTest(sleeve=sleeve):
                ep = self.endpoint(sleeve)
                base = {"sleeve": sleeve, "target_mode": "LIVE", "live_max_usd": 50,
                        "confirmation": "go live, max $50"}
                self.assertEqual(self.post(ep, base)[0], 400)
                self.assertEqual(self.post(ep, dict(base, second_confirmation=True))[0], 400)
                for bad in ("", "go live, max $40", "go live max $50", "yes"):
                    b = self.prepared(sleeve)
                    b["confirmation"] = bad
                    self.assertEqual(self.post(ep, b)[0], 400)
                b = self.prepared(sleeve)
                b.pop("second_confirmation")
                self.assertEqual(self.post(ep, b)[0], 400)
                b = self.prepared(sleeve)
                b["live_max_usd"] = 40
                b["confirmation"] = "go live, max $40"
                self.assertEqual(self.post(ep, b)[0], 400)
                b = self.prepared(sleeve)
                dashboard._gb91_tokens[b["confirmation_token"]]["expires"] = time.time() - 1
                self.assertEqual(self.post(ep, b)[0], 400)
                self.assertEqual(self.perps(), ("PAPER", 0.0))
                self.assertEqual(self.poly()[0], "PAPER")
                # First step alone never changes state.
                self.prepared(sleeve)
                self.assertEqual(self.perps(), ("PAPER", 0.0))
                self.assertEqual(self.poly()[0], "PAPER")
                b = self.prepared(sleeve)
                self.assertEqual(self.post(ep, b)[0], 200)
                self.assertEqual(self.post(ep, b)[0], 400)  # token is single-use
                self.assertEqual(self.post(ep, {"sleeve": sleeve, "target_mode": "PAPER"})[0], 400)
                self.assertEqual(self.switch(sleeve, "PAPER")[0], 200)

    def test_confirmation_token_cannot_cross_sleeves(self):
        b = self.prepared("PERPS")
        b["sleeve"] = "POLYMARKET"
        self.assertEqual(self.post("/api/poly_mode", b)[0], 400)
        self.assertEqual(self.perps(), ("PAPER", 0.0))

    def test_invalid_requests_and_caps(self):
        for cap in (0, -1, "nan", "inf", None, True, "abc", 1000001):
            for sleeve in ("PERPS", "POLYMARKET"):
                code, _ = self.post("/api/mode/prepare", {"sleeve": sleeve, "target_mode": "LIVE", "live_max_usd": cap})
                self.assertEqual(code, 400, (sleeve, cap))
        for bet in (0, -2, 51, 4, "nan"):
            code, _ = self.post("/api/mode/prepare", {"sleeve": "POLYMARKET", "target_mode": "LIVE",
                                                     "live_max_usd": 50, "poly_live_max_bet_usd": bet})
            self.assertEqual(code, 400, bet)
        self.assertEqual(self.post("/api/mode", {"sleeve": "BOTH", "target_mode": "PAPER"})[0], 400)
        self.assertEqual(self.post("/api/mode", [], )[0], 400)
        self.assertEqual(self.post("/api/poly_mode", {"sleeve": "PERPS", "target_mode": "PAPER"})[0], 400)
        self.assertEqual(self.post("/api/poly_mode", {"target_mode": "PAPER"}, header=False)[0], 403)
        self.assertEqual(self.switch("POLYMARKET", "LIVE", 60)[0], 400)  # above wallet funds
        self.assertEqual(self.poly(), ("LIVE", 50.0, 10.0))

    def test_polymarket_readiness_failures_block_arming(self):
        self.switch("POLYMARKET", "PAPER")
        cases = [
            ("geo", lambda: self.geo.update(blocked=True)),
            ("geo error", lambda: self.geo.update(ok=False, error="timeout")),
            ("wallet", lambda: self.wallet.update(wallet_configured=False)),
            ("balance", lambda: self.wallet.update(pusd=0)),
            ("approval", lambda: self.wallet["approvals"][0].update(max_approved=False)),
            ("clob", lambda: self.wallet.update(clob_server_version=1)),
            ("sdk", lambda: self.wallet.update(contract_compat={"compatible": False, "reason": "old"})),
        ]
        import copy
        for name, change in cases:
            with self.subTest(name=name):
                geo, wallet = copy.deepcopy(self.geo), copy.deepcopy(self.wallet)
                change()
                code, res = self.switch("POLYMARKET", "LIVE", 50)
                self.assertEqual(code, 400, res)
                self.assertEqual(self.poly()[0], "PAPER")
                self.geo.clear(); self.geo.update(geo)
                self.wallet.clear(); self.wallet.update(wallet)
        self.assertEqual(self.switch("POLYMARKET", "LIVE", 50)[0], 200)

    def test_manual_disk_locks_remain_hard_overrides(self):
        envfile = os.path.join(self.base, ".env")
        with open(envfile, "w") as f:
            f.write("POLYMARKET_LIVE_ENABLED=0\n")
        self.assertFalse(pp.is_poly_live_armed(self.conn))
        self.assertEqual(self.switch("POLYMARKET", "LIVE", 50)[0], 400)
        with open(envfile, "w") as f:
            f.write("POLYMARKET_LIVE_ENABLED=1\n")
        self.assertTrue(pp.is_poly_live_armed(self.conn))
        with mock.patch.object(ple, "_disk_paper_only", return_value=True):
            self.assertFalse(pp.is_poly_live_armed(self.conn))
            self.assertEqual(self.switch("POLYMARKET", "LIVE", 50)[0], 400)
        with mock.patch.object(pp, "PAPER_ONLY", True):
            self.assertFalse(pp.is_poly_live_armed(self.conn))
            self.assertEqual(self.switch("POLYMARKET", "LIVE", 50)[0], 400)
        self.env["POLYMARKET_LIVE_ENABLED"] = "0"
        self.assertFalse(pp.is_poly_live_armed(self.conn))
        # Disarming is always possible, even with a hard lock.
        self.assertEqual(self.switch("POLYMARKET", "PAPER")[0], 200)

    def test_switch_during_signing_prevents_order(self):
        def sign(_):
            self.conn.execute("UPDATE desk_state SET poly_mode='PAPER', poly_live_max_usd=0,"
                              " poly_live_max_bet_usd=0 WHERE id=1")
            return "signed"
        self.client.create_order.side_effect = sign
        r = ple.place_maker_limit_buy(self.conn, "1", .75, 10, dry_run=False)
        self.assertFalse(r["ok"])
        self.client.post_order.assert_not_called()

    def add_live_order(self, oid="0xREST"):
        cur = self.conn.execute(
            "INSERT INTO prediction_poly_orders (created_at,created_epoch,slug,coin,timeframe,direction,"
            "token_id,condition_id,start_ts,end_ts,limit_px,size_usd,status,status_epoch,live_order_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'PENDING',?,?)",
            (db.ts(), time.time(), "btc", "BTC", "15m", "Up", "1", "c", time.time(),
             time.time() + 900, .75, 10, time.time(), oid))
        return cur.lastrowid

    def test_disarm_cancels_only_recorded_resting_orders_and_retries_failures(self):
        oid = self.add_live_order()
        self.client.cancel_order.side_effect = RuntimeError("offline")
        code, res = self.switch("POLYMARKET", "PAPER")
        self.assertEqual(code, 200, res)
        self.assertEqual(res["cancellations"]["failed"], 1)
        self.assertEqual(self.conn.execute("SELECT status FROM prediction_poly_orders WHERE id=?", (oid,)).fetchone()[0],
                         "PENDING")
        self.client.cancel_order.side_effect = None
        self.client.get_order.side_effect = [
            {"status": "LIVE", "size_matched": "0", "original_size": "13.33", "price": "0.75"},
            {"status": "CANCELED", "size_matched": "0", "original_size": "13.33", "price": "0.75"}]
        pp.manage_orders(self.conn, time.time())
        self.assertEqual(self.conn.execute("SELECT status FROM prediction_poly_orders WHERE id=?", (oid,)).fetchone()[0],
                         "EXPIRED")
        self.client.cancel_all.assert_not_called()

    def test_kill_switch_blocks_both_sleeves(self):
        self.assertEqual(self.switch("PERPS", "LIVE", 40)[0], 200)
        pending = {s: self.prepared(s, "LIVE", 30) for s in ("PERPS", "POLYMARKET")}
        with mock.patch("live_exec.flatten_all_live_positions", return_value={}):
            killswitch.trigger(self.conn, "test kill", fetch_prices=False)
        self.assertEqual(self.perps(), ("PAPER", 0.0))
        self.assertEqual(self.poly(), ("PAPER", 0.0, 0.0))
        for sleeve in ("PERPS", "POLYMARKET"):
            self.assertEqual(self.post("/api/mode/prepare", {
                "sleeve": sleeve, "target_mode": "LIVE", "live_max_usd": 30})[0], 400)
            self.assertEqual(self.post(self.endpoint(sleeve), pending[sleeve])[0], 400)
        self.assertFalse(pp.is_poly_live_armed(self.conn))
        r = ple.place_maker_limit_buy(self.conn, "1", .75, 10, dry_run=False)
        self.assertFalse(r["ok"])
        self.client.post_order.assert_not_called()

    def test_kill_switch_cancels_polymarket_orders_while_perps_paper(self):
        self.add_live_order()
        killswitch.trigger(self.conn, "test kill", fetch_prices=False)
        self.client.cancel_all.assert_called_once()
        self.assertEqual(self.perps(), ("PAPER", 0.0))
        self.assertEqual(self.poly()[0], "PAPER")

    def test_live_dashboard_shows_live_scans_and_heartbeat(self):
        db.decide(self.conn, "PREDICTION", "SCAN", "SCAN", "[LIVE] Polymarket scan live")
        db.decide(self.conn, "PREDICTION", "SCAN", "SCAN", "Polymarket scan paper")
        db.event(self.conn, "POLY_LIVE_ORDER", "live order")
        self.conn.execute("INSERT OR REPLACE INTO prediction_scan (id,scanned_at,scanned_epoch,fetched,prefiltered,"
                          "books_checked,passed,candidates,opened,note) VALUES (1,?,?,12,12,8,3,0,0,'')",
                          (db.ts(), time.time()))
        db.heartbeat(self.conn, "PREDICT", "OK", "LIVE | Polymarket 15m/1h/4h: scanned 12")
        state = dashboard.build_state()
        live, paper = state["ledger_views"]["LIVE"], state["ledger_views"]["PAPER"]
        self.assertNotIn("error", live)
        self.assertIn("[LIVE] Polymarket scan live", [d["reason"] for d in live["decisions"]])
        self.assertNotIn("Polymarket scan paper", [d["reason"] for d in live["decisions"]])
        self.assertIn("Polymarket scan paper", [d["reason"] for d in paper["decisions"]])
        self.assertIn("POLY_LIVE_ORDER", [e["kind"] for e in live["events"]])
        hb = next(h for h in live["heartbeats"] if h["agent"] == "PREDICT")
        self.assertIn("waiting for an eligible trade", hb["detail"])
        self.assertEqual(state["poly_runtime_mode"]["poly_mode"], "LIVE")
        self.assertTrue(state["poly_runtime_mode"]["armed"])

    def test_migration_shows_scans_from_existing_live_session(self):
        self.reset_migration()
        self.conn.execute("INSERT INTO events(created_at,kind,detail) VALUES (?,?,?)",
                          ("2026-12-27 21:37:30 UTC-6", "RESTART_PLANNED", "Arming Polymarket-only LIVE (max $50)"))
        for t, reason in (("2026-12-27 21:30:00 UTC-6", "before live"),
                          ("2026-12-27 21:38:00 UTC-6", "during live")):
            self.conn.execute("INSERT INTO decisions(created_at,sleeve,symbol,action,reason)"
                              " VALUES (?,'PREDICTION','SCAN','SCAN',?)", (t, reason))
        ple.migrate_runtime_state(self.conn)
        qt.scope_connection(self.conn, "LIVE")
        try:
            got = [r[0] for r in self.conn.execute("SELECT reason FROM decisions")]
        finally:
            qt.unscope_connection(self.conn)
        self.assertEqual(got, ["during live"])

    def test_frontend_has_separate_controls_and_risk_is_unchanged(self):
        html = dashboard.HTML
        for text in ('id="mode"', 'id="polyMode"', 'id="g91-perps"', 'id="g91-poly"',
                     "Switch Perps to LIVE", "Switch Perps to PAPER",
                     "Switch Polymarket to LIVE", "Switch Polymarket to PAPER"):
            self.assertIn(text, html)
        with open(os.path.join(HERE, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main()
