"""GB-81: dashboard scroll preservation across live refreshes.

Runs the dashboard's inline JS in a Node VM with a small real DOM (parses innerHTML into a
tree, tracks scrollTop/scrollLeft, resolves ids created dynamically) and checks that:
  * setHTML / setElHTML skip DOM writes entirely when the HTML string is unchanged;
  * Recent Lessons keeps its scroll position across render() ticks (ticking heartbeat ages)
    and when a new lesson arrives;
  * other scrollable panels (Kill & Trade Feed, Live Dispatches, mode-modal checks,
    Reports history/viewer, scrollable descendants/ancestors) keep their scroll;
  * every tab renders without JS errors.
Skipped automatically when Node is not installed (e.g. the Windows PC).
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DASH = os.path.join(BASE, "dashboard.py")


def _dashboard_html():
    src = open(DASH, encoding="utf-8").read()
    # The page HTML lives in a module-level triple-quoted string.
    best = ""
    for m in re.finditer(r'(?:r|R)?("""|\'\'\')(.*?)\1', src, re.S):
        body = m.group(2)
        if "<html" in body.lower() and "<script" in body.lower() and len(body) > len(best):
            best = body
    if not best:
        raise AssertionError("dashboard HTML not found")
    return best


def _state():
    lessons = [{"id": 200 - i, "symbol": "BTC" if i % 2 else "poly-sol-15m-up", "sleeve": "PERPS" if i % 2 else "PREDICTION",
                "created_at": "2026-12-26 1%d:00:00" % (i % 10), "lesson": "lesson text number %d about a losing trade" % i}
               for i in range(6)]
    agents = [{"name": n, "label": n, "health": "fresh", "fresh": True, "age_sec": 1.0 + i, "status": "ok"}
              for i, n in enumerate(["HOUND", "VAULT", "FLASH", "SHADOW", "ALARM", "BRAIN"])]
    closed = [{"id": 100 + i, "sleeve": "PREDICTION" if i % 2 else "PERPS", "symbol": "poly-btc-15m-up" if i % 2 else "BTC",
               "side": "LONG", "entry_price": 0.7, "last_price": 1.0, "size_usd": 10, "pnl_usd": 1.5 if i % 3 else -2.0,
               "closed_at": "2026-12-26 10:%02d:00" % (i % 60), "exit_reason": "settled -> $1"} for i in range(40)]
    decisions = [{"id": 300 + i, "action": "BUY" if i % 2 else "SKIP", "symbol": "ETH", "sleeve": "PERPS",
                  "created_at": "2026-12-26 10:%02d:00" % (i % 60), "detail": "decision %d" % i} for i in range(40)]
    checks = [{"id": "c%d" % i, "label": "Check %d" % i, "detail": "detail %d" % i, "severity": "ok" if i % 2 else "warn"}
              for i in range(14)]
    return {
        "desk_state": {"mode": "PAPER", "equity_usd": 1000},
        "today": "2026-12-26",
        "closed_positions": closed,
        "decisions": decisions,
        "events": [], "orders": [], "positions": [],
        "live_readiness": {"checks": checks, "checked_at": "2026-12-26 13:00:00 UTC-6",
                           "account_summary": {"total_equity_usd": 50.0}},
        "poly_live_readiness": {"ready": False, "checks": checks[:6], "note": "locked"},
        "intel_summary": {"age_sec": 5, "fresh": True},
        "gb50": {"heartbeats": {"agents": agents, "agents_total": len(agents), "agents_fresh": len(agents),
                                "fresh_seconds": 60, "stale_seconds": 300, "active_cooldowns": [],
                                "recent_cooldowns": [], "last_expired_cooldown": None,
                                "lessons": lessons, "lessons_total": 119, "lessons_today": 3},
                 "scorecard": {"views": {}}},
    }


def _reports():
    hist = [{"id": 50 - i, "report_key": "pulse", "report_name": "Pulse", "generated_at": "2026-12-26 %02d:00:00" % (i % 24),
             "status": "OK", "summary_text": "line\n" * 80} for i in range(30)]
    return {"ok": True, "roster": [{"key": "pulse", "name": "Pulse", "short": "Pulse", "schedule": "4h",
                                    "destination": "Telegram", "runs": 30}], "history": hist, "total_runs": 30}


