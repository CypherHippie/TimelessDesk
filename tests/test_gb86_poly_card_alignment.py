"""GB-86 unit tests: read-only alignment badge on open Polymarket (PREDICTION) cards.
Offline, temp DB only. Never touches the live db.sqlite, never places or settles orders."""
import hashlib, json, os, re, shutil, subprocess, sys, tempfile, time, unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb86_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")

import db  # noqa: E402
import prediction  # noqa: E402
import prediction_poly as pp  # noqa: E402
import dashboard  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"
DASH_SRC = open(os.path.join(SRC, "dashboard.py"), encoding="utf-8").read()


def end_iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


class Base(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(TMP, "t_%s.sqlite" % self._testMethodName)
        self._prev_db = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        prediction.ensure_tables(self.conn)
        pp.ensure_tables(self.conn)
        self.conn.execute("DELETE FROM prediction_markets")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self._prev_db

    def mkt(self, coin, up, age=5.0, end_in=1800.0):
        now = time.time()
        rank = self.conn.execute("SELECT COALESCE(MAX(rank),0)+1 FROM prediction_markets").fetchone()[0]
        self.conn.execute(
            "INSERT INTO prediction_markets (rank, scanned_at, scanned_epoch, market_id, slug, outcome, yes_price,"
            " no_price, end_date, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rank, db.ts(), now - age, coin + "-1h", "%s-updown-1h-%d" % (coin.lower(), int(now - 600)),
             "Up", up, None if up is None else 1.0 - up, end_iso(now + end_in), "FILTERED"))
        self.conn.commit()

    def perps_pos(self, sym, side):
        self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, mode,"
            " last_price) VALUES (?, 'PERPS', ?, ?, 10, 9, 100, 'OPEN', 'PAPER', 10)", (db.ts(), sym, side))
        self.conn.commit()

    def poly_pos(self, coin, d, tf="15M", meta=True):
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, mode)"
            " VALUES (?, 'PREDICTION', ?, 'LONG', 0.55, 0.4, 30, 'OPEN', 'PAPER')",
            (db.ts(), "poly-%s-%s-%s" % (coin, tf, d)))
        pid = cur.lastrowid
        if meta:
            now = time.time()
            self.conn.execute(
                "INSERT INTO prediction_poly_positions (position_id, slug, coin, timeframe, direction, start_ts, end_ts)"
                " VALUES (?,?,?,?,?,?,?)", (pid, "x", coin, tf.lower(), d.title(), now - 60, now + 600))
        self.conn.commit()
        return pid

    def pos(self, pid=None, sleeve=None, symbol=None):
        st = dashboard.build_state()
        for p in st["positions"]:
            if pid is not None and p["id"] == pid:
                return p
            if pid is None and p["sleeve"] == sleeve and (symbol is None or p["symbol"] == symbol):
                return p
        raise AssertionError("position not found")


