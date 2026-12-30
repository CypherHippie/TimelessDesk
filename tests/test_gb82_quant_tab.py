"""GB-83: [6] QUANT tab (lightweight, real-data quant cockpit) dashboard tests.

Checks:
  * /api/quant payload shape, cached speed (<500 ms), read-only behaviour, zero secret leakage;
  * empirical Monte Carlo percentiles are monotonic (p05 <= p25 <= p50 <= p75 <= p95) and only
    recompute when a trade closes;
  * clean handling of empty states (0 markouts, no closed trades, missing tables);
  * Node VM: switching to [6] QUANT renders all panels with zero JS errors, valid SVG charts,
    unchanged redraws skipped, Agent Terminal scroll preserved.
"""
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
DASH = os.path.join(BASE, "dashboard.py")

import dashboard  # noqa: E402
import db  # noqa: E402


def _dashboard_html():
    src = open(DASH, encoding="utf-8").read()
    best = ""
    for m in re.finditer(r'(?:r|R)?("""|\'\'\')(.*?)\1', src, re.S):
        body = m.group(2)
        if "<html" in body.lower() and "<script" in body.lower() and len(body) > len(best):
            best = body
    if not best:
        raise AssertionError("dashboard HTML not found")
    return best


def _sha(path):
    if not os.path.exists(path):
        return None
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


class _Server:
    def __enter__(self):
        dashboard._quant_cache["at"] = 0.0
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()
        return self

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()

    def get(self, path):
        port = self.srv.server_address[1]
        t = time.perf_counter()
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, path), timeout=30) as r:
            body = r.read()
            code = r.status
            enc = r.headers.get("Content-Encoding")
        ms = (time.perf_counter() - t) * 1000.0
        if enc == "gzip":
            body = gzip.decompress(body)
        return code, body, ms


def _reset_quant_cache():
    dashboard._quant_cache.update({"at": 0.0, "raw": None, "gz": None})


