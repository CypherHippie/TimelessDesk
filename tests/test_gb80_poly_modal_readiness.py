"""GB-80: read-only Polymarket LIVE readiness in the PAPER->LIVE mode modal."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

DASH_PATH = os.path.join(BASE, "dashboard.py")
RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"
SECRET_KEYS = ("POLYMARKET_PRIVATE_KEY", "POLYMARKET_API_SECRET", "POLYMARKET_API_KEY", "POLYMARKET_API_PASSPHRASE",
               "HYPERLIQUID_API_SECRET")


def _sha(p):
    with open(p, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _secret_values():
    vals = []
    try:
        with open(os.path.join(BASE, ".env"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    v = v.strip().strip('"').strip("'")
                    if k.strip() in SECRET_KEYS and len(v) >= 8:
                        vals.append(v)
    except Exception:
        pass
    for k in SECRET_KEYS:
        v = os.environ.get(k)
        if v and len(v) >= 8:
            vals.append(v)
    return vals


def _html_and_js():
    with open(DASH_PATH, encoding="utf-8") as f:
        text = f.read()
    html = re.search(r"<!doctype html>[\s\S]*?</html>", text, flags=re.I).group(0)
    return text, html


class TestPolyReadinessPayload(unittest.TestCase):
    def _snap(self):
        import dashboard
        dashboard.poly_live_readiness_snapshot()
        deadline = time.time() + 15
        while time.time() < deadline:
            p = dashboard.poly_live_readiness_snapshot()
            geo = [c for c in p.get("checks", []) if c.get("id") == "poly_geoblock"]
            if geo and "background" not in geo[0].get("detail", ""):
                return p
            time.sleep(0.3)
        return dashboard.poly_live_readiness_snapshot()

    def test_shape(self):
        p = self._snap()
        self.assertIsInstance(p["ready"], bool)
        self.assertIn(p["status"], ("READY", "LOCKED IN PAPER"))
        self.assertIsInstance(p["blockers"], list)
        self.assertIsInstance(p["note"], str)
        self.assertIn("Hyperliquid", p["note"])
        ids = [c["id"] for c in p["checks"]]
        for want in ("poly_wallet", "poly_sdk", "poly_geoblock", "poly_env_lock", "poly_paper_only", "poly_kill_switch"):
            self.assertIn(want, ids)
        for c in p["checks"]:
            for k in ("id", "label", "ok", "detail", "severity"):
                self.assertIn(k, c)
            self.assertIsInstance(c["ok"], bool)
            self.assertIn(c["severity"], ("ok", "warn", "err"))
        json.dumps(p)

    def test_locks_reported_and_still_locked(self):
        import prediction_poly
        p = self._snap()
        self.assertTrue(prediction_poly.PAPER_ONLY, "prediction_poly.PAPER_ONLY must stay True")
        by = {c["id"]: c for c in p["checks"]}
        self.assertFalse(by["poly_paper_only"]["ok"])
        self.assertFalse(p["ready"])
        self.assertEqual(p["status"], "LOCKED IN PAPER")

    def test_no_secret_leakage(self):
        import dashboard
        blob = json.dumps(self._snap())
        st = json.dumps(dashboard.build_state(), default=str)
        self.assertIn("poly_live_readiness", json.loads(st))
        for v in _secret_values():
            self.assertNotIn(v, blob)
            self.assertNotIn(v, st)

    def test_snapshot_never_blocks_and_survives_errors(self):
        import dashboard
        import poly_live_exec
        orig = poly_live_exec.live_readiness
        saved = dict(dashboard._poly_rd)
        try:
            def boom(*a, **k):
                raise RuntimeError("simulated failure")
            poly_live_exec.live_readiness = boom
            dashboard._poly_rd.update(at=0.0, payload=None, busy=False, geo=None)
            t = time.time()
            p = dashboard.poly_live_readiness_snapshot()
            self.assertLess(time.time() - t, 2.0)
            time.sleep(0.5)
            p = dashboard.poly_live_readiness_snapshot()
            self.assertFalse(p["ready"])
            self.assertTrue(p["checks"])
            json.dumps(p)
        finally:
            poly_live_exec.live_readiness = orig
            dashboard._poly_rd.update(saved)
            dashboard._poly_rd["at"] = 0.0

    def test_cold_snapshot_is_fast(self):
        import dashboard
        saved = dict(dashboard._poly_rd)
        try:
            dashboard._poly_rd.update(at=0.0, payload=None, busy=False)
            t = time.time()
            dashboard.poly_live_readiness_snapshot()
            self.assertLess(time.time() - t, 1.5, "cold poly readiness must not block /api/state on geoblock network")
        finally:
            time.sleep(0.2)
            dashboard._poly_rd["at"] = 0.0

    def test_risk_unchanged(self):
        self.assertEqual(_sha(os.path.join(BASE, "risk.py")), RISK_SHA)


class TestModeModalRender(unittest.TestCase):
    def test_markup_present(self):
        _, html = _html_and_js()
        for s in ('id="polyReadySection"', 'id="polyModeChecks"', 'id="polyReadyPill"', 'id="polyReadyNote"',
                  "Polymarket LIVE Readiness", "Hyperliquid LIVE Readiness", 'id="modeChecks"'):
            self.assertIn(s, html)

    def _run_node(self, poly_payload, include=True):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed on this machine")
        _, html = _html_and_js()
        state = {"desk_state": {"mode": "PAPER", "live_max_usd": 0},
                 "live_readiness": {"checks": [{"id": "agent", "label": "API agent", "detail": "valid", "severity": "ok"}],
                                    "account_summary": {"total_equity_usd": 0}}}
        if include:
            state["poly_live_readiness"] = poly_payload
        runner = r"""