class TestPolyCardAlignment(Base):
    def test_aligned_with_open_perps_no_1h_odds(self):
        self.perps_pos("SOL", "LONG")
        pid = self.poly_pos("SOL", "UP")
        a = self.pos(pid)["poly_alignment"]
        self.assertEqual(a["status"], "ALIGNED")
        self.assertEqual(a["perps_match"], "ALIGNED")
        self.assertEqual(a["perps_side"], "LONG")
        self.assertEqual(a["label"], "ALIGNED · PERP LONG")
        self.assertEqual((a["coin"], a["timeframe"], a["direction"]), ("SOL", "15M", "UP"))

    def test_aligned_with_open_short_perps_down_bet(self):
        self.perps_pos("ETH", "SHORT")
        self.mkt("ETH", 0.35)
        pid = self.poly_pos("ETH", "DOWN", "1H")
        a = self.pos(pid)["poly_alignment"]
        self.assertEqual(a["status"], "ALIGNED")
        self.assertEqual(a["label"], "ALIGNED · PERP SHORT · 1H 65% DOWN")

    def test_conflict_with_opposing_perps(self):
        self.perps_pos("SOL", "SHORT")
        pid = self.poly_pos("SOL", "UP")
        a = self.pos(pid)["poly_alignment"]
        self.assertEqual(a["status"], "CONFLICT")
        self.assertEqual(a["perps_match"], "CONFLICT")
        self.assertEqual(a["label"], "CONFLICT · PERP SHORT")

    def test_conflict_opposing_perps_beats_aligned_odds(self):
        self.perps_pos("BTC", "SHORT")
        self.mkt("BTC", 0.66)
        pid = self.poly_pos("BTC", "UP", "4H")
        a = self.pos(pid)["poly_alignment"]
        self.assertEqual(a["status"], "CONFLICT")
        self.assertTrue(a["label"].startswith("CONFLICT · PERP SHORT"))

    def test_conflict_from_1h_odds_beats_agreeing_perps(self):
        self.perps_pos("BTC", "LONG")
        self.mkt("BTC", 0.25)  # DOWN 75% opposes UP bet
        pid = self.poly_pos("BTC", "UP")
        a = self.pos(pid)["poly_alignment"]
        self.assertEqual(a["status"], "CONFLICT")
        self.assertEqual(a["label"], "CONFLICT · 1H 75% DOWN")

    def test_1h_aligned_no_perps(self):
        self.mkt("BTC", 0.68)
        pid = self.poly_pos("BTC", "UP")
        a = self.pos(pid)["poly_alignment"]
        self.assertEqual(a["status"], "ALIGNED")
        self.assertIsNone(a["perps_match"])
        self.assertEqual(a["label"], "ALIGNED · 1H 68% UP")
        self.assertAlmostEqual(a["aligned_prob"], 0.68, places=3)

    def test_1h_neutral_no_perps(self):
        self.mkt("XRP", 0.54)
        pid = self.poly_pos("XRP", "UP", "1H")
        a = self.pos(pid)["poly_alignment"]
        self.assertEqual(a["status"], "NEUTRAL")
        self.assertEqual(a["label"], "NEUTRAL · 1H 54% UP")

    def test_1h_conflict_no_perps_down_bet(self):
        self.mkt("ETH", 0.74)  # UP 74% opposes DOWN bet
        pid = self.poly_pos("ETH", "DOWN")
        a = self.pos(pid)["poly_alignment"]
        self.assertEqual(a["status"], "CONFLICT")
        self.assertEqual(a["label"], "CONFLICT · 1H 74% UP")

    def test_threshold_edges(self):
        self.mkt("SOL", 0.60)
        pid = self.poly_pos("SOL", "UP")
        self.assertEqual(self.pos(pid)["poly_alignment"]["status"], "ALIGNED")
        self.conn.execute("DELETE FROM prediction_markets")
        self.mkt("SOL", 0.30)  # opposing exactly 70% -> not > 70 -> NEUTRAL
        self.assertEqual(self.pos(pid)["poly_alignment"]["status"], "NEUTRAL")

    def test_unavailable_when_nothing(self):
        pid = self.poly_pos("XRP", "DOWN")
        a = self.pos(pid)["poly_alignment"]
        self.assertEqual(a["status"], "UNAVAILABLE")
        for k in ("status", "ref_coin", "up_prob", "down_prob", "aligned_prob", "opposing_prob",
                  "perps_match", "perps_side", "age_s", "label", "tooltip"):
            self.assertIn(k, a)

    def test_stale_1h_is_unavailable(self):
        self.mkt("XRP", 0.9, age=1000.0)
        pid = self.poly_pos("XRP", "UP")
        self.assertEqual(self.pos(pid)["poly_alignment"]["status"], "UNAVAILABLE")

    def test_other_coin_perps_ignored_and_symbol_fallback(self):
        self.perps_pos("BTC", "SHORT")
        self.mkt("ETH", 0.62)
        pid = self.poly_pos("ETH", "UP", meta=False)  # parse from symbol poly-ETH-15M-UP
        a = self.pos(pid)["poly_alignment"]
        self.assertIsNone(a["perps_match"])
        self.assertEqual(a["status"], "ALIGNED")
        self.assertEqual(a["label"], "ALIGNED · 1H 62% UP")

    def test_perps_proxy_coin_uses_btc_1h(self):
        self.mkt("BTC", 0.65)
        pid = self.poly_pos("DOGE", "UP")
        a = self.pos(pid)["poly_alignment"]
        self.assertEqual(a["ref_coin"], "BTC")
        self.assertTrue(a["is_proxy"])

    def test_read_only_no_db_writes(self):
        self.perps_pos("SOL", "LONG")
        self.poly_pos("SOL", "UP")
        self.mkt("SOL", 0.5)
        before = hashlib.sha256(open(self.path, "rb").read()).hexdigest()
        dashboard.build_state()
        after = hashlib.sha256(open(self.path, "rb").read()).hexdigest()
        self.assertEqual(before, after)