class TestGb83QuantApi(unittest.TestCase):
    def test_shape(self):
        q = dashboard.build_quant()
        self.assertTrue(q["ok"], q)
        for k in ("kpis", "score_ladder", "poly_depth", "trade_tape", "monte_carlo", "terminal", "quant_telemetry"):
            self.assertIn(k, q)
        self.assertTrue(q.get("measurement_only"))
        for f in q["trade_tape"].get("fills", []):
            for k in ("id", "status", "sleeve", "symbol", "side", "pnl_usd", "hold_min", "t_cst"):
                self.assertIn(k, f)
        self.assertLessEqual(q["trade_tape"].get("count", 0), 40)
        self.assertLessEqual(q["terminal"].get("count", 0), 40)
        scores = [c["score"] for c in q["score_ladder"].get("coins", []) if c["score"] is not None]
        self.assertEqual(scores, sorted(scores, reverse=True))
        for c in q["score_ladder"].get("coins", []):
            self.assertIn(c["risk"], ("NORMAL", "ELEVATED", "NO_BUYS", "UNKNOWN"))
            if c["score"] is not None:
                self.assertTrue(0.0 <= c["score"] <= 100.0)

    def test_trade_tape_excludes_bug_positions(self):
        conn = dashboard.ro_connect()
        try:
            ex = set(db.excluded_bug_ids(conn))
        finally:
            conn.close()
        q = dashboard.build_quant()
        ids = {f["id"] for f in q["trade_tape"].get("fills", [])}
        self.assertFalse(ids & ex, ids & ex)
        mc_ids = set(q["monte_carlo"].get("cum_ids", []))
        self.assertFalse(mc_ids & ex)

    def test_monte_carlo_monotonic_and_cached(self):
        dashboard._quant_mc_cache.update({"key": None, "value": None})
        q = dashboard.build_quant()
        mc = q["monte_carlo"]
        c0 = dashboard._quant_mc_cache["computes"]
        dashboard.build_quant()
        self.assertEqual(dashboard._quant_mc_cache["computes"], c0, "Monte Carlo recomputed without a new close")
        if not mc.get("sample_n"):
            self.skipTest("no closed trades in this DB")
        fan = mc["fan"]
        for i in range(len(fan["p05"])):
            self.assertLessEqual(fan["p05"][i], fan["p25"][i] + 1e-9)
            self.assertLessEqual(fan["p25"][i], fan["p50"][i] + 1e-9)
            self.assertLessEqual(fan["p50"][i], fan["p75"][i] + 1e-9)
            self.assertLessEqual(fan["p75"][i], fan["p95"][i] + 1e-9)
        self.assertEqual(len(fan["p50"]), mc["horizon"] + 1)
        self.assertEqual(len(mc["cum_pnl"]), mc["sample_n"])
        # deterministic: same key -> same fan
        dashboard._quant_mc_cache.update({"key": None, "value": None})
        fan2 = dashboard.build_quant()["monte_carlo"]["fan"]
        self.assertEqual(fan, fan2)

    def test_endpoint_fast_cached_and_pages_ok(self):
        with _Server() as s:
            code, body, _ = s.get("/")
            self.assertEqual(code, 200)
            self.assertIn(b'data-stage="quant"', body)
            self.assertIn(b'id="stage-quant"', body)
            code, _, _ = s.get("/api/state")
            self.assertEqual(code, 200)
            _reset_quant_cache()
            code, body, cold = s.get("/api/quant")
            self.assertEqual(code, 200)
            json.loads(body)
            code, body, warm = s.get("/api/quant")
            self.assertEqual(code, 200)
            self.assertLess(warm, 500.0, "cached /api/quant took %.1f ms" % warm)
            self.assertLess(cold, 3000.0, "cold /api/quant took %.1f ms" % cold)

    def test_no_secret_leakage_and_read_only(self):
        dbp = db.DB_PATH
        before = _sha(dbp)
        env_before = _sha(os.path.join(BASE, ".env"))
        risk_before = _sha(os.path.join(BASE, "risk.py"))
        with _Server() as s:
            _reset_quant_cache()
            _, body, _ = s.get("/api/quant")
        txt = body.decode("utf-8")
        self.assertIsNone(re.search(r"0x[0-9a-fA-F]{64}", txt), "possible private key in /api/quant")
        for name in ("HYPERLIQUID_API_SECRET", "POLYMARKET_PRIVATE_KEY", "TELEGRAM_BOT_TOKEN", "PRIVATE_KEY", "SECRET"):
            self.assertNotIn(name, txt)
        for name in ("HYPERLIQUID_API_SECRET", "POLYMARKET_PRIVATE_KEY", "TELEGRAM_BOT_TOKEN"):
            v = os.environ.get(name)
            if v and len(v) >= 8:
                self.assertNotIn(v, txt)
        self.assertEqual(before, _sha(dbp), "db.sqlite changed by /api/quant")
        self.assertEqual(env_before, _sha(os.path.join(BASE, ".env")))
        self.assertEqual(risk_before, _sha(os.path.join(BASE, "risk.py")))

    def test_empty_states(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "empty.sqlite")
            c = sqlite3.connect(p)
            c.execute("CREATE TABLE desk_state (id INTEGER PRIMARY KEY, mode TEXT, market_mode TEXT, equity_usd REAL)")
            c.execute("INSERT INTO desk_state VALUES (1, 'PAPER', 'CALM', 1000.0)")
            c.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, opened_at TEXT, closed_at TEXT, sleeve TEXT,"
                      " symbol TEXT, side TEXT, entry_price REAL, size_usd REAL, status TEXT, pnl_usd REAL,"
                      " filled_at TEXT, last_price REAL, remaining_frac REAL, realized_usd REAL, exit_reason TEXT)")
            c.commit()
            c.close()
            old = db.DB_PATH
            old_base = dashboard.BASE
            try:
                db.DB_PATH = p
                dashboard.BASE = td  # no intel snapshots here
                dashboard._quant_mc_cache.update({"key": None, "value": None})
                q = dashboard.build_quant()
            finally:
                db.DB_PATH = old
                dashboard.BASE = old_base
                dashboard._quant_mc_cache.update({"key": None, "value": None})
        self.assertTrue(q["ok"], q)
        self.assertEqual(q["monte_carlo"]["sample_n"], 0)
        self.assertIn("0 rows yet", q["monte_carlo"]["note"])
        self.assertEqual(q["trade_tape"]["count"], 0)
        self.assertEqual(q["terminal"]["count"], 0)
        self.assertEqual(q["score_ladder"]["count"], 0)
        self.assertEqual(q["poly_depth"]["count"], 0)
        self.assertEqual(q["kpis"]["fill_markouts_rows"], 0)
        json.dumps(q)

    def test_markup_lightweight(self):
        html = _dashboard_html()
        self.assertIn("[6] QUANT", html)
        for pid in ("qKpis", "qFan", "qTele", "qLadder", "qTape", "qDepth", "qTerm"):
            self.assertIn('id="%s"' % pid, html)
        self.assertIn('ui.stage==="quant"', html)
        quant_js = html[html.index("// GB-83: [6] QUANT tab"):html.index("function applyTabs(){")]
        self.assertNotIn("requestAnimationFrame", quant_js)
        self.assertNotIn("three", quant_js.lower().replace("three.js", "three"))
        self.assertNotIn(".innerHTML=", quant_js.replace(" ", ""))
        self.assertIn("setElHTML", quant_js)
        self.assertNotIn("filter:blur", html[html.index("/* GB-83"):html.index("/* GB-73: [5] REPORTS tab */")].replace(" ", ""))