RUNNER = r"""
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
sandbox.window = sandbox; vm.createContext(sandbox);
vm.runInContext(js, sandbox, {filename:"dashboard.html.js"});
const R = {}; const UI = vm.runInContext("ui", sandbox);
const clone = o => JSON.parse(JSON.stringify(o));
function tick(S, k){S.gb50.heartbeats.agents.forEach(a=>a.age_sec=(a.age_sec||0)+2*k); if(S.intel_summary) S.intel_summary.age_sec+=2*k; return S;}
sandbox.render(stateJson);

// helpers exist
R.hasHelpers = typeof sandbox.setElHTML==="function" && typeof sandbox.setHTML==="function";

// Recent Lessons present
let ls = byId("hb50") ? qsa(byId("hb50"), ".g50-scroll")[0] : null;
R.lessonsFound = !!ls;
R.lessonsText = ls ? ls.textContent.slice(0,60) : "";

// unchanged setHTML: no DOM write
const lw = byId("hb50LessonsWrap");
if (lw) { const w0 = lw._writes; sandbox.setHTML("hb50LessonsWrap", lw.__h); sandbox.setElHTML(lw, lw.__h); R.noopWrites = lw._writes - w0; }

// ticking ages across renders: same node, scroll kept
if (ls) { ls.scrollTop = 60; const n0 = ls;
  for (let k=1;k<=3;k++) sandbox.render(tick(clone(stateJson), k));
  ls = qsa(byId("hb50"), ".g50-scroll")[0];
  R.lessonsTick = {after: ls.scrollTop, sameNode: ls===n0}; }

// new lesson arrives: node replaced, scroll restored
if (ls) { ls.scrollTop = 45; const n0 = ls;
  const S = tick(clone(stateJson), 1);
  S.gb50.heartbeats.lessons = [{id:9999, symbol:"ETH", sleeve:"PERPS", created_at:"2026-12-26 13:30:00", lesson:"brand new lesson"}].concat(S.gb50.heartbeats.lessons.slice(0,5));
  S.gb50.heartbeats.lessons_total += 1; sandbox.render(S);
  ls = qsa(byId("hb50"), ".g50-scroll")[0];
  R.lessonsNew = {after: ls.scrollTop, replaced: ls!==n0, hasNew: ls.textContent.includes("brand new lesson")}; }
sandbox.render(stateJson);

// sidebar feeds
const kf = byId("killFeed"), df = byId("dispFeed");
kf.scrollTop = 200; df.scrollTop = 300;
for (let k=1;k<=2;k++) sandbox.render(tick(clone(stateJson), k));
R.feedsUnchanged = {kf: kf.scrollTop, df: df.scrollTop};
{ const S = clone(stateJson); S.closed_positions = [Object.assign({}, S.closed_positions[0], {id: 77777})].concat(S.closed_positions);
  S.decisions = [Object.assign({}, S.decisions[0], {id: 77778})].concat(S.decisions); sandbox.render(S);
  R.feedsNew = {kf: kf.scrollTop, df: df.scrollTop, kfHasNew: kf.innerHTML.length>0}; }

// generic: scrollable descendant + scrollable ancestor preserved when content changes
{ const host = byId("rpHistory"); host.innerHTML = '<div class="wrap"><div id="gb81inner" class="g50-scroll">x</div></div>'; host.__h = undefined;
  const inner = byId("gb81inner"); inner.scrollTop = 33; host.scrollTop = 12;
  sandbox.setElHTML(host, '<div class="wrap"><div id="gb81inner" class="g50-scroll">y</div></div>');
  R.generic = {inner: byId("gb81inner").scrollTop, self: host.scrollTop, changed: byId("gb81inner").textContent==="y"};
  // descendant without id, matched by position
  host.innerHTML = '<div class="wrap"><div class="g50-scroll">x</div></div>'; host.__h = undefined;
  qsa(host, ".g50-scroll")[0].scrollTop = 21; host.scrollLeft = 7;
  sandbox.setElHTML(host, '<div class="wrap"><div class="g50-scroll">z</div></div>');
  R.genericNoId = {inner: qsa(host, ".g50-scroll")[0].scrollTop, left: host.scrollLeft}; }

// mode modal checks
{ const mc = byId("modeChecks"); sandbox.renderModeModal(stateJson); mc.scrollTop = 40;
  const S = clone(stateJson); S.live_readiness.checks[0].detail = "detail changed"; sandbox.renderModeModal(S);
  R.modeChecks = {after: mc.scrollTop}; }

(async () => {
  // reports
  ui_stage_reports();
  await sandbox.refreshReports();
  const rh = byId("rpHistory"), rv = byId("rpViewer");
  rh.scrollTop = 70; rv.scrollTop = 120;
  sandbox.renderReports();
  R.reportsUnchanged = {hist: rh.scrollTop, view: rv.scrollTop};
  reportsJson.history = [Object.assign({}, reportsJson.history[0], {id: 999999})].concat(reportsJson.history);
  await sandbox.refreshReports();
  R.reportsNew = {hist: rh.scrollTop, view: rv.scrollTop, hasNew: rh.innerHTML.length > 0};

  // all tabs render
  R.tabs = {};
  for (const t of ["battlefield","swarm","poly","intel","reports"]) {
    try { UI.stage = t; sandbox.applyTabs(); sandbox.render(stateJson); if (t==="swarm") sandbox.renderSwarm(stateJson); if (t==="poly") sandbox.renderPoly(stateJson);
      const p = byId("stage-"+t); R.tabs[t] = p ? descendants(p).length : -1; } catch(e) { errs.push(t+": "+e.message); }
  }
  R.errs = errs;
  console.log(JSON.stringify(R));
})().catch(e => { console.error(e && e.stack || e); process.exit(9); });
function ui_stage_reports(){ try { UI.stage = "reports"; } catch(e){} }
"""


