
"""Offline tests: independent LIVE/PAPER drift guards and per-timeframe edge bars."""
import os, sys, tempfile, time, socket, unittest, json
from unittest import mock
from contextlib import ExitStack

BASE=os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0,BASE)
TMP=tempfile.mkdtemp(prefix="gb98g_")
os.environ["TIMELESS_DESK_DB"]=os.path.join(TMP,"t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"]=os.path.join(TMP,"intel.json")
def blocked(*a,**k):
 raise AssertionError("network disabled")
socket.socket.connect=blocked

import db
db.init_db()
import prediction_poly as pp
import poly_drift_guard as pg
import drift_guard as dg
import prediction

class ModeTests(unittest.TestCase):
 def setUp(self):
  self.c=db.connect()
  pp.ensure_tables(self.c)
  c=self.c
  c.execute("DELETE FROM positions")
  c.execute("DELETE FROM prediction_poly_orders")
  c.execute("DELETE FROM trades")
  for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND (name LIKE 'poly_drift_guard_state%' OR name LIKE 'drift_guard_state%')").fetchall():
   c.execute("DROP TABLE "+t)
  c.execute("UPDATE desk_state SET equity_usd=1800, kill_switch=0 WHERE id=1")

 def tearDown(self):
  mock.patch.stopall()
  self.c.close()

 def history(self):
  for i in range(16):
   for mode in ("LIVE","PAPER"):
    for sleeve,sym in (("PREDICTION","poly-SOL-1H-UP"),("PERPS","SOL")):
     win=mode=="LIVE"
     pnl=(10/0.75-10) if win else -10
     if sleeve=="PERPS":
      pnl=0.5 if win else -10
     self.c.execute("INSERT INTO positions (opened_at,closed_at,sleeve,symbol,side,entry_price,size_usd,status,pnl_usd,fees_usd,mode,stop_price)"
                    " VALUES (?,?,?,?, 'LONG',0.75,10,'CLOSED',?,0,?,0.0)",
                    ("2026-01-01 00:00:00 UTC-6","2026-01-01 %02d:00:00 UTC-6"%i,sleeve,sym,pnl,mode))

 def scan(self,tf,edge=0.01):
  now=time.time()
  dur=pp.TIMEFRAMES[tf]
  m=dict(coin="BTC",timeframe=tf,slug="test-"+tf,question="q",condition_id="cond-"+tf,
         start_ts=now-dur/2,end_ts=now+dur/2,fee_rate=.07,volume=1000,liquidity=1000,
         active=True,accepting=True,up_token="up",down_token="down")
  up={"bids":[(.75,1000)],"asks":[(.76,1000)],"ts":now,"tick":.01}
  down={"bids":[(.24,1000)],"asks":[(.25,1000)],"ts":now,"tick":.01}
  st,_=pp.book_stats(up,now)
  px=pp.maker_price(st)
  p=px+pp.evaluate_edge(px,px,st["spread"],.07,.75)["cost"]+edge
  with ExitStack() as es:
   vals={
    "discover":([m],0),"spot":{"source":"test","px":100,"fetched":now,"sigma":.01},
    "window_open":100,"fair_p_up":p,
    "_poly_market_intel":{"clob_pressure":0,"clob_valid":False}}
   for k,v in vals.items():es.enter_context(mock.patch.object(pp,k,return_value=v))
   es.enter_context(mock.patch.object(pp,"fetch_clob_book",side_effect=lambda t:up if t=="up" else down))
   return pp.scan(now)

 def place(self,res):
  with ExitStack() as es:
   for obj,k,v in [
    (pp,"PAPER_ONLY",False),(pp,"fundamentals",None),(pp,"intel_gate",(None,None)),
    (pp,"clob_gate",(None,None)),(pp,"is_poly_live_armed",True),(pp,"loss_pause_block",None),
    (pp,"coin_loss_cooldown",0),(prediction,"entry_block",None)]:
    if k in ("PAPER_ONLY","fundamentals"):es.enter_context(mock.patch.object(obj,k,v))
    else:es.enter_context(mock.patch.object(obj,k,return_value=v))
   es.enter_context(mock.patch.object(db,"get_poly_runtime",return_value={"poly_mode":"LIVE"}))
   es.enter_context(mock.patch.object(db,"is_entries_paused",return_value=False))
   es.enter_context(mock.patch.object(db,"pause_state",return_value={"live_paused":False,"paper_paused":False}))
   submitted=[]
   def fake(conn,c,size,order_row_id=None):
    if getattr(pp._parallel_paper,"on",False):return None
    submitted.append(size)
    cols={r[1] for r in conn.execute("PRAGMA table_info(prediction_poly_orders)")}
    if "mode" not in cols:conn.execute("ALTER TABLE prediction_poly_orders ADD COLUMN mode TEXT")
    conn.execute("UPDATE prediction_poly_orders SET mode='LIVE' WHERE id=?",(order_row_id,))
    return {"ok":True,"dry_run":False,"payload":{"price":c["maker_px"],"size_usd":size}}
   es.enter_context(mock.patch.object(pp,"_poly_live_entry_hook",side_effect=fake))
   result=pp.place_maker_orders(self.c,res)
   self.submitted=submitted
   return result

 def orders(self):
  return {pp._poly_fill_mode(r):dict(r) for r in self.c.execute("SELECT * FROM prediction_poly_orders")}

 def test_drift_separate_and_persistent(self):
  self.history()
  self.place(self.scan("1h",.10))
  o=self.orders()
  self.assertEqual(set(o),{"LIVE","PAPER"},o)
  self.assertAlmostEqual(o["LIVE"]["size_usd"],13.5)
  self.assertAlmostEqual(o["PAPER"]["size_usd"],5.0)
  self.c.close();self.c=db.connect()
  for mode,expected in (("LIVE",("NORMAL",1.0)),("PAPER",("SEVERE",.25))):
   mult,info=pg.sync_and_multiplier(self.c,mode=mode)
   self.assertEqual((info["state"],mult),expected)
   self.assertEqual(info["n_trades"],16)
   self.assertEqual(info["newly_processed"],0)
  lp=dg.sync(self.c,mode="LIVE");ppd=dg.sync(self.c,mode="PAPER")
  self.assertEqual((lp["state"],lp["multiplier"]),("NORMAL",1.0))
  self.assertNotEqual(ppd["state"],"NORMAL")
  self.assertEqual(lp["n_trades"],16)
  self.assertEqual(ppd["n_trades"],16)
  import dashboard
  with mock.patch.object(dashboard,"ro_connect",side_effect=lambda:db.connect()):
   d=dashboard._gb98g_drift_guards()
  self.assertEqual(d["LIVE"]["poly"]["state"],"NORMAL")
  self.assertEqual(d["PAPER"]["poly"]["state"],"SEVERE")
  self.assertEqual(d["PAPER"]["perps"]["multiplier"],ppd["multiplier"])

 def test_4h_passes_both_modes(self):
  r=self.scan("4h",.01)
  self.assertEqual(len(r["candidates"]),1,r["rows"])
  self.assertAlmostEqual(r["candidates"][0]["stressed_edge"],.01)
  self.place(r)
  self.assertEqual(set(self.orders()),{"LIVE","PAPER"})
  self.assertEqual(len(self.submitted),1)

 def test_1h_and_15m_reject(self):
  for tf in ("1h","15m"):
   r=self.scan(tf,.01)
   self.assertEqual(r["candidates"],[],r["rows"])
   self.assertEqual(r["rows"][0]["status"],"NO_EDGE")
   self.place(r)
   self.assertEqual(self.orders(),{})
  self.assertEqual(self.scan("4h",-.01)["candidates"],[])

 def test_thresholds_and_revert(self):
  self.assertIsNone(pp.price_band_gate(.73,"4h"))
  self.assertIsNone(pp.price_band_gate(.78,"4h"))
  self.assertIsNotNone(pp.price_band_gate(.72,"4h"))
  self.assertIsNotNone(pp.price_band_gate(.79,"4h"))
  with mock.patch.object(pp,"POLY_EDGE_BAR_4H",.05):
   self.assertEqual(self.scan("4h",.01)["candidates"],[])

 def test_shadow_logger(self):
  r=self.scan("4h",.01)
  # Use the shadow logger's recorded data fields.
  rec=r["_shadow_4h"][0]["rec"]
  rec.update(self.shadow_rec())
  n=pp.shadow_4h_log(self.c,r)
  self.assertGreater(n,0)

 def shadow_rec(self):
  return SHADOW_REC

SHADOW_REC={"sides":{"UP":{"entry":0.75,"fair":0.80,"bid":0.75,"ask":0.76}}}

if __name__=="__main__":
 unittest.main(verbosity=2)
