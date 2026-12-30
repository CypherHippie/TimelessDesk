"""GB-38 tests: guarded Polymarket LIVE CLOB execution stays locked in PAPER.
Uses a temporary SQLite DB (never db.sqlite). Network is monkeypatched so any order POST
would be counted; the only real network call is the read-only geoblock GET."""
import hashlib
import os
import sys
import tempfile
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
TMP = tempfile.mkdtemp(prefix="gb38_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
for k in ("POLYMARKET_PRIVATE_KEY", "POLYMARKET_FUNDER_ADDRESS", "POLYMARKET_API_KEY", "POLYMARKET_API_SECRET",
          "POLYMARKET_API_PASSPHRASE", "POLYMARKET_LIVE_ENABLED"):
    os.environ.pop(k, None)

import db  # noqa: E402
db.init_db()
import prediction_poly as pp  # noqa: E402
import poly_live_exec as ple  # noqa: E402
import killswitch  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"
POSTS = {"n": 0}


def _count_post(*a, **k):
    POSTS["n"] += 1
    raise AssertionError("unexpected network POST")


class GB38(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = db.connect()
        pp.ensure_tables(cls.conn)

    def setUp(self):
        POSTS["n"] = 0
        self.p1 = mock.patch.object(ple._SESSION, "post", side_effect=_count_post)
        self.p1.start()
        try:
            import requests
            self.p2 = mock.patch.object(requests, "post", side_effect=_count_post)
            self.p2.start()
            self.p3 = mock.patch.object(requests.Session, "post", side_effect=_count_post)
            self.p3.start()
        except Exception:
            pass

    def tearDown(self):
        mock.patch.stopall()

    def test_01_sdk(self):
        ok, ver = ple.sdk_status()
        if not ok:
            if os.name == "nt":
                self.fail("py-clob-client not importable on VX: %s" % ver)
            print("SKIP SDK check on box (py-clob-client not installed):", ver)
            return
        from py_clob_client.client import ClobClient  # noqa: F401
        from py_clob_client.clob_types import OrderArgs
        OrderArgs(token_id="1", price=0.75, size=10.0, side="BUY")
        print("py-clob-client import OK, version", ver)

    def test_02_geoblock(self):
        g = ple.check_geoblock()
        print("geoblock:", {k: g.get(k) for k in ("ok", "blocked", "country", "region", "error")})
        if os.name == "nt":
            self.assertTrue(g["ok"], g)
            self.assertIsInstance(g["blocked"], bool)
            self.assertTrue(g["country"])
        g2 = ple.check_geoblock()
        self.assertTrue(g2["cached"])

    def test_03_wallet_status_no_secrets(self):
        # GB-41: isolate from the real .env (a Polymarket key may be saved there for later)
        with mock.patch.object(ple, "_load_env", return_value={}):
            w = ple.wallet_status()
        self.assertFalse(w["configured"])
        self.assertEqual(set(w), {"configured", "has_api_creds", "signature_type", "funder_set"})
        print("wallet_status:", w)

    def test_04_readiness_blocked(self):
        # GB-41: isolate from the real .env so the "no wallet" blocker is always exercised
        with mock.patch.object(ple, "_load_env", return_value={}):
            rd = ple.live_readiness(self.conn, check_geo=(os.name == "nt"))
        print("live_readiness ready=%s blockers=%s" % (rd["ready"], rd["blockers"]))
        self.assertFalse(rd["ready"])
        b = " | ".join(rd["blockers"])
        # GB-89: Polymarket LIVE gate is independent of desk_state.mode / live_max_usd (Perps)
        self.assertNotIn("mode is PAPER", b)
        self.assertIn("POLYMARKET_LIVE_MAX_USD", b)
        self.assertIn("PAPER_ONLY=True", b)
        self.assertIn("POLYMARKET_PRIVATE_KEY not set", b)
        self.assertTrue(rd["poly_paper_only"])
        self.assertEqual(rd["live_max_usd"], 0.0)

    def test_05_dry_run_payload(self):
        r = ple.place_maker_limit_buy(self.conn, "12345", 0.75, 9.0, dry_run=True)
        self.assertTrue(r["ok"])
        self.assertTrue(r["dry_run"])
        p = r["payload"]
        self.assertEqual((p["token_id"], p["price"], p["size"], p["side"], p["post_only"], p["order_type"]),
                         ("12345", 0.75, 12.0, "BUY", True, "GTC"))
        r = ple.place_maker_limit_buy(self.conn, "12345", 0.73, 10.0, dry_run=True)
        self.assertEqual(r["payload"]["size"], 13.69)  # 13.698.. floored to 2 decimals
        for bad in ((0.005, 10), (0.995, 10), (0.75, 0), (0.75, -3), (0.75, "x")):
            rb = ple.place_maker_limit_buy(self.conn, "12345", bad[0], bad[1], dry_run=True)
            self.assertFalse(rb["ok"], bad)
        self.assertFalse(ple.place_maker_limit_buy(self.conn, "", 0.75, 10, dry_run=True)["ok"])
        self.assertFalse(ple.place_maker_limit_buy(self.conn, "1", 0.75, 10, dry_run=True,
                                                   order_type="FOK", post_only=True)["ok"])
        self.assertEqual(POSTS["n"], 0)
        print("dry-run payload:", p)

    def test_06_real_order_hard_blocked(self):
        r = ple.place_maker_limit_buy(self.conn, "12345", 0.75, 9.0, dry_run=False)
        print("dry_run=False in PAPER ->", r.get("error"))
        self.assertFalse(r["ok"])
        self.assertEqual(r["http_posts"], 0)
        # Even if the desk were LIVE with a budget, PAPER_ONLY + no wallet + flag still block.
        self.conn.execute("UPDATE desk_state SET mode='LIVE', live_max_usd=50 WHERE id=1")
        try:
            r2 = ple.place_maker_limit_buy(self.conn, "12345", 0.75, 9.0, dry_run=False)
            self.assertFalse(r2["ok"])
            self.assertIn("PAPER_ONLY=True", r2["error"])
            self.assertFalse(pp.is_poly_live_armed(self.conn))
        finally:
            self.conn.execute("UPDATE desk_state SET mode='PAPER', live_max_usd=0 WHERE id=1")
        with mock.patch.object(ple, "_get_client", side_effect=AssertionError("client must not be built")):
            self.assertFalse(ple.place_maker_limit_buy(self.conn, "1", 0.75, 9.0, dry_run=False)["ok"])
        self.assertEqual(POSTS["n"], 0)

    def test_07_cancels_noop(self):
        for fn, args in ((ple.cancel_all_orders, (self.conn,)), (ple.cancel_order, (self.conn, "abc"))):
            self.assertTrue(fn(*args, dry_run=True)["noop"])
            r = fn(*args, dry_run=False)
            self.assertFalse(r["ok"])
            self.assertTrue(r["noop"])
            self.assertEqual(r["http_posts"], 0)
            r = fn(*args, dry_run=False, emergency=True)
            self.assertTrue(r["noop"])
        self.assertFalse(ple.cancel_ready())
        self.assertEqual(POSTS["n"], 0)

    def test_08_paper_only_and_armed(self):
        self.assertIs(pp.PAPER_ONLY, True)
        self.assertIs(pp.HOLD_TO_EXPIRY, True)
        self.assertEqual((pp.ENTRY_PRICE_MIN, pp.ENTRY_PRICE_MAX), (0.72, 0.78))
        self.assertFalse(pp.is_poly_live_armed(self.conn))
        with mock.patch.object(ple, "place_maker_limit_buy", side_effect=AssertionError("hook must not run")):
            self.assertIsNone(pp._poly_live_entry_hook(self.conn, {"token_id": "1", "maker_px": 0.75}, 9.0))
            self.assertIsNone(pp._poly_live_cancel_hook(self.conn, {"id": 1}))

    def test_09_killswitch_paper(self):
        with mock.patch.object(ple, "cancel_all_orders", wraps=ple.cancel_all_orders) as m:
            r = killswitch.flatten_all(self.conn, "gb38 test flat")
            self.assertTrue(r["ok"])
            res = killswitch.trigger(self.conn, "gb38 test kill")
            self.assertTrue(res["within_deadline"])
            m.assert_not_called()
        self.assertEqual(db.state(self.conn)["kill_switch"], 1)
        self.assertEqual(POSTS["n"], 0)
        print("killswitch PAPER elapsed %.1f ms" % res["elapsed_ms"])

    def test_10_risk_sha(self):
        h = hashlib.sha256(open(os.path.join(BASE, "risk.py"), "rb").read()).hexdigest()
        self.assertEqual(h, RISK_SHA)
        print("risk.py sha256", h)


if __name__ == "__main__":
    unittest.main(verbosity=2)