const fs = require("fs"); const vm = require("vm");
const html = fs.readFileSync(process.argv[2], "utf8");
const stateJson = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const js = html.match(/<script[^>]*>([\s\S]*?)<\/script>/i)[1];
function makeEl(id){const classes=new Set();return {id,_h:"",get innerHTML(){return this._h;},set innerHTML(v){this._h=String(v);},
 textContent:"",value:"",disabled:false,style:{},dataset:{},className:"",
 classList:{add(...c){c.forEach(x=>classes.add(x));},remove(...c){c.forEach(x=>classes.delete(x));},contains(c){return classes.has(c);},toggle(){return false;}},
 getAttribute(){return null;},setAttribute(){},removeAttribute(){},addEventListener(){},querySelector(){return null;},querySelectorAll(){return [];},
 appendChild(c){return c;},getContext(){return new Proxy({},{get:()=>()=>{}});},getBoundingClientRect(){return {width:800,height:300};}};}
const byId=new Map();
for (const m of html.matchAll(/<([a-zA-Z0-9]+)([^>]*)>/g)){const a=/\bid="([^"]+)"/.exec(m[2]); if(a) byId.set(a[1], makeEl(a[1]));}
const sandbox={document:{hidden:false,body:makeEl("body"),documentElement:makeEl("html"),getElementById:id=>byId.get(id)||null,querySelector:()=>null,querySelectorAll:()=>[],createElement:t=>makeEl(""),addEventListener(){}},
 localStorage:{getItem:()=>null,setItem(){},removeItem(){}},sessionStorage:{getItem:()=>null,setItem(){}},
 location:{href:"http://127.0.0.1:8787/",search:"",hash:"",reload(){}},navigator:{},fetch:async()=>({ok:true,status:200,json:async()=>stateJson}),
 console:{log(){},warn(){},error(){}},setTimeout:()=>1,setInterval:()=>1,clearTimeout(){},clearInterval(){},requestAnimationFrame(){},
 Intl,Date,Math,JSON,Object,Array,Number,String,Boolean,RegExp,Map,Set,Promise,Error,addEventListener(){}};
sandbox.window=sandbox; vm.createContext(sandbox);
vm.runInContext(js, sandbox, {filename:"dash.js"});
byId.get("ovMode").classList.add("on");
sandbox.renderModeModal(stateJson);
sandbox.renderModeModal({});
sandbox.renderModeModal(stateJson);
console.log(JSON.stringify({hl: byId.get("modeChecks").innerHTML, poly: byId.get("polyModeChecks").innerHTML,
  pill: byId.get("polyReadyPill").textContent, note: byId.get("polyReadyNote").textContent}));