class TestGb81ScrollPreservation(unittest.TestCase):
    def test_static_wiring(self):
        src = open(DASH, encoding="utf-8").read()
        self.assertIn("function setElHTML(el,h)", src)
        self.assertIn("function gb81SnapScroll(el)", src)
        self.assertIn("function gb81RestoreScroll(el,snap)", src)
        self.assertIn('id="hb50LessonsWrap"', src)
        # No direct innerHTML writes left in the periodic renderers (only the helper itself,
        # the one-time swarm SVG build, the chart hover tooltip and the one-time hb50 slot scaffold).
        direct = [ln.strip() for ln in src.splitlines() if re.search(r"\.innerHTML\s*=", ln)]
        allowed = ("function setElHTML", "SW_BUILT=true", 'tip.innerHTML=', "gb81-slot")
        leftovers = [ln for ln in direct if not any(a in ln for a in allowed)]
        self.assertEqual(leftovers, [], leftovers)

    def _run_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed on this machine")
        html = _dashboard_html()
        with tempfile.TemporaryDirectory() as td:
            hp, sp, rp, jp = (os.path.join(td, n) for n in ("i.html", "s.json", "r.json", "t.js"))
            open(hp, "w", encoding="utf-8").write(html)
            open(sp, "w", encoding="utf-8").write(json.dumps(_state()))
            open(rp, "w", encoding="utf-8").write(json.dumps(_reports()))
            open(jp, "w", encoding="utf-8").write(RUNNER)
            res = subprocess.run([node, jp, hp, sp, rp], capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout.strip().splitlines()[-1])

    def test_node_scroll_preservation(self):
        out = self._run_node()
        self.assertEqual(out["errs"], [], out["errs"])
        self.assertTrue(out["hasHelpers"])
        self.assertTrue(out["lessonsFound"], out)
        self.assertEqual(out.get("noopWrites"), 0, out)
        self.assertEqual(out["lessonsTick"]["after"], 60, out)
        self.assertTrue(out["lessonsTick"]["sameNode"], out)
        self.assertTrue(out["lessonsNew"]["hasNew"], out)
        self.assertTrue(out["lessonsNew"]["replaced"], out)
        self.assertEqual(out["lessonsNew"]["after"], 45, out)
        self.assertEqual(out["feedsUnchanged"], {"kf": 200, "df": 300}, out)
        self.assertEqual(out["feedsNew"]["kf"], 200, out)
        self.assertEqual(out["feedsNew"]["df"], 300, out)
        self.assertEqual(out["generic"]["inner"], 33, out)
        self.assertEqual(out["generic"]["self"], 12, out)
        self.assertTrue(out["generic"]["changed"], out)
        self.assertEqual(out["genericNoId"]["inner"], 21, out)
        self.assertEqual(out["genericNoId"]["left"], 7, out)
        self.assertEqual(out["modeChecks"]["after"], 40, out)
        self.assertEqual(out["reportsUnchanged"], {"hist": 70, "view": 120}, out)
        self.assertEqual(out["reportsNew"]["hist"], 70, out)
        self.assertEqual(out["reportsNew"]["view"], 120, out)
        for t, n in out["tabs"].items():
            self.assertNotEqual(n, 0, (t, out["tabs"]))


if __name__ == "__main__":
    unittest.main()
