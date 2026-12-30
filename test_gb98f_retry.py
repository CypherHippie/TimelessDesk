"""Offline mocked tests for the single crossed-book retry. No network or real orders."""
import os, sys, tempfile, time, types, unittest, socket
from unittest import mock

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
TMP = tempfile.mkdtemp(prefix="gb98f_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "intel.json")

def no_network(*a, **k):
    raise AssertionError("network disabled in offline test")
socket.socket.connect = no_network

try:
    import py_clob_client_v2.clob_types
except ImportError:
    root = types.ModuleType("py_clob_client_v2")
    ct = types.ModuleType("py_clob_client_v2.clob_types")
    class NS:
        def __init__(self, **kw): self.__dict__.update(kw)
    ct.OrderArgs = NS
    ct.TradeParams = NS
    ct.OrderType = types.SimpleNamespace(GTC="GTC", GTD="GTD", FOK="FOK", FAK="FAK")
    ob = types.ModuleType("py_clob_client_v2.order_builder")
    oc = types.ModuleType("py_clob_client_v2.order_builder.constants")
    oc.BUY = "BUY"
    sys.modules.update({"py_clob_client_v2": root, "py_clob_client_v2.clob_types": ct,
                        "py_clob_client_v2.order_builder": ob, "py_clob_client_v2.order_builder.constants": oc})

import db
db.init_db()
import prediction_poly as pp
import poly_live_exec as ple
import prediction

CROSS = "invalid post-only order: order crosses book"

class Client:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
    def create_order(self, args):
        return args
    def post_order(self, signed, order_type, post_only=False):
        self.calls.append({"price": signed.price, "size": signed.size,
                           "type": str(getattr(order_type, "value", order_type)).split(".")[-1],
                           "post_only": post_only})
        if not self.responses:
            raise AssertionError("extra order submission")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

class RetryTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        self.conn.execute("DELETE FROM prediction_poly_orders")
        self.conn.execute("DELETE FROM prediction_poly_positions")
        self.conn.execute("DELETE FROM positions")
        self.conn.execute("DELETE FROM trades")
        self.bid, self.ask = .72, .73
        self.reads = 0

    def tearDown(self):
        mock.patch.stopall()
        self.conn.close()

    def run_case(self, second=None, first=None, p=.95, limit=.75, size=5.0, cap=5.0):
        if first is None:
            first = RuntimeError(CROSS)
        if second is None:
            second = {"success": True, "orderID": "retry1", "status": "matched",
                      "makingAmount": "2.19", "takingAmount": "3", "fee": "0.04"}
        self.client = Client([first, second])
        def book(tok):
            self.reads += 1
            return {"bids": [(self.bid, 100)], "asks": [(self.ask, 100)], "ts": time.time(), "tick": .01}
        def sizing(conn, s, price, real_balance=None):
            return {"ok": True, "size_usd": min(s, cap, real_balance if real_balance is not None else s)}
        P = [
            mock.patch.object(pp, "PAPER_ONLY", False),
            mock.patch.object(pp, "is_poly_live_armed", return_value=True),
            mock.patch.object(pp, "fetch_clob_book", side_effect=book),
            mock.patch.object(ple, "_entry_guards", return_value=[]),
            mock.patch.object(ple, "final_entry_blockers", return_value=[]),
            mock.patch.object(ple, "real_collateral_balance", return_value={"ok": True, "pusd": 78.0}),
            mock.patch.object(ple, "live_order_size", side_effect=sizing),
            mock.patch.object(ple, "_order_asset", side_effect=lambda t: {"token_id": str(t)}),
            mock.patch.object(ple, "_get_client", return_value=self.client),
            mock.patch.object(ple, "runtime_poly_state", return_value={"poly_mode": "LIVE"}),
            mock.patch.object(ple, "_safe_error", side_effect=lambda e: str(e)),
            mock.patch.object(db, "is_entries_paused", return_value=False),
            mock.patch.object(db, "state", return_value={"kill_switch": 0, "mode": "LIVE"}),
        ]
        for x in P: x.start()
        now = time.time()
        c = dict(token_id="123", maker_px=limit, coin="ETH", timeframe="15m", outcome="Up",
                 end_ts=now+300, fee_rate=.07, p_est=p, tick=.01)
        cur = self.conn.execute(
            "INSERT INTO prediction_poly_orders (created_at,created_epoch,slug,coin,timeframe,direction,question,"
            "token_id,condition_id,start_ts,end_ts,s_open,s_entry,limit_px,size_usd,p_est,edge,stressed_edge,"
            "fee_rate,tick,status,status_epoch,note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'PENDING',?,?)",
            (db.ts(),now,"s","ETH","15m","Up","q","123","cond",now-600,now+300,1,1,limit,size,p,.1,.1,.07,.01,now,"test"))
        self.oid = cur.lastrowid
        self.c = c
        return pp._poly_live_entry_hook(self.conn, c, size, self.oid)

    def order(self):
        return self.conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (self.oid,)).fetchone()

    def positions(self):
        return self.conn.execute("SELECT * FROM positions").fetchall()

    def test_crossed_to_capped_fak_partial_fill(self):
        r = self.run_case(size=8, cap=5)
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(self.client.calls), 2)
        a, b = self.client.calls
        self.assertEqual((a["type"], a["post_only"]), ("GTC", True))
        self.assertEqual((b["type"], b["post_only"], b["price"]), ("FAK", False, .75))
        self.assertLessEqual(b["price"]*b["size"], 5.000001)
        self.assertEqual(self.reads, 1)
        ps = self.positions()
        self.assertEqual(len(ps), 1)
        self.assertEqual(ps[0]["mode"], "LIVE")
        self.assertAlmostEqual(ps[0]["qty"], 3)
        self.assertAlmostEqual(ps[0]["entry_price"], .73)
        self.assertAlmostEqual(ps[0]["size_usd"], 2.19)
        self.assertAlmostEqual(ps[0]["fees_usd"], .04)
        self.assertEqual(self.order()["status"], "FILLED")
        prediction.close_paper(self.conn, ps[0], 1.0, "settled", 0)
        self.assertAlmostEqual(self.positions()[0]["pnl_usd"], 3-2.19-.04)
        again = pp._retry_crossed_live_buy(self.conn, self.c, 5, self.oid, {"ok": False, "error": CROSS})
        self.assertEqual(again["retry"], "skipped")
        self.assertEqual(len(self.client.calls), 2)

    def test_ask_above_limit_skips(self):
        self.bid, self.ask = .75, .76
        r = self.run_case()
        self.assertFalse(r["ok"], r)
        self.assertEqual(len(self.client.calls), 1)
        self.assertIn("retry skipped", r["error"])
        self.assertEqual(self.positions(), [])

    def test_fee_makes_edge_fail(self):
        self.bid, self.ask = .74, .75
        st, _ = pp.book_stats({"bids":[(.74,100)],"asks":[(.75,100)],"ts":time.time(),"tick":.01},time.time())
        cost = pp.evaluate_edge(.95, .75, st["spread"], .07, .74)["cost"]
        p = .75 + cost + pp.MIN_EDGE + .005
        self.assertGreaterEqual(pp.evaluate_edge(p,.75,st["spread"],.07,.74)["stressed_edge"], pp.MIN_EDGE)
        r = self.run_case(p=p)
        self.assertFalse(r["ok"], r)
        self.assertEqual(len(self.client.calls), 1)
        self.assertIn("taker fee", r["error"])

    def test_second_rejection_no_further_retry(self):
        r = self.run_case(second=RuntimeError(CROSS))
        self.assertFalse(r["ok"], r)
        self.assertEqual(len(self.client.calls), 2)
        self.assertIn("no further retry", r["error"])

    def test_other_error_no_retry(self):
        r = self.run_case(first=RuntimeError("insufficient balance"))
        self.assertFalse(r["ok"], r)
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(self.reads, 0)

    def test_maker_fallback(self):
        self.bid, self.ask = .75, .77
        r = self.run_case(second={"success":True,"orderID":"m1","status":"live"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(self.client.calls), 2)
        b = self.client.calls[1]
        self.assertEqual((b["type"],b["post_only"],b["price"]), ("GTC",True,.76))
        self.assertEqual(self.positions(), [])

    def test_delayed_fill_reconciled_once(self):
        self.run_case(second={"success":True,"orderID":"d1","status":"delayed"})
        self.assertEqual(self.order()["status"], "PENDING")
        fee = 2*pp.taker_fee_per_share(.07,.74)
        info = {"filled":2.0,"price":.74,"cost":1.48,"fee":fee,"fee_source":"market fee schedule","terminal":True}
        with mock.patch.object(ple,"live_taker_fill",return_value=info):
            pp._manage_live_poly_order(self.conn,self.order(),time.time(),[])
            pp._manage_live_poly_order(self.conn,self.order(),time.time(),[])
        self.assertEqual(len(self.positions()),1)

    def test_paper_never_submits(self):
        with mock.patch.object(pp,"PAPER_ONLY",True), mock.patch.object(ple,"place_maker_limit_buy") as m:
            # Real is_poly_live_armed must return before placing any order.
            self.assertIsNone(pp._poly_live_entry_hook(self.conn, {}, 5, 1))
            m.assert_not_called()

if __name__ == "__main__":
    unittest.main(verbosity=2)
