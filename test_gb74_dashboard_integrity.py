"""GB-74 regression tests: dashboard JS syntax, runtime render, and panel isolation."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

BASE = os.path.dirname(os.path.abspath(__file__))
DASH_PATH = os.path.join(BASE, "dashboard.py")


def extract_scripts(path=DASH_PATH):
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"<!doctype html>[\s\S]*?</html>", text, flags=re.I)
    assert m is not None, "HTML page not found in dashboard.py"
    html = m.group(0)
    scripts = re.findall(r"<script[^>]*>([\s\S]*?)<\/script>", html, flags=re.I)
    return html, scripts


class TestDashboardJSIntegrity(unittest.TestCase):
    def test_script_exists_and_no_const_band_reassignment(self):
        html, scripts = extract_scripts()
        self.assertGreaterEqual(len(scripts), 1)
        js = "\n".join(scripts)
        self.assertNotIn("if(_pr.band_label)band=_pr.band_label", js)
        self.assertIn("const band=_pr.band_label||", js)
        self.assertIn("function _safeR(", js)

    def test_node_syntax_check_if_available(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed on this machine")
        _, scripts = extract_scripts()
        for idx, sc in enumerate(scripts):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
                tf.write(sc)
                tmp = tf.name
            try:
                r = subprocess.run([node, "--check", tmp], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"node --check failed on script[{idx}]: {r.stderr}")
            finally:
                os.unlink(tmp)

    def test_dom_static_ids_match_js_references(self):
        html, scripts = extract_scripts()
        html_ids = set(re.findall(r'\bid=["\']([^"\']+)["\']', html))
        js = "\n".join(scripts)
        refs = set(re.findall(r'(?:document\.getElementById|\$)\(\s*["\']([^"\']+)["\']\s*\)', js))
        missing = sorted(refs - html_ids)
        self.assertEqual(missing, [], f"JS references missing DOM IDs: {missing}")

    def test_node_runtime_render_with_live_like_payload(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed on this machine")
        html, scripts = extract_scripts()
        state_payload = {
            "generated_at": "2026-12-26 10:30:00 UTC-6",
            "server_epoch": 1798302600.0,
            "desk_state": {"mode": "PAPER", "equity_usd": 1541.15, "day_start_equity": 1623.02, "kill_switch": 0, "updated_at": "2026-12-26 10:29:50 UTC-6"},
            "risk": {"POLY_BAND": [0.73, 0.78], "PAPER_STARTING_EQUITY_USD": 1000.0, "MAX_CONCURRENT_POSITIONS": 3, "POLY_MAX_OPEN": 3},
            "poly_arena": {"rules": {"band_min": 0.73, "band_max": 0.78, "band_max_15m": 0.77, "band_label": "15M: 73¢–77¢ · 1H/4H: 73¢–78¢", "max_open": 3, "hold_to_expiry": True}},
            "positions": [{"id": 365, "symbol": "BTC", "side": "LONG", "sleeve": "PERPS", "entry_price": 49275.0, "last_price": 49310.5, "size_usd": 538.2, "unrealized_usd": 0.38, "opened_at": "2026-12-26 10:16:33 UTC-6"}],
            "equity_curve": [{"at": "2026-12-26 09:00:00 UTC-6", "equity": 1550.0}, {"at": "2026-12-26 10:30:00 UTC-6", "equity": 1541.15}],
            "heartbeats": [{"agent": "HOUND", "health": "fresh", "age_s": 2}],
            "header_tickers": {"tickers": [{"sym": "BTC", "px": 49310.5, "pct_1h": -0.2}], "soak": {"clean_nights": 2, "target": 3, "paper_trades": 347, "hours_run": 107.8}, "uptime_s": 600},
            "scorecard": {"totals": {"closed": 161, "wins": 118, "losses": 43, "win_rate": 73.3, "net_pnl": -13.5, "profit_factor": 0.97, "fees": 6.7, "open": 1}, "by_sleeve": [], "by_symbol": []},
            "closed_positions": [], "events": [], "decisions": [], "trades": [], "orders": [],
        }
        reports_payload = {
            "ok": True,
            "generated_at": "2026-12-26 10:30:00 UTC-6",
            "total_runs": 1,
            "roster": [{"key": "hourly_chief", "name": "Hourly Chief Status Report", "short": "Hourly", "schedule": "Hourly", "status": "ACTIVE", "destination": "Telegram", "runs": 1, "last_run_at": "2026-12-26 10:00:14 UTC-6", "last_status": "SENT"}],
            "history": [{"id": 1, "report_key": "hourly_chief", "report_name": "Hourly Chief Status Report", "generated_at": "2026-12-26 10:00:14 UTC-6", "status": "SENT", "summary_text": "All clear."}],
        }
        runner = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.argv[2], "utf8");
const stateJson = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const reportsJson = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
const js = html.match(/<script[^>]*>([\s\S]*?)<\/script>/i)[1];
function makeEl(id, tag="div", attrs={}) {
  const classes = new Set((attrs.class||"").split(/\s+/).filter(Boolean));
  return {
    id, tagName: tag.toUpperCase(), _innerHTML: "",
    get innerHTML(){return this._innerHTML;}, set innerHTML(v){this._innerHTML=String(v);},
    textContent: "", value: "", checked: false, disabled: false, style: {}, dataset: {}, children: [],
    classList: {
      add(...cs){cs.forEach(c=>classes.add(c));}, remove(...cs){cs.forEach(c=>classes.delete(c));},
      toggle(c,f){if(f===undefined){classes.has(c)?classes.delete(c):classes.add(c);return classes.has(c);}f?classes.add(c):classes.delete(c);return f;},
      contains(c){return classes.has(c);},
    },
    getAttribute(k){return attrs[k]??null;}, setAttribute(k,v){attrs[k]=String(v);}, removeAttribute(k){delete attrs[k];},
    addEventListener(){}, dispatchEvent(){}, querySelector(){return null;}, querySelectorAll(){return [];}, closest(){return null;},
    appendChild(c){this.children.push(c);return c;}, remove(){}, focus(){}, scrollIntoView(){},
    getContext(){return new Proxy({},{get:()=>()=>{}});}, getBoundingClientRect(){return {width:800,height:300,top:0,left:0};},
    offsetWidth:800, offsetHeight:300,
  };
}
const byId = new Map();
for (const m of html.matchAll(/<([a-zA-Z0-9]+)([^>]*)>/g)) {
  const attrs = {};
  for (const am of m[2].matchAll(/([a-zA-Z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'))?/g)) attrs[am[1]] = am[2] ?? am[3] ?? "";
  if (attrs.id) byId.set(attrs.id, makeEl(attrs.id, m[1], attrs));
}
const errs = [];
const sandbox = {
  window: null,
  document: {
    hidden: false, visibilityState: "visible", title: "", body: makeEl("body","body"), documentElement: makeEl("html","html"),
    getElementById: id => byId.get(id) || null, querySelector: () => null, querySelectorAll: () => [],
    createElement: tag => makeEl("", tag), addEventListener(){},
  },
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  location: { href: "http://127.0.0.1:8787/", search: "", hash: "", reload(){} },
  navigator: { clipboard: { writeText: async () => {} } },
  fetch: async (u) => ({ ok: true, status: 200, json: async () => u.startsWith("/api/reports") ? reportsJson : stateJson }),
  console: { log(){}, warn(){}, error: (...a) => errs.push(a.join(" ")) },
  setTimeout: () => 1, setInterval: () => 1, clearTimeout(){}, clearInterval(){}, requestAnimationFrame(){},
  Intl, Date, Math, JSON, Object, Array, Number, String, Boolean, RegExp, Map, Set, Promise, Error, TypeError, URLSearchParams,
  encodeURIComponent, decodeURIComponent, parseInt, parseFloat, isNaN, isFinite, addEventListener(){},
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(js, sandbox, { filename: "dashboard.html.js" });
sandbox.render(stateJson);
sandbox.renderSwarm(stateJson);
sandbox.renderPoly(stateJson);
(async () => { await sandbox.refreshReports();
if (errs.length) { console.error("CONSOLE_ERRORS:", errs); process.exit(2); }
if (!byId.get("bfContainer").innerHTML.length) { console.error("EMPTY bfContainer"); process.exit(3); }
if (!byId.get("rpRoster").innerHTML.length) { console.error("EMPTY rpRoster"); process.exit(4); }
if (!byId.get("rpViewer").innerHTML.length) { console.error("EMPTY rpViewer"); process.exit(5); }
console.log("RUNTIME_RENDER_OK"); })().catch(e => { console.error(e); process.exit(9); });
"""
        with tempfile.TemporaryDirectory() as td:
            hp = os.path.join(td, "index.html")
            sp = os.path.join(td, "state.json")
            rp = os.path.join(td, "reports.json")
            jp = os.path.join(td, "run.js")
            with open(hp, "w", encoding="utf-8") as f: f.write(html)
            with open(sp, "w", encoding="utf-8") as f: json.dump(state_payload, f)
            with open(rp, "w", encoding="utf-8") as f: json.dump(reports_payload, f)
            with open(jp, "w", encoding="utf-8") as f: f.write(runner)
            res = subprocess.run([node, jp, hp, sp, rp], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"Runtime render failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}")
            self.assertIn("RUNTIME_RENDER_OK", res.stdout)