HARNESS_PREFIX = r"""
const fs = require("fs"); const vm = require("vm");
const html = fs.readFileSync(process.argv[2], "utf8");
const stateJson = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const reportsJson = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
const js = html.match(/<script[^>]*>([\s\S]*?)<\/script>/i)[1];

// ---- tiny DOM ----
const VOID = new Set(["br","img","hr","input","meta","link","circle","path","line","rect","stop","polyline","polygon","ellipse","use"]);
let uid = 0;
function decode(s){return s;}
function makeEl(tag, attrs){
  attrs = attrs || {};
  const el = {nodeType:1, tagName:String(tag||"div").toUpperCase(), attrs:Object.assign({}, attrs), children:[], childNodes:[], parentNode:null,
    _scrollTop:0, _scrollLeft:0, style:{}, dataset:{}, value:"", checked:false, disabled:false, hidden:false, _uid:++uid, _writes:0,
    offsetWidth:800, offsetHeight:300};
  el.id = attrs.id || "";
  Object.defineProperty(el, "className", {get(){return el.attrs.class||"";}, set(v){el.attrs.class=String(v);}});
  const classes = () => new Set((el.attrs.class||"").split(/\s+/).filter(Boolean));
  el.classList = {add(...c){const s=classes();c.forEach(x=>s.add(x));el.attrs.class=[...s].join(" ");},
    remove(...c){const s=classes();c.forEach(x=>s.delete(x));el.attrs.class=[...s].join(" ");},
    contains(c){return classes().has(c);},
    toggle(c,f){const s=classes();const on=f===undefined?!s.has(c):!!f;on?s.add(c):s.delete(c);el.attrs.class=[...s].join(" ");return on;}};
  Object.defineProperty(el, "scrollTop", {get(){return el._scrollTop;}, set(v){el._scrollTop=Math.max(0,Number(v)||0);}});
  Object.defineProperty(el, "scrollLeft", {get(){return el._scrollLeft;}, set(v){el._scrollLeft=Math.max(0,Number(v)||0);}});
  el.scrollHeight = 1000; el.clientHeight = 150; el.scrollWidth = 1000; el.clientWidth = 300;
  Object.defineProperty(el, "innerHTML", {get(){return el._html||"";}, set(v){el._html=String(v);el._writes++;setChildren(el, parseHTML(String(v)));}});
  Object.defineProperty(el, "textContent", {get(){let t=el._text||"";for(const c of el.childNodes){t+=c.nodeType===3?c.text:(c.textContent||"");}return t;},
    set(v){el._text=String(v);setChildren(el, []);}});
  el.getAttribute = k => (k in el.attrs ? el.attrs[k] : null);
  el.setAttribute = (k,v) => {el.attrs[k]=String(v); if(k==="id") el.id=String(v);};
  el.removeAttribute = k => {delete el.attrs[k];};
  el.addEventListener = ()=>{}; el.removeEventListener=()=>{}; el.dispatchEvent=()=>{};
  el.appendChild = c => {c.parentNode=el; el.children.push(c); el.childNodes.push(c); return c;};
  el.remove = ()=>{}; el.focus=()=>{}; el.scrollIntoView=()=>{};
  el.closest = ()=>null;
  el.getContext = ()=>new Proxy({},{get:()=>()=>{}});
  el.getBoundingClientRect = ()=>({width:800,height:300,top:0,left:0});
  el.querySelectorAll = sel => qsa(el, sel);
  el.querySelector = sel => qsa(el, sel)[0] || null;
  el.contains = n => {let p=n; while(p){if(p===el) return true; p=p.parentNode;} return false;};
  return el;
}
function setChildren(el, nodes){for(const c of el.childNodes) c.parentNode=null; el.childNodes=nodes; el.children=nodes.filter(n=>n.nodeType===1); for(const c of nodes) c.parentNode=el;}
function descendants(el, out){out=out||[]; for(const c of el.children){out.push(c); descendants(c,out);} return out;}
function matchSel(n, sel){sel=sel.trim(); if(sel==="*") return true;
  if(sel==="[id]") return !!n.id;
  if(sel.startsWith("#")) return n.id===sel.slice(1);
  if(sel.startsWith(".")) return (n.attrs.class||"").split(/\s+/).includes(sel.slice(1));
  return n.tagName===sel.toUpperCase();}
function qsa(root, sel){const parts=String(sel).split(",").map(s=>s.trim());return descendants(root).filter(n=>parts.some(p=>matchSel(n,p)));}
function parseAttrs(s){const a={}; const re=/([^\s=\/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g; let m;
  while((m=re.exec(s))){a[m[1]] = m[2]!==undefined?m[2]:(m[3]!==undefined?m[3]:(m[4]!==undefined?m[4]:""));} return a;}
function parseHTML(str){
  const root = {children:[], childNodes:[]}; const stack=[root];
  const re = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9-]+)\s*>|<([a-zA-Z][a-zA-Z0-9-]*)((?:[^>"']|"[^"]*"|'[^']*')*)\/?>|([^<]+)/g; let m;
  const push=(n)=>{const top=stack[stack.length-1]; top.childNodes.push(n); if(n.nodeType===1) top.children.push(n); if(top!==root) n.parentNode=top;};
  while((m=re.exec(str))){
    if(m[0].startsWith("<!--")) continue;
    if(m[1]){const t=m[1].toUpperCase(); for(let i=stack.length-1;i>0;i--){if(stack[i].tagName===t){stack.length=i;break;}} continue;}
    if(m[2]){const el=makeEl(m[2], parseAttrs(m[3]||"")); push(el); if(!VOID.has(m[2].toLowerCase()) && !/\/>$/.test(m[0])) stack.push(el); continue;}
    if(m[4]!==undefined){push({nodeType:3, text:decode(m[4]), parentNode:null});}
  }
  return root.childNodes;
}
// Build document from the static page markup (body only matters).
const docRoot = makeEl("#document");
const bodyM = html.match(/<body[^>]*>([\s\S]*)<\/body>/i);
setChildren(docRoot, parseHTML(bodyM ? bodyM[1] : html).filter(n=>n.nodeType===1 && n.tagName!=="SCRIPT"));
// drop script contents parsed as elements: remove SCRIPT nodes
for (const n of descendants(docRoot)) if (n.tagName==="SCRIPT" && n.parentNode){const p=n.parentNode; p.children=p.children.filter(c=>c!==n); p.childNodes=p.childNodes.filter(c=>c!==n);}
function byId(id){return descendants(docRoot).find(n=>n.id===id) || null;}
const documentElement = makeEl("html"); const body = makeEl("body");
const document = {hidden:false, visibilityState:"visible", title:"", body, documentElement,
  getElementById: id => byId(id), querySelector: sel => qsa(docRoot, sel)[0] || null, querySelectorAll: sel => qsa(docRoot, sel),
  createElement: tag => makeEl(tag), createElementNS: (ns, tag) => makeEl(tag), createTextNode: t => ({nodeType:3, text:String(t)}),
  addEventListener(){}, removeEventListener(){}};
const errs = [];
const sandbox = {document, localStorage:{getItem:()=>null,setItem(){},removeItem(){}}, sessionStorage:{getItem:()=>null,setItem(){}},
  location:{href:"http://127.0.0.1:8787/",search:"",hash:"",reload(){}}, navigator:{clipboard:{writeText:async()=>{}}},
  fetch: async (u) => ({ok:true,status:200,json: async () => String(u).startsWith("/api/reports") ? reportsJson : stateJson}),
  console:{log(){},warn(){},error:(...a)=>errs.push(a.join(" "))},
  setTimeout:()=>1, setInterval:()=>1, clearTimeout(){}, clearInterval(){}, requestAnimationFrame(){},
  MutationObserver: function(){return {observe(){},disconnect(){}};},
  Intl, Date, Math, JSON, Object, Array, Number, String, Boolean, RegExp, Map, Set, Promise, Error, TypeError, URLSearchParams,
  encodeURIComponent, decodeURIComponent, parseInt, parseFloat, isNaN, isFinite, addEventListener(){}, scrollX:0, scrollY:0, scrollTo(){}};
"""