"""
        with tempfile.TemporaryDirectory() as td:
            hp, sp, jp = (os.path.join(td, n) for n in ("i.html", "s.json", "r.js"))
            open(hp, "w", encoding="utf-8").write(html)
            open(sp, "w", encoding="utf-8").write(json.dumps(state))
            open(jp, "w", encoding="utf-8").write(runner)
            res = subprocess.run([node, jp, hp, sp], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout.strip().splitlines()[-1])

    def test_renders_both_sections(self):
        payload = {"ready": False, "status": "LOCKED IN PAPER", "note": "The PAPER switch arms Hyperliquid Perps. Polymarket stays locked in PAPER.",
                   "blockers": ["x"], "checks": [
                       {"id": "poly_wallet", "label": "Polymarket Wallet Key", "ok": True, "detail": "POLYMARKET_PRIVATE_KEY configured", "severity": "ok"},
                       {"id": "poly_sdk", "label": "Polymarket CLOB SDK", "ok": False, "detail": "not installed", "severity": "err"},
                       {"id": "poly_geoblock", "label": "Polymarket Geoblock", "ok": True, "detail": "Clear (MX/VER)", "severity": "ok"},
                       {"id": "poly_env_lock", "label": "POLYMARKET_LIVE_ENABLED env lock", "ok": False, "detail": "Locked / off", "severity": "warn"},
                       {"id": "poly_paper_only", "label": "prediction_poly.PAPER_ONLY code lock", "ok": False, "detail": "Locked", "severity": "warn"},
                       {"id": "poly_kill_switch", "label": "Kill Switch", "ok": True, "detail": "Clear", "severity": "ok"}]}
        out = self._run_node(payload)
        self.assertIn("API agent", out["hl"])
        for lbl in ("Polymarket Wallet Key", "Polymarket CLOB SDK", "Polymarket Geoblock", "POLYMARKET_LIVE_ENABLED", "PAPER_ONLY", "Kill Switch"):
            self.assertIn(lbl, out["poly"])
        self.assertIn("chk-err", out["poly"])
        self.assertIn("chk-warn", out["poly"])
        self.assertEqual(out["pill"], "LOCKED IN PAPER")
        self.assertIn("Polymarket stays locked", out["note"])

    def test_ready_pill(self):
        out = self._run_node({"ready": True, "status": "READY", "note": "n", "blockers": [],
                              "checks": [{"id": "poly_wallet", "label": "Polymarket Wallet Key", "ok": True, "detail": "ok", "severity": "ok"}]})
        self.assertEqual(out["pill"], "READY")

    def test_missing_payload_degrades(self):
        for payload, inc in ((None, True), (None, False), ({"checks": None}, True)):
            out = self._run_node(payload, include=inc)
            self.assertIn("API agent", out["hl"])
            self.assertIn("unavailable", out["poly"])
            self.assertEqual(out["pill"], "LOCKED IN PAPER")

    def test_escapes_html(self):
        out = self._run_node({"ready": False, "checks": [{"id": "x", "label": "<img src=x>", "detail": "<b>", "severity": "ok"}]})
        self.assertNotIn("<img", out["poly"])


class TestSetModeUnchanged(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.dbp = os.path.join(self.td, "copy.sqlite")
        src = sqlite3.connect("file:" + os.path.join(BASE, "db.sqlite").replace("\\", "/") + "?mode=ro", uri=True)
        dst = sqlite3.connect(self.dbp)
        src.backup(dst)
        dst.close(); src.close()
        import db
        self.db = db
        self.old_path = db.DB_PATH
        db.DB_PATH = self.dbp

    def tearDown(self):
        self.db.DB_PATH = self.old_path
        shutil.rmtree(self.td, ignore_errors=True)

    def _mode(self):
        c = sqlite3.connect(self.dbp)
        try:
            return c.execute("SELECT mode, live_max_usd FROM desk_state WHERE id=1").fetchone()
        finally:
            c.close()

    def test_live_still_gated_by_hyperliquid_checks(self):
        import dashboard
        before = self._mode()
        code, res = dashboard.do_set_mode({"target_mode": "LIVE", "live_max_usd": 0, "confirmation": ""})
        self.assertEqual(code, 400)
        self.assertFalse(res["ok"])
        self.assertTrue(any("Budget" in b for b in res["blockers"]))
        code, res = dashboard.do_set_mode({"target_mode": "LIVE", "live_max_usd": 50, "confirmation": "WRONG"})
        self.assertEqual(code, 400)
        self.assertTrue(any("Confirmation" in b for b in res["blockers"]))
        self.assertEqual(self._mode(), before)

    def test_do_set_mode_source_ignores_polymarket(self):
        import inspect
        import dashboard
        src = inspect.getsource(dashboard.do_set_mode)
        self.assertNotIn("poly", src.lower())
        self.assertIn("db.get_live_readiness(conn)", src)

    def test_locks_intact(self):
        import prediction_poly
        self.assertTrue(prediction_poly.PAPER_ONLY)
        import poly_live_exec
        env = poly_live_exec._load_env()
        self.assertNotEqual(env.get("POLYMARKET_LIVE_ENABLED"), "1")


if __name__ == "__main__":
    unittest.main()