INTEL_FIXTURE = {
    "generated_at": 1798303980.86,
    "generated_iso": "2026-12-26T16:53:00Z",
    "refresh_sec": 45,
    "coins_order": ["BTC", "ETH", "SOL", "HYPE", "DOGE", "SUI", "WIF", "TAO", "XRP"],
    "ok": True,
    "stale": False,
    "age_sec": 12.0,
    "weights": {"book": 0.45, "flow": 0.30, "premium": 0.15, "funding": 0.10},
    "fear_greed": {"value": 28, "classification": "Fear", "live": 30, "intraday": {"15m": -0.1, "1h": 0.2, "4h": -0.4, "shift_pts": -1.0}},
    "shadow": {},
    "coins": {},
    "polymarket": {
        "ok": True,
        "stale": False,
        "age_sec": 6.0,
        "ts": 1798304003.9,
        "written_at": 1798304005.5,
        "clob_veto_threshold": 0.45,
        "band": [0.73, 0.78],
        "band_15m": [0.73, 0.77],
        "ready_count": 1,
        "markets": [],
    },
    "fundamentals": {
        "ok": True,
        "guard_status": "CLEAR",
        "feeds_ok": ["a", "b", "c", "d"],
        "feeds_total": 4,
        "updated_at": "2026-12-26 10:50:00 UTC-6",
        "updated_at_cst": "2026-12-26 10:50 CST",
        "shock_count": 0,
        "next_macro_events": [{"event_type": "NFP", "title": "US NFP Jobs Report", "cst": "2027-01-08 07:30 CST", "countdown": "12d 20h", "minutes_until": 18000}],
        "headlines": [{"title": "Macro headline", "source": "BBC", "category": "MACRO", "tags": ["MACRO"], "age_min": 5, "is_shock": False}],
    },
}
for _k in INTEL_FIXTURE["coins_order"]:
    INTEL_FIXTURE["coins"][_k] = {
        "mark": 100.0, "oracle": 100.1, "pressure": 0.05, "lean": "FLAT", "fresh": True,
        "narrative": _k + ": resting bids balanced.",
        "funding_annual_pct": 8.0, "open_interest_usd": 1_000_000,
        "book": {"imbalance": 0.02, "bands": {"0.25": {"bid_usd": 10, "ask_usd": 9}, "0.50": {"bid_usd": 20, "ask_usd": 18}, "1.00": {"bid_usd": 30, "ask_usd": 28}, "2.00": {"bid_usd": 40, "ask_usd": 38}}},
        "flow": {"imbalance": -0.1, "buy_ratio": 0.48, "buy_usd": 1000, "sell_usd": 1100, "delta_usd": -100, "trades": 12, "window_sec": 900},
        "premium": {"bps": 1.2, "pct": 0.012, "spot": 100.0, "hl_mark": 100.0},
        "pressure_components": {"book": 0.02, "flow": -0.1, "premium": 0.01, "funding": 0.0},
        "walls": [], "expected_move": {}, "coinbase_listed": True,
    }