NODE_BODY = r"""
sandbox.window = sandbox; vm.createContext(sandbox);
vm.runInContext(js, sandbox, {filename:"dashboard.html.js"});
const R = {errs};
const UI = vm.runInContext("ui", sandbox);
const clone = o => JSON.parse(JSON.stringify(o));
(async () => {
  sandbox.render(stateJson);
  R.quantFetchesBefore = fetches.filter(u => u.startsWith("/api/quant")).length;
  UI.stage = "quant"; sandbox.applyTabs();
  R.tabOn = (byId("stage-quant").attrs.class || "").includes("on");
  await sandbox.refreshQuant();
  R.quantFetches = fetches.filter(u => u.startsWith("/api/quant")).length;
  const ids = ["qKpis","qFan","qTele","qLadder","qTape","qDepth","qTerm"];
  R.panels = {};
  for (const id of ids) { const e = byId(id); R.panels[id] = e ? descendants(e).length : -1; }
  R.fanSvg = byId("qFan").innerHTML.includes("<svg") && (byId("qFan").innerHTML.match(/<path /g) || []).length;
  R.tapeSvg = byId("qTape").innerHTML.includes("<svg") && descendants(byId("qTape")).filter(n => n.tagName === "CIRCLE" || n.tagName === "RECT").length;
  R.kpis = descendants(byId("qKpis")).filter(n => (n.attrs.class || "") === "q-kpi").length;
  R.ladderRows = descendants(byId("qLadder")).filter(n => (n.attrs.class || "") === "q-lrow").length;
  R.depthMk = descendants(byId("qDepth")).filter(n => (n.attrs.class || "") === "q-mk").length;
  R.termLines = descendants(byId("qTerm")).filter(n => (n.attrs.class || "") === "q-tl").length;
  R.meta = byId("qMeta").textContent;
  // unchanged redraw skipped
  const w0 = {}; ids.forEach(id => w0[id] = byId(id)._writes);
  sandbox.renderQuant(); sandbox.renderQuant();
  R.noopWrites = ids.reduce((a, id) => a + (byId(id)._writes - w0[id]), 0);
  // terminal scroll preserved when a new line arrives
  const term = byId("qTerm"); term.scrollTop = 140;
  const Q2 = clone(quantJson);
  Q2.terminal.lines = [{src:"DESK", kind:"event", at:"2026-12-26 15:30:00 UTC-6", t_cst:"15:30:00", tag:"START", symbol:null, msg:"new line"}].concat(Q2.terminal.lines);
  quantJson = Q2;
  await sandbox.refreshQuant();
  R.termScroll = {after: byId("qTerm").scrollTop, hasNew: byId("qTerm").textContent.includes("new line")};
  const dep = byId("qDepth"); dep.scrollTop = 90;
  const Q3 = clone(quantJson); Q3.poly_depth.markets[0].bid = 0.5;
  quantJson = Q3; await sandbox.refreshQuant();
  R.depthScroll = byId("qDepth").scrollTop;
  // one broken panel never blanks the others
  const Q4 = clone(quantJson); Q4.monte_carlo = {sample_n: 3, cum_pnl: "broken", fan: 5};
  quantJson = Q4; await sandbox.refreshQuant();
  R.isolated = descendants(byId("qLadder")).filter(n => (n.attrs.class || "") === "q-lrow").length;
  // empty state
  quantJson = {ok:true, generated_at:"2026-12-26 15:00:00 UTC-6", kpis:{}, score_ladder:{coins:[]}, poly_depth:{markets:[]},
               trade_tape:{fills:[]}, monte_carlo:{sample_n:0, note:"0 rows yet"}, terminal:{lines:[]},
               quant_telemetry:{fill_markouts:{total:0}}};
  await sandbox.refreshQuant();
  R.empty = {fan: byId("qFan").textContent, tele: byId("qTele").textContent.includes("0 rows yet"), term: byId("qTerm").textContent};
  // other tabs still fine
  R.tabs = {};
  for (const t of ["battlefield","swarm","poly","intel","reports","quant"]) {
    try { UI.stage = t; sandbox.applyTabs(); sandbox.render(stateJson);
      const p = byId("stage-"+t); R.tabs[t] = p ? descendants(p).length : -1; } catch(e) { errs.push(t+": "+e.message); }
  }
  console.log(JSON.stringify(R));
})().catch(e => { console.error(e && e.stack || e); process.exit(9); });
"""


