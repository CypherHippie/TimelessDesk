"""GB-17: PAPER-only faucet endpoint. Offline, temp DB, local HTTP server on an ephemeral port."""
import hashlib
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

TMP = tempfile.mkdtemp(prefix="gb17f_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")

import db  # noqa: E402
import dashboard  # noqa: E402
import scorecard  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


class Faucet(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        path = os.path.join(TMP, "t_%s.sqlite" % self._testMethodName)
        if os.path.exists(path):
            os.remove(path)
        db.DB_PATH = path
        db.init_db()
        self.conn = db.connect()

    def post(self, body, headers=None):
        h = {"Content-Type": "application/json", "X-Timeless-Desk": "1"}
        if headers is not None:
            h = headers
        req = urllib.request.Request("http://127.0.0.1:%d/api/paper/faucet" % self.port,
                                     data=json.dumps(body).encode(), headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def st(self):
        return dict(db.state(self.conn))

    def test_add_in_paper(self):
        self.conn.execute("UPDATE desk_state SET equity_usd=900, day_start_equity=1000 WHERE id=1")
        sc0 = scorecard.compute_all_views(self.conn)["scorecard"]["totals"]
        code, res = self.post({"action": "add", "amount": 500})
        self.assertEqual(code, 200, res)
        st = self.st()
        self.assertAlmostEqual(st["equity_usd"], 1400.0)
        self.assertAlmostEqual(st["day_start_equity"], 1500.0)  # daily baseline shifts with deposit
        self.assertAlmostEqual(st["paper_faucet_total_usd"], 500.0)
        ev = self.conn.execute("SELECT detail FROM events WHERE kind='PAPER_FAUCET'").fetchall()
        self.assertEqual(len(ev), 1)
        self.assertIn("PAPER FAUCET: +$500.00 (total faucet: $500.00)", ev[0][0])
        s = dashboard.build_state()
        self.assertAlmostEqual(s["paper_faucet_total_usd"], 500.0)
        self.assertAlmostEqual(s["paper_trading_pnl_usd"], -100.0)  # 1400 - 1000 start - 500 faucet
        self.assertTrue(any("faucet" in (p.get("label") or "") for p in s["equity_curve"]))
        sc1 = scorecard.compute_all_views(self.conn)["scorecard"]["totals"]
        self.assertEqual(sc0, sc1)

    def test_refill(self):
        self.conn.execute("UPDATE desk_state SET equity_usd=820.5 WHERE id=1")
        code, res = self.post({"action": "refill_1000"})
        self.assertEqual(code, 200, res)
        self.assertAlmostEqual(self.st()["equity_usd"], 1000.0)
        self.assertAlmostEqual(self.st()["paper_faucet_total_usd"], 179.5)
        code, res = self.post({"action": "refill_1000"})
        self.assertEqual(code, 400)

    def test_rejected_outside_paper(self):
        for lvl in ("L1", "L2"):
            db.set_runtime_mode(self.conn, "LIVE", 50.0, "test", live_level=lvl)
            eq = self.st()["equity_usd"]
            code, res = self.post({"action": "add", "amount": 500})
            self.assertEqual(code, 403, (lvl, res))
            self.assertEqual(res["error"], "Faucet is strictly disabled outside PAPER mode.")
            self.assertEqual(self.st()["equity_usd"], eq)
            db.set_runtime_mode(self.conn, "PAPER", 0.0, "test")

    def test_invalid_amounts(self):
        eq = self.st()["equity_usd"]
        for body in ({"action": "add", "amount": -500}, {"action": "add", "amount": 0}, {"action": "add", "amount": 49.99},
                     {"action": "add", "amount": 5000.01}, {"action": "add", "amount": "500"}, {"action": "add"},
                     {"action": "add", "amount": True}, {"action": "drain", "amount": 500}, {}):
            code, res = self.post(body)
            self.assertEqual(code, 400, (body, res))
        self.assertEqual(self.st()["equity_usd"], eq)
        self.assertAlmostEqual(db.paper_faucet_total(self.conn), 0.0)

    def test_csrf_required(self):
        code, res = self.post({"action": "add", "amount": 500}, headers={"Content-Type": "application/json"})
        self.assertEqual(code, 403)

    def test_clears_daily_loss_kill_but_not_manual_kill(self):
        self.conn.execute("UPDATE desk_state SET equity_usd=800, kill_switch=1, kill_reason='daily loss -16.00% <= -15%' WHERE id=1")
        code, res = self.post({"action": "add", "amount": 500})
        self.assertEqual(code, 200)
        self.assertEqual(self.st()["kill_switch"], 0)
        self.conn.execute("UPDATE desk_state SET kill_switch=1, kill_reason='KILL button from Dashboard UI' WHERE id=1")
        code, res = self.post({"action": "add", "amount": 500})
        self.assertEqual(code, 200)
        self.assertEqual(self.st()["kill_switch"], 1)

    def test_risk_sha(self):
        with open(os.path.join(BASE, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