INTEL_FIXTURE["coins"]["ETH"]["narrative"] = "ETH: taker flow leaning bid."
INTEL_FIXTURE["coins"]["ETH"]["pressure"] = 0.31
INTEL_FIXTURE["coins"]["ETH"]["lean"] = "LONG"
for _coin in ["BTC", "ETH", "SOL", "XRP"]:
    for _tf in ["15m", "1h", "4h"]:
        INTEL_FIXTURE["polymarket"]["markets"].append({
            "coin": _coin, "tf": _tf, "up_mid": 0.74, "down_mid": 0.26,
            "clob_pressure": 0.1, "clob_lean": "FLAT", "in_band": _tf == "15m" and _coin == "BTC",
            "oracle_status": "OK", "alignment": "ALIGNED", "t_left_sec": 400,
        })


class TestIntelTabRendersAllBays(unittest.TestCase):
    def test_i46_strip_uses_let_for_reassigned_band(self):
        _, scripts = extract_scripts()
        js = "\n".join(scripts)
        self.assertIn("let band=(P&&Array.isArray(P.band)", js)
        self.assertNotIn("const band=(P&&Array.isArray(P.band)", js)
        self.assertIn('console.error("[dashboard] "+n+" error:"', js)

    def test_intel_tab_renders_all_bays(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed on this machine")
        html, _ = extract_scripts()
        runner = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.argv[2], "utf8");