def _quant_fixture():
    fan = {k: [0.0 + i * s for i in range(31)] for k, s in (("p05", -2.0), ("p25", -1.0), ("p50", 0.1), ("p75", 1.0), ("p95", 2.0))}
    return {
        "ok": True, "generated_at": "2026-12-26 15:25:00 UTC-6", "measurement_only": True,
        "kpis": {"mode": "PAPER", "equity_usd": 1550.12, "paper_pnl_usd": -4.79, "sharpe_per_trade": -0.004, "win_rate": 0.74,
                 "closed_n": 172, "regime": "CALM", "risk": "NORMAL", "open_exposure_usd": 1643.0, "perps_exposure_usd": 1619.8,
                 "poly_exposure_usd": 23.2, "fill_markouts_rows": 6, "alpha_pnl_usd": -25.4, "beta_pnl_usd": 15.5},
        "monte_carlo": {"sample_n": 20, "last_closed_id": 375, "paths": 500, "horizon": 30,
                        "cum_pnl": [(-1) ** i * i * 0.7 for i in range(20)], "fan": fan, "total_pnl_usd": -4.55,
                        "var95_trade_usd": 10.2, "max_hist_dd_usd": 105.3,
                        "terminal": {"p05": -59.3, "p50": -0.3, "p95": 51.1, "prob_loss": 0.5, "var95_horizon_usd": 59.3, "dd95_usd": 75.9}},
        "score_ladder": {"coins": [{"coin": c, "rank": i + 1, "score": 60 - i * 4, "pressure": 0.2 - i * 0.08, "direction": "FLAT",
                                    "risk": "NORMAL", "votes": {"long": 2, "short": 3, "abstain": 4},
                                    "hound": {"direction": "SHORT"}, "funding_annual_pct": 5.0, "oi_change_pct": 0.1}
                                   for i, c in enumerate(["SOL", "BTC", "ETH", "DOGE"])],
                         "count": 4, "snapshot_age_s": 12, "score_formula": "score = 50 + 50 x Intel pressure"},
        "poly_depth": {"count": 2, "clob_live_count": 1, "band": [0.73, 0.78], "band_15m": [0.73, 0.77], "markets": [
            {"coin": "BTC", "tf": "15m", "best_side": "DOWN", "bid": 0.74, "ask": 0.75, "mid": 0.745, "spread_cents": 1.0,
             "spread_pct": 1.3, "p_est": 0.78, "edge_pct": 3.0, "in_band": True, "liquidity_usd": 8000, "t_left_sec": 300,
             "down": {"bid_usd": 100, "ask_usd": 80}, "up": {"bid_usd": 10, "ask_usd": 12},
             "clob": {"down": {"bids": [[0.74, 100], [0.73, 200]], "asks": [[0.75, 50], [0.76, 90]], "age_s": 2}}},
            {"coin": "ETH", "tf": "1h", "best_side": "UP", "bid": 0.6, "ask": 0.62, "mid": 0.61, "spread_cents": 2.0,
             "spread_pct": 3.2, "p_est": 0.6, "edge_pct": -1.0, "in_band": False, "oracle_status": "OFF_BAND",
             "liquidity_usd": 2000, "t_left_sec": 1200, "up": {"bid_usd": 300, "ask_usd": 200}, "down": {}, "clob": None}]},
        "trade_tape": {"count": 6, "open_count": 1, "closed_count": 5, "fills": [
            {"id": 370 + i, "status": "OPEN" if i == 0 else "CLOSED", "sleeve": "POLY 15M" if i % 2 else "PERPS",
             "symbol": "BTC", "side": "LONG", "pnl_usd": (3.0 if i % 3 else -4.0), "pnl_kind": "realized", "hold_min": 12.0,
             "t_cst": "15:%02d:00" % i, "t_epoch": 1798319000 + i * 600} for i in range(6)]},
        "terminal": {"count": 40, "lines": [{"src": "ORACLE", "kind": "decision", "at": "2026-12-26 15:%02d:00 UTC-6" % (i % 60),
                                             "t_cst": "15:%02d:00" % (i % 60), "tag": "SCAN", "symbol": "SCAN",
                                             "msg": "scan line %d" % i} for i in range(40)]},
        "quant_telemetry": {"fill_markouts": {"total": 6, "pending": 0, "by_sleeve": {
            "PERPS": {"rows": 1, "n_10s": 1, "avg_10s_bps": 0.0, "n_60s": 1, "avg_60s_bps": -1.2, "n_5m": 1, "avg_5m_bps": -10.1},
            "PREDICTION": {"rows": 5, "n_10s": 5, "avg_10s_cents": -5.7, "n_60s": 5, "avg_60s_cents": 5.9, "n_5m": 5, "avg_5m_cents": 14.1}}},
            "information_coefficient": {"poly_edge": {"n": 147, "ic": -0.02}},
            "perps_alpha_beta": {"n": 25, "alpha_pnl_usd": -25.4, "btc_beta_pnl_usd": 15.5, "total_perps_pnl_usd": -9.9,
                                 "beta_to_btc": 0.23, "alpha_per_trade_pct": -0.22, "r_squared": 0.05}},
    }


