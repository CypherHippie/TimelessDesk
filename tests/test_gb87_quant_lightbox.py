"""GB-87 unit tests: [6] QUANT chart readability + click-to-expand lightbox.
Offline, source-level + Node syntax check. Never touches the live db.sqlite."""
import hashlib, os, re, shutil, subprocess, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
DASH = os.path.join(SRC, "dashboard.py")
TEXT = open(DASH, encoding="utf-8").read()
RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"


def scripts():
    return re.findall(r"<script[^>]*>(.*?)<\/script>", TEXT, re.S)


class QuantLightbox(unittest.TestCase):
    def test_lightbox_markup(self):
        self.assertIn('id="qLightbox"', TEXT)
        self.assertIn('class="q-lb-backdrop" data-qlb-close="1"', TEXT)
        self.assertIn('id="qLbClose"', TEXT)
        self.assertIn('id="qLbBody"', TEXT)
        self.assertIn('role="dialog" aria-modal="true"', TEXT)
        self.assertIn('id="qLightbox" class="q-lb" hidden', TEXT)

    def test_expand_buttons_for_all_four_charts(self):
        for key in ("fan", "ladder", "tape", "depth"):
            self.assertIn('<button type="button" class="q-exp-btn" data-qexp="%s"' % key, TEXT)
        self.assertEqual(TEXT.count("⤢ EXPAND</button>"), 4)
        for cid, key in (("qFan", "fan"), ("qLadder", "ladder"), ("qTape", "tape"), ("qDepth", "depth")):
            m = re.search(r'<div id="%s" class="[^"]*q-exp-surface[^"]*" data-qexp="%s"' % (cid, key), TEXT)
            self.assertIsNotNone(m, cid)

    def test_css_modal_and_clickable_surface(self):
        self.assertIn(".q-lb-panel{position:relative;width:min(1240px,94vw);max-height:90vh", TEXT)
        self.assertIn(".q-exp-surface{cursor:zoom-in", TEXT)
        self.assertIn(".q-exp-surface:hover{border-color", TEXT)
        self.assertIn(".q-lb[hidden]{display:none!important}", TEXT)
        self.assertIn("#stage-quant .q-bar{height:16px", TEXT)
        self.assertIn("#stage-quant .q-dl .b{height:11px", TEXT)

    def test_js_handlers(self):
        js = "\n".join(scripts())
        for fn in ("function gb87OpenLightbox(", "function gb87CloseLightbox(", "function gb87SyncLightbox(",
                   "function qLbHTML(", "function qFanHTML(", "function qTapeHTML(", "function qLadderHTML(",
                   "function qDepthHTML("):
            self.assertIn(fn, js)
        self.assertIn('ev.key==="Escape"&&QLB_KEY', js)
        self.assertIn('t.closest("[data-qlb-close]")', js)
        self.assertIn('t.closest("#stage-quant [data-qexp]")', js)
        self.assertIn('qSafe("lightbox",()=>gb87SyncLightbox());', js)
        # poll-safe: lightbox body updates go through scroll-preserving setElHTML
        self.assertIn('setElHTML(body,qLbHTML(QLB_KEY))', js)

    def test_larger_chart_sizing(self):
        js = "\n".join(scripts())
        self.assertIn("W=big?1180:560,Hh=big?640:372", js)
        self.assertIn("W=big?1180:560,Hh=big?620:360", js)
        self.assertIn("FS=big?16:13.5", js)
        self.assertIn('viewBox="0 0 ', js)
        for lab in ("P95", "P50", "P05", "$ cumulative PnL", "$ trade PnL", "closed-trade sequence"):
            self.assertIn(lab, js)
        self.assertIn("qTickUsd(", js)
        self.assertIn("qNiceTicks(", js)

    def test_two_column_quant_layout(self):
        self.assertIn("#stage-quant .q-col{display:contents}", TEXT)
        self.assertIn("#stage-quant .hud-bay:has(> #qTape){order:2}", TEXT)

    def test_lightweight_no_animation_loops(self):
        block = TEXT[TEXT.index("GB-87: Quant chart readability"):TEXT.index("/* GB-73: [5] REPORTS tab */")]
        self.assertNotIn("@keyframes", block)
        self.assertNotIn("animation:", block)
        js = "\n".join(scripts())
        lb = js[js.index("GB-87: Quant click-to-expand"):js.index("function renderQuant(){")]
        self.assertNotIn("requestAnimationFrame", lb)
        self.assertNotIn("getcontext(\"webgl\"", TEXT.lower())

    def test_scroll_safe_setelhtml_kept(self):
        self.assertIn("function setElHTML(el,h){", TEXT)
        self.assertIn("gb81SnapScroll(el)", TEXT)

    def test_js_syntax_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        blocks = scripts()
        self.assertTrue(blocks)
        fd, path = tempfile.mkstemp(suffix=".js")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n;\n".join(blocks))
        try:
            r = subprocess.run([node, "--check", path], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
        finally:
            os.remove(path)

    def test_risk_unchanged(self):
        rp = os.path.join(SRC, "risk.py")
        if os.path.exists(rp):
            self.assertEqual(hashlib.sha256(open(rp, "rb").read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