const intelJson = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const stateJson = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
const js = html.match(/<script[^>]*>([\s\S]*?)<\/script>/i)[1];
const listeners = [];
function makeEl(id, tag="div", attrs={}) {
  const classes = new Set((attrs.class||"").split(/\s+/).filter(Boolean));
  const el = {
    id, tagName: tag.toUpperCase(), _innerHTML: "", attrs, _writes: 0,
    get innerHTML(){return this._innerHTML;}, set innerHTML(v){this._innerHTML=String(v); this._writes++;},
    textContent: "", value: "", checked: false, disabled: false, hidden: false, style: {}, dataset: {}, children: [],
    classList: { add(){}, remove(){}, toggle(){return false;}, contains(c){return classes.has(c);} },
    getAttribute(k){return attrs[k]??null;}, setAttribute(k,v){attrs[k]=String(v);}, removeAttribute(k){delete attrs[k];},
    addEventListener(t,fn){listeners.push({type:t, fn});}, dispatchEvent(){}, querySelector(){return null;}, querySelectorAll(){return [];},
    closest(sel){ const last=sel.trim().split(/\s+/).pop(); if(last.startsWith(".")) return classes.has(last.slice(1))?el:null; if(last.startsWith("#")) return el.id===last.slice(1)?el:null; return null; },
    appendChild(c){this.children.push(c);return c;}, remove(){}, focus(){}, scrollIntoView(){},
    getContext(){return new Proxy({},{get:()=>()=>{}});}, getBoundingClientRect(){return {width:800,height:300,top:0,left:0};},
    offsetWidth:800, offsetHeight:300,
  };
  if (attrs["data-stage"]) el.dataset.stage = attrs["data-stage"];
  if (attrs["data-coin"]) el.dataset.coin = attrs["data-coin"];
  return el;
}
const byId = new Map();
const tabs = [];
for (const m of html.matchAll(/<([a-zA-Z0-9]+)([^>]*)>/g)) {
  const attrs = {};
  for (const am of m[2].matchAll(/([a-zA-Z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'))?/g)) attrs[am[1]] = am[2] ?? am[3] ?? "";
  if (attrs.id) byId.set(attrs.id, makeEl(attrs.id, m[1], attrs));
  if ((attrs.class||"").split(/\s+/).includes("htab")) tabs.push(makeEl("", m[1], attrs));
}
const errs = [];
let currentIntel = intelJson;
const sandbox = {
  window: null,
  document: {
    hidden: false, visibilityState: "visible", title: "", body: makeEl("body","body"), documentElement: makeEl("html","html"),
    getElementById: id => byId.get(id) || null, querySelector: () => null, querySelectorAll: () => [],
    createElement: tag => makeEl("", tag), addEventListener(t,fn){listeners.push({type:t, fn});},
  },
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  location: { href: "http://127.0.0.1:8787/", search: "", hash: "", reload(){} },
  navigator: { clipboard: { writeText: async () => {} } },
  fetch: async (u) => ({ ok: true, status: 200, json: async () => String(u).startsWith("/api/intel") ? currentIntel : stateJson }),
  console: { log(){}, warn:(...a)=>errs.push(a.join(" ")), error: (...a) => errs.push(a.map(x => x && x.stack ? x.stack : String(x)).join(" ")) },
  setTimeout: () => 1, setInterval: () => 1, clearTimeout(){}, clearInterval(){}, requestAnimationFrame(){},
  Intl, Date, Math, JSON, Object, Array, Number, String, Boolean, RegExp, Map, Set, Promise, Error, TypeError, URLSearchParams,
  encodeURIComponent, decodeURIComponent, parseInt, parseFloat, isNaN, isFinite,
  addEventListener(t,fn){listeners.push({type:t, fn});},
};
sandbox.window = sandbox;
vm.createContext(sandbox);
try { vm.runInContext(js, sandbox, { filename: "dashboard.html.js" }); } catch (e) { console.error("LOAD", e.stack); process.exit(8); }
function click(target){ const ev={target, preventDefault(){}, stopPropagation(){}}; for (const l of listeners) if (l.type==="click") { try { l.fn(ev); } catch(e){ errs.push("click "+e.stack);} } }
const tick = () => new Promise(r => setImmediate(r));
function fail(msg, code){ console.error(msg); process.exit(code); }
(async () => {
  await tick();
  const tab = tabs.find(t => t.dataset.stage === "intel");
  if (!tab) fail("NO_INTEL_TAB", 3);
  click(tab);
  await tick(); await tick();
  if (vm.runInContext("ui.stage", sandbox) !== "intel") fail("STAGE_NOT_INTEL", 3);
  const need = {
    i46Strip: ["Perps Intel", "15M", "Polymarket"],
    i46Perps: ["BTC", "ETH", "SOL", "XRP"],
    i46Poly: ["BTC", "15m", "UP"],
    i46Fund: ["MACRO", "Macro headline"],
  };
  for (const [id, bits] of Object.entries(need)) {
    const el = byId.get(id);
    if (!el || !el.innerHTML.length) fail("EMPTY " + id, 4);
    for (const b of bits) if (!el.innerHTML.includes(b)) fail("MISSING " + b + " in " + id, 5);
  }
  const writes = () => ["i46Strip","i46Perps","i46Poly","i46Fund","intelPills","inGauge"].map(id => byId.get(id)._writes).join(",");
  const w1 = writes();
  currentIntel = JSON.parse(JSON.stringify(intelJson));
  currentIntel.age_sec = 16;
  await sandbox.refreshIntel();
  await sandbox.refreshIntel();
  if (writes() !== w1) fail("REDREW_UNCHANGED " + w1 + " -> " + writes(), 6);
  const card = makeEl("", "div", {class: "i46-card", "data-coin": "ETH"});
  card.dataset.coin = "ETH";
  click(card);
  if (vm.runInContext("intelCoin", sandbox) !== "ETH") fail("COIN_NOT_ETH", 7);
  const read = (byId.get("inRead") && byId.get("inRead").innerHTML) || "";
  if (!read.includes("ETH")) fail("DEEP_DIVE_NOT_ETH " + read.slice(0, 120), 7);
  if (!/data-coin="ETH"/.test(byId.get("i46Perps").innerHTML) || !byId.get("i46Perps").innerHTML.includes("sel")) fail("CARD_SEL", 7);
  const selected = byId.get("i46Perps").innerHTML.match(/class="i46-card[^"]*sel[^"]*" data-coin="([A-Z]+)"/);
  if (!selected || selected[1] !== "ETH") fail("SELECTED " + (selected && selected[1]), 7);
  vm.runInContext("i46Strip=function(){throw new Error('boom-strip');}; INTEL46_SIG=null;", sandbox);
  for (const id of ["i46Strip","i46Perps","i46Poly","i46Fund"]) { byId.get(id).innerHTML = ""; byId.get(id).__h = undefined; }
  sandbox.renderIntel46();
  for (const id of ["i46Perps","i46Poly","i46Fund"]) {
    if (!byId.get(id).innerHTML.length) fail("ISOLATION_BLANK " + id, 8);
  }
  if (!errs.some(e => String(e).includes("boom-strip"))) fail("STRIP_ERROR_NOT_LOGGED", 8);
  const unexpected = errs.filter(e => !String(e).includes("boom-strip"));
  if (unexpected.length) fail("ERRORS " + unexpected.join(" | "), 2);
  console.log("INTEL_TAB_RENDER_OK");
})().catch(e => { console.error(e); process.exit(9); });
"""
        with tempfile.TemporaryDirectory() as td:
            hp = os.path.join(td, "index.html")
            ip = os.path.join(td, "intel.json")
            sp = os.path.join(td, "state.json")
            jp = os.path.join(td, "run.js")
            with open(hp, "w", encoding="utf-8") as f:
                f.write(html)
            with open(ip, "w", encoding="utf-8") as f:
                json.dump(INTEL_FIXTURE, f)
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"desk_state": {"mode": "PAPER"}, "positions": []}, f)
            with open(jp, "w", encoding="utf-8") as f:
                f.write(runner)
            res = subprocess.run([node, jp, hp, ip, sp], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"Intel tab render failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}")
            self.assertIn("INTEL_TAB_RENDER_OK", res.stdout)

if __name__ == "__main__":
    unittest.main()