class TestPerpsUnchanged(Base):
    def test_perps_alignment_unchanged(self):
        self.perps_pos("BTC", "LONG")
        self.perps_pos("DOGE", "SHORT")
        self.mkt("BTC", 0.66)
        st = dashboard.build_state()
        for p in st["positions"]:
            if p["sleeve"] == "PERPS":
                exp = dashboard.gb64_poly_alignment(self.conn, p)
                got = dict(p["poly_alignment"])
                # age_s is wall-clock scan age; it can tick between the two computations
                if got.get("age_s") is not None and exp.get("age_s") is not None:
                    self.assertAlmostEqual(got.pop("age_s"), exp.pop("age_s"), delta=5.0)
                self.assertEqual(got, exp)
        btc = self.pos(sleeve="PERPS", symbol="BTC")["poly_alignment"]
        self.assertEqual(btc["status"], "ALIGNED")
        self.assertEqual(btc["label"], "POLY 1H ALIGNED · BTC 66% UP")

    def test_perps_unavailable_when_no_quotes(self):
        self.perps_pos("TAO", "LONG")
        a = self.pos(sleeve="PERPS", symbol="TAO")["poly_alignment"]
        self.assertEqual(a["status"], "UNAVAILABLE")
        self.assertNotIn("tooltip", a)

    def test_perps_js_path_unchanged(self):
        self.assertIn('let tip="Polymarket 1H "+(a.ref_coin||"")', DASH_SRC)
        self.assertIn("""h+='<div class="hud-pills"><span class="hud-pill stop">STOP -'+distStop.toFixed(2)+'%</span>""", DASH_SRC)
        self.assertIn("""tierTag+'</span>'+pa64Badge(p)+'</div>';""", DASH_SRC)


class TestHtml(unittest.TestCase):
    def test_badge_allows_prediction_and_poly_pills(self):
        self.assertIn('sl86!=="PERPS"&&sl86!=="PREDICTION"', DASH_SRC)
        self.assertIn("""RISK -'+usd(riskUsd).replace("-","")+'</span>'+pa64Badge(p)+'</div>';""", DASH_SRC)
        for c in (".hud-pill.pa64-aligned", ".hud-pill.pa64-neutral", ".hud-pill.pa64-conflict"):
            self.assertIn(c, DASH_SRC)
        for pill in ("HOLD TO EXPIRY", "NOW ", "WIN ", "RISK -"):
            self.assertIn(pill, DASH_SRC)

    def test_js_syntax(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        blocks = re.findall(r"<script[^>]*>([\s\S]*?)<\/script>", dashboard.HTML)
        self.assertTrue(blocks)
        for i, b in enumerate(blocks):
            jp = os.path.join(TMP, "s%d.js" % i)
            open(jp, "w", encoding="utf-8").write(b)
            r = subprocess.run([node, "--check", jp], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_js_badge_renders_poly(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        m = re.search(r"function pa64Badge\(p\)\{.*?\n", DASH_SRC)
        js = ("function normS(s){return String(s||'').toUpperCase();}\nfunction esc(s){return String(s);}\n"
              + m.group(0) +
              "const out={poly:pa64Badge({sleeve:'PREDICTION',symbol:'poly-BTC-15M-UP',poly_alignment:{status:'ALIGNED',label:'ALIGNED · PERP LONG',tooltip:'t'}}),"
              "polyNA:pa64Badge({sleeve:'PREDICTION',poly_alignment:{status:'UNAVAILABLE',label:'x'}}),"
              "perp:pa64Badge({sleeve:'PERPS',symbol:'BTC',poly_alignment:{status:'CONFLICT',label:'POLY 1H CONFLICT · BTC 74% DOWN',ref_coin:'BTC',up_prob:0.26,down_prob:0.74}}),"
              "other:pa64Badge({sleeve:'SPOT',poly_alignment:{status:'ALIGNED',label:'x'}})};console.log(JSON.stringify(out));")
        jp = os.path.join(TMP, "badge.js")
        open(jp, "w", encoding="utf-8").write(js)
        r = subprocess.run([node, jp], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertIn("pa64-aligned", out["poly"])
        self.assertIn("ALIGNED · PERP LONG", out["poly"])
        self.assertEqual(out["polyNA"], "")
        self.assertEqual(out["other"], "")
        self.assertEqual(out["perp"], '<span class="hud-pill pa64 pa64-conflict" title="Polymarket 1H BTC: UP 26% · DOWN 74%">'
                         '⚠ POLY 1H CONFLICT · BTC 74% DOWN</span>')

    def test_risk_unchanged(self):
        self.assertEqual(hashlib.sha256(open(os.path.join(SRC, "risk.py"), "rb").read()).hexdigest(), RISK_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