class TestGb83QuantNode(unittest.TestCase):
    def test_node_quant_tab(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed on this machine")
        prefix = HARNESS_PREFIX.replace(
            'fetch: async (u) => ({ok:true,status:200,json: async () => String(u).startsWith("/api/reports") ? reportsJson : stateJson}),',
            'fetch: async (u) => {fetches.push(String(u)); return {ok:true,status:200,json: async () => String(u).startsWith("/api/quant") ? quantJson : (String(u).startsWith("/api/reports") ? reportsJson : stateJson)};},')
        self.assertIn("quantJson", prefix)
        runner = ("const fetches = [];\n"
                  + prefix + "\nlet quantJson = JSON.parse(fs.readFileSync(process.argv[5], 'utf8'));\n" + NODE_BODY)
        html = _dashboard_html()
        with tempfile.TemporaryDirectory() as td:
            hp, sp, rp, qp, jp = (os.path.join(td, n) for n in ("i.html", "s.json", "r.json", "q.json", "t.js"))
            open(hp, "w", encoding="utf-8").write(html)
            open(sp, "w", encoding="utf-8").write(json.dumps({"desk_state": {"mode": "PAPER", "equity_usd": 1000},
                                                              "today": "2026-12-26", "closed_positions": [], "decisions": [],
                                                              "events": [], "orders": [], "positions": []}))
            open(rp, "w", encoding="utf-8").write(json.dumps({"ok": True, "roster": [], "history": []}))
            open(qp, "w", encoding="utf-8").write(json.dumps(_quant_fixture()))
            open(jp, "w", encoding="utf-8").write(runner)
            res = subprocess.run([node, jp, hp, sp, rp, qp], capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertEqual(out["errs"], [], out["errs"])
        self.assertTrue(out["tabOn"], out)
        self.assertEqual(out["quantFetchesBefore"], 0, "quant endpoint polled before the tab was opened")
        for k, v in out["panels"].items():
            self.assertGreater(v, 0, (k, out))
        self.assertGreaterEqual(out["fanSvg"], 4, out)
        self.assertGreaterEqual(out["tapeSvg"], 6, out)
        self.assertEqual(out["kpis"], 7, out)
        self.assertEqual(out["ladderRows"], 4, out)
        self.assertEqual(out["depthMk"], 2, out)
        self.assertEqual(out["termLines"], 40, out)
        self.assertEqual(out["noopWrites"], 0, out)
        self.assertEqual(out["termScroll"]["after"], 140, out)
        self.assertTrue(out["termScroll"]["hasNew"], out)
        self.assertEqual(out["depthScroll"], 90, out)
        self.assertEqual(out["isolated"], 4, out)
        self.assertIn("0 rows yet", out["empty"]["fan"], out)
        self.assertTrue(out["empty"]["tele"], out)
        self.assertIn("0 rows yet", out["empty"]["term"], out)
        for t, n in out["tabs"].items():
            self.assertGreater(n, 0, (t, out))


if __name__ == "__main__":
    unittest.main()
