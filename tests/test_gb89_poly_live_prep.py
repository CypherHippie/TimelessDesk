"""GB-89 tests: Polymarket-only LIVE prep fixes. Offline (network mocked), temp DB.
LIVE stays OFF: PAPER_ONLY is never changed on disk and no real order/transaction is sent."""
import hashlib, json, os, sys, tempfile, time, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb89_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
os.environ.pop("POLY_MAX_PER_EXPIRY_DIRECTION", None)
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import prediction_poly as pp  # noqa: E402
import poly_drift_guard as pdg  # noqa: E402
import poly_live_exec as ple  # noqa: E402
import types  # noqa: E402
try:
    import py_clob_client  # noqa: F401
except Exception:
    _m = types.ModuleType("py_clob_client")
    _ct = types.ModuleType("py_clob_client.clob_types")
    class _OrderArgs:
        def __init__(self, token_id, price, size, side):
            self.token_id, self.price, self.size, self.side = token_id, price, size, side
    class _OrderType:
        GTC = "GTC"
    _ct.OrderArgs, _ct.OrderType = _OrderArgs, _OrderType
    _ob = types.ModuleType("py_clob_client.order_builder")
    _oc = types.ModuleType("py_clob_client.order_builder.constants")
    _oc.BUY = "BUY"
    sys.modules.update({"py_clob_client": _m, "py_clob_client.clob_types": _ct,
                        "py_clob_client.order_builder": _ob, "py_clob_client.order_builder.constants": _oc})

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"
END_A = 1798300800.0
COMPAT_OK = {"compatible": True, "reason": "test"}
GEO_OK = {"ok": True, "blocked": False, "country": "MX", "region": "VER"}


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def cand(coin, direction, end_ts, edge=0.08, tf="15m", maker=0.75, weight=0.0075):
    slug = "%s-updown-%s-%d" % (coin.lower(), tf, int(end_ts) - pp.TIMEFRAMES[tf])
    return {"coin": coin, "timeframe": tf, "slug": slug, "question": "%s Up or Down %s" % (coin, tf),
            "condition_id": "cond-" + slug, "start_ts": end_ts - pp.TIMEFRAMES[tf], "end_ts": end_ts,
            "s_open": 100.0, "s_now": 100.5, "outcome": direction, "token_id": "tok-" + slug + direction,
            "best_bid": maker - 0.01, "best_ask": maker + 0.01, "maker_px": maker, "p_est": 0.85,
            "edge": edge + 0.01, "stressed_edge": edge, "weight": weight, "fee_rate": 0.07, "tick": 0.01}


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        for t in ("prediction_poly_orders", "prediction_poly_positions", "poly_drift_guard_state"):
            try:
                self.conn.execute("DELETE FROM " + t)
            except Exception:
                pass
        self.conn.execute("DELETE FROM positions WHERE sleeve='PREDICTION'")
        self.conn.execute("UPDATE desk_state SET equity_usd=1607.15, kill_switch=0, mode='PAPER', live_max_usd=0 WHERE id=1")
        pp._skip_logged.clear()

    def tearDown(self):
        self.conn.close()


# ------------------------------------------------------------------ Fix 1
class Fix1Decoupled(Base):
    def armed_env(self, **kw):
        env = {"POLYMARKET_PRIVATE_KEY": "0x" + "11" * 32, "POLYMARKET_LIVE_ENABLED": "1",
               "POLYMARKET_LIVE_MAX_USD": "45"}
        env.update(kw)
        return env

    def test_ready_while_perps_paper_and_live_max_zero(self):
        with mock.patch.object(pp, "PAPER_ONLY", False), \
             mock.patch.object(ple, "_load_env", return_value=self.armed_env()), \
             mock.patch.object(ple, "contract_compat", return_value=COMPAT_OK), \
             mock.patch.object(ple, "check_geoblock", return_value=GEO_OK), \
             mock.patch.object(ple, "sdk_status", return_value=(True, "test")):
            rd = ple.live_readiness(self.conn, check_geo=True)
            self.assertTrue(rd["ready"], rd["blockers"])
            self.assertEqual(rd["mode"], "PAPER")
            self.assertEqual(rd["live_max_usd"], 0.0)
            self.assertEqual(rd["perps_mode"], "PAPER")
            self.assertTrue(rd["perps_independent"])
            self.assertFalse(any("mode is" in b or "live_max_usd" in b for b in rd["blockers"]))
            self.assertTrue(pp.is_poly_live_armed(self.conn))
        st = db.state(self.conn)
        self.assertEqual(st["mode"], "PAPER")
        self.assertEqual(float(st["live_max_usd"] or 0), 0.0)

    def test_budget_unset_fails_closed(self):
        env = self.armed_env()
        env.pop("POLYMARKET_LIVE_MAX_USD")
        with mock.patch.object(pp, "PAPER_ONLY", False), \
             mock.patch.object(ple, "_load_env", return_value=env), \
             mock.patch.object(ple, "contract_compat", return_value=COMPAT_OK), \
             mock.patch.object(ple, "check_geoblock", return_value=GEO_OK), \
             mock.patch.object(ple, "sdk_status", return_value=(True, "test")):
            rd = ple.live_readiness(self.conn)
            self.assertFalse(rd["ready"])
            self.assertTrue(any("POLYMARKET_LIVE_MAX_USD" in b for b in rd["blockers"]))
        self.assertEqual(ple.poly_live_max_usd({}), 0.0)
        self.assertEqual(ple.poly_live_max_usd({"POLYMARKET_LIVE_MAX_USD": "junk"}), 0.0)
        self.assertEqual(ple.poly_live_max_usd({"POLYMARKET_LIVE_MAX_USD": "-5"}), 0.0)

    def test_each_independent_lock_blocks(self):
        cases = [
            (dict(paper=True), "PAPER_ONLY"),
            (dict(env={"POLYMARKET_LIVE_ENABLED": "0"}), "POLYMARKET_LIVE_ENABLED"),
            (dict(env={"POLYMARKET_LIVE_MAX_USD": "0"}), "POLYMARKET_LIVE_MAX_USD"),
            (dict(env={"POLYMARKET_PRIVATE_KEY": None}), "POLYMARKET_PRIVATE_KEY"),
            (dict(kill=True), "kill switch"),
            (dict(geo={"ok": True, "blocked": True, "country": "US", "region": "NY"}), "geoblock"),
            (dict(compat={"compatible": False, "reason": "legacy V1 SDK"}), "incompatible"),
        ]
        for kw, needle in cases:
            env = self.armed_env()
            for k, v in kw.get("env", {}).items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
            if kw.get("kill"):
                self.conn.execute("UPDATE desk_state SET kill_switch=1 WHERE id=1")
            with mock.patch.object(pp, "PAPER_ONLY", kw.get("paper", False)), \
                 mock.patch.object(ple, "_load_env", return_value=env), \
                 mock.patch.object(ple, "contract_compat", return_value=kw.get("compat", COMPAT_OK)), \
                 mock.patch.object(ple, "check_geoblock", return_value=kw.get("geo", GEO_OK)), \
                 mock.patch.object(ple, "sdk_status", return_value=(True, "test")):
                rd = ple.live_readiness(self.conn)
            self.conn.execute("UPDATE desk_state SET kill_switch=0 WHERE id=1")
            self.assertFalse(rd["ready"], needle)
            self.assertTrue(any(needle in b for b in rd["blockers"]), (needle, rd["blockers"]))

    @mock.patch.object(pp, "PAPER_ONLY", True)
    def test_real_paper_locks_still_block_everything(self):
        self.assertIs(pp.PAPER_ONLY, True)
        r = ple.place_maker_limit_buy(self.conn, "123", 0.75, 9.0, dry_run=False)
        self.assertFalse(r["ok"])
        self.assertEqual(r["http_posts"], 0)
        self.assertIn("PAPER_ONLY=True", r["error"])
        self.assertFalse(pp.is_poly_live_armed(self.conn))
        self.assertIsNone(pp._poly_live_entry_hook(self.conn, {"token_id": "1", "maker_px": 0.75}, 9.0, 1))

    def test_cancel_independent_of_perps_mode_and_budget(self):
        env = {"POLYMARKET_PRIVATE_KEY": "0x" + "11" * 32, "POLYMARKET_LIVE_ENABLED": "1",
               "POLYMARKET_LIVE_MAX_USD": "0"}
        with mock.patch.object(pp, "PAPER_ONLY", False), mock.patch.object(ple, "_load_env", return_value=env):
            self.assertEqual(ple._cancel_guards(self.conn, emergency=False), [])
            self.assertTrue(ple.cancel_ready())
            client = mock.Mock()
            client.cancel.return_value = {"canceled": ["0xabc"]}
            with mock.patch.object(ple, "_get_client", return_value=client):
                r = ple.cancel_order(self.conn, "0xabc", dry_run=False)
            self.assertTrue(r["ok"])
            client.cancel_order.assert_called_once(); self.assertEqual(client.cancel_order.call_args[0][0].orderID, "0xabc")
        # locks still enforced
        with mock.patch.object(ple, "_get_client", side_effect=AssertionError("no client")):
            self.assertFalse(ple.cancel_order(self.conn, "0xabc", dry_run=False)["ok"])
            self.assertFalse(ple.cancel_ready())

    def test_dashboard_readiness_shows_independent_gate(self):
        import dashboard
        rd = {"ready": False, "blockers": ["prediction_poly.PAPER_ONLY=True (Polymarket safety lock)"],
              "wallet_configured": True, "sdk_installed": True, "sdk_version": "0.34.6",
              "poly_paper_only": True, "kill_switch": False, "mode": "PAPER",
              "poly_live_max_usd": 0.0, "poly_live_max_bet_usd": 0.0, "perps_mode": "PAPER",
              "contract_compat": {"compatible": False, "reason": "legacy V1 SDK"}}
        p = dashboard._poly_rd_build(rd, GEO_OK)
        ids = [c["id"] for c in p["checks"]]
        for i in ("poly_live_budget", "poly_clob_sdk_compat", "poly_perps_isolation"):
            self.assertIn(i, ids)
        by = {c["id"]: c for c in p["checks"]}
        self.assertIn("Perps stays PAPER", by["poly_perps_isolation"]["detail"])
        self.assertFalse(by["poly_live_budget"]["ok"])
        self.assertFalse(p["ready"])
        self.assertIn("independent", p["note"])
        self.assertNotIn("mode is", " ".join(p["blockers"]))


# ------------------------------------------------------------------ Fix 2
class Fix2Budget(Base):
    def env(self, mx="45", bet=None):
        e = {"POLYMARKET_LIVE_MAX_USD": mx}
        if bet is not None:
            e["POLYMARKET_LIVE_MAX_BET_USD"] = bet
        return e

    def add_live(self, status, size, live_id="0xlive", note="resting maker BUY"):
        cur = self.conn.execute(
            "INSERT INTO prediction_poly_orders (created_at, created_epoch, slug, coin, timeframe, direction,"
            " limit_px, size_usd, status, note, live_order_id) VALUES ('x', ?, 's', 'BTC', '15m', 'Up', 0.75, ?, ?, ?, ?)",
            (time.time(), size, status, note, live_id))
        return cur.lastrowid

    def test_default_per_bet_cap(self):
        self.assertAlmostEqual(ple.poly_live_max_bet_usd(self.env("45")), 10.0)
        self.assertAlmostEqual(ple.poly_live_max_bet_usd(self.env("24")), 8.0)
        self.assertAlmostEqual(ple.poly_live_max_bet_usd(self.env("45", "6")), 6.0)
        self.assertEqual(ple.poly_live_max_bet_usd({}), 0.0)

    def test_scales_down_to_per_bet_cap(self):
        s = ple.live_order_size(self.conn, 12.05, 0.75, real_balance=100.0, env=self.env("45"))
        self.assertTrue(s["ok"], s)
        self.assertAlmostEqual(s["size_usd"], 10.0)
        self.assertTrue(s["scaled_down"])

    def test_real_balance_caps_and_blocks(self):
        s = ple.live_order_size(self.conn, 12.05, 0.75, real_balance=7.0, env=self.env("45"))
        self.assertTrue(s["ok"])
        self.assertAlmostEqual(s["size_usd"], 7.0)
        s = ple.live_order_size(self.conn, 12.05, 0.75, real_balance=0.0, env=self.env("45"))
        self.assertFalse(s["ok"])
        self.assertIn("real pUSD", s["reason"])

    def test_total_open_exposure_cap(self):
        self.add_live("PENDING", 10.0)
        pid = self.conn.execute("INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, mode)"
                                " VALUES ('x', 'PREDICTION', 'poly-ETH-15M-UP', 'LONG', 0.75, 0.5, 10, 'OPEN', 'PAPER')").lastrowid
        self.add_live("FILLED", 10.0, note="filled -> position #%d" % pid)
        closed = self.conn.execute("INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, mode)"
                                   " VALUES ('x', 'PREDICTION', 'poly-SOL-15M-UP', 'LONG', 0.75, 0.5, 10, 'CLOSED', 'PAPER')").lastrowid
        self.add_live("FILLED", 10.0, note="filled -> position #%d" % closed)
        self.add_live("PENDING", 50.0, live_id=None)  # paper order: not counted
        self.add_live("EXPIRED", 10.0)  # expired live order: not counted
        self.assertAlmostEqual(ple.open_live_exposure(self.conn), 20.0)
        s = ple.live_order_size(self.conn, 12.05, 0.75, real_balance=100.0, env=self.env("27"))
        self.assertTrue(s["ok"], s)
        self.assertAlmostEqual(s["size_usd"], 7.0)  # remaining 27-20
        s = ple.live_order_size(self.conn, 12.05, 0.75, real_balance=100.0, env=self.env("45", "10"))
        self.assertAlmostEqual(s["size_usd"], 10.0)
        s = ple.live_order_size(self.conn, 12.05, 0.75, real_balance=100.0, env=self.env("22"))
        self.assertFalse(s["ok"])  # remaining 2 < $5 minimum
        s = ple.live_order_size(self.conn, 12.05, 0.75, real_balance=100.0, env=self.env("0"))
        self.assertFalse(s["ok"])

    def _armed_place(self, balance, env):
        client = mock.Mock()
        client.create_order.return_value = "signed"
        client.post_order.return_value = {"success": True, "orderID": "0xORDER1"}
        with mock.patch.object(pp, "PAPER_ONLY", False), \
             mock.patch.object(ple, "_load_env", return_value=dict(env, POLYMARKET_PRIVATE_KEY="0x" + "11" * 32,
                                                                   POLYMARKET_LIVE_ENABLED="1")), \
             mock.patch.object(ple, "contract_compat", return_value=COMPAT_OK), \
             mock.patch.object(ple, "check_geoblock", return_value=GEO_OK), \
             mock.patch.object(ple, "sdk_status", return_value=(True, "test")), \
             mock.patch.object(ple, "real_collateral_balance", return_value=balance), \
             mock.patch.object(ple, "_get_client", return_value=client), \
             mock.patch.object(ple, "_order_asset", side_effect=lambda token: {"token_id": str(token)}):
            r = ple.place_maker_limit_buy(self.conn, "123", 0.75, 12.05, dry_run=False)
        return r, client

    def test_place_live_scales_and_posts_capped_size(self):
        r, client = self._armed_place({"ok": True, "pusd": 50.0}, self.env("45"))
        self.assertTrue(r["ok"], r)
        self.assertAlmostEqual(r["payload"]["size_usd"], 10.0)
        self.assertEqual(r["order_id"], "0xORDER1")
        self.assertAlmostEqual(client.create_order.call_args[0][0].size, 13.33)

    def test_place_live_fails_closed_on_balance_error_or_empty(self):
        r, client = self._armed_place({"ok": False, "error": "rpc down"}, self.env("45"))
        self.assertFalse(r["ok"])
        client.post_order.assert_not_called()
        r, client = self._armed_place({"ok": True, "pusd": 0.0}, self.env("45"))
        self.assertFalse(r["ok"])
        client.post_order.assert_not_called()
        self.add_live("PENDING", 44.0)
        r, client = self._armed_place({"ok": True, "pusd": 100.0}, self.env("45"))
        self.assertFalse(r["ok"])
        client.post_order.assert_not_called()

    def test_balance_cache_and_paper_never_queries(self):
        ple._BAL_CACHE.update(t=0.0, res=None, addr=None)
        with mock.patch.object(ple, "wallet_public_address", return_value="0xabc"), \
             mock.patch.object(ple, "erc20_balance", return_value=12.5) as bal:
            a = ple.real_collateral_balance()
            b = ple.real_collateral_balance()
            self.assertEqual(a["pusd"], 12.5)
            self.assertTrue(b["cached"])
            self.assertEqual(bal.call_count, 1)
        self.assertTrue(15.0 <= ple.BALANCE_CACHE_SECONDS <= 30.0)

    def test_paper_sizing_unchanged(self):
        self.conn.execute("UPDATE desk_state SET equity_usd=1607.15 WHERE id=1")
        saved = (pp.intel_gate, pp.clob_gate, pp.fundamentals)
        pp.intel_gate = lambda coin, d: (None, "")
        pp.clob_gate = lambda c, now=None: (None, "")
        pp.fundamentals = None
        try:
            with mock.patch.object(pdg, "sync_and_multiplier", return_value=(1.0, {})), \
                 mock.patch.object(ple, "real_collateral_balance", side_effect=AssertionError("no balance in PAPER")), \
                 mock.patch.object(ple, "place_maker_limit_buy", side_effect=AssertionError("no live order in PAPER")):
                placed, _ = pp.place_maker_orders(self.conn, {"candidates": [cand("BTC", "Up", END_A)]}, None)
        finally:
            pp.intel_gate, pp.clob_gate, pp.fundamentals = saved
        self.assertEqual(placed, 1)
        row = self.conn.execute("SELECT size_usd, live_order_id FROM prediction_poly_orders").fetchone()
        self.assertAlmostEqual(row["size_usd"], pp.bet_size(1607.15, 0.0075, 0.0), places=6)
        self.assertIsNone(row["live_order_id"])


# ------------------------------------------------------------------ Fix 3
class Fix3DriftFloor(Base):
    def place(self, mult, equity, maker=0.75, coin="BTC", tf="15m"):
        self.conn.execute("UPDATE desk_state SET equity_usd=? WHERE id=1", (equity,))
        self.conn.execute("DELETE FROM prediction_poly_orders")
        saved = (pp.intel_gate, pp.clob_gate, pp.fundamentals)
        pp.intel_gate = lambda coin, d: (None, "")
        pp.clob_gate = lambda c, now=None: (None, "")
        pp.fundamentals = None
        try:
            with mock.patch.object(pdg, "sync_and_multiplier", return_value=(mult, {})):
                placed, _ = pp.place_maker_orders(self.conn, {"candidates": [cand(coin, "Up", END_A, maker=maker, tf=tf)]}, None)
        finally:
            pp.intel_gate, pp.clob_gate, pp.fundamentals = saved
        rows = self.conn.execute("SELECT size_usd, limit_px FROM prediction_poly_orders").fetchall()
        return placed, rows

    def test_severe_floors_to_five_dollars(self):
        base = pp.bet_size(1607.15, 0.0075, 0.0)
        self.assertAlmostEqual(base, 12.053625, places=4)
        for px, tf in ((0.73, "15m"), (0.75, "15m"), (0.77, "15m"), (0.78, "1h")):
            placed, rows = self.place(0.25, 1607.15, maker=px, tf=tf)
            self.assertEqual(placed, 1, px)
            self.assertAlmostEqual(rows[0]["size_usd"], 5.0, places=6)
            self.assertGreaterEqual(rows[0]["size_usd"] / px, 5.0)
        placed, rows = self.place(0.5, 1607.15)
        self.assertAlmostEqual(rows[0]["size_usd"], base * 0.5, places=6)  # 6.03 already above floor

    def test_floor_never_exceeds_unscaled_or_normal(self):
        placed, rows = self.place(1.0, 1607.15)
        self.assertAlmostEqual(rows[0]["size_usd"], pp.bet_size(1607.15, 0.0075, 0.0), places=6)
        # unscaled below $5 -> still skipped (floor only applies when unscaled >= MIN_TRADE_USD)
        placed, rows = self.place(0.25, 500.0)
        self.assertEqual(placed, 0)

    def _seed_state(self, state, severe_since=None):
        pdg.ensure_table(self.conn)
        g = pdg.new_guard()
        g.state = state
        g.n_trades = 40
        g.cusum_neg = 8.0 if state == "SEVERE" else 5.0
        blob = json.loads(pdg._dump(g, set(), severe_since))
        self.conn.execute("INSERT OR REPLACE INTO poly_drift_guard_state (id, updated_at, state, multiplier, n_trades,"
                          " last_position_id, state_json) VALUES (1, 'x', ?, ?, 40, 0, ?)",
                          (state, g.current_multiplier(), json.dumps(blob)))

    def test_staleness_steps_severe_to_warning_after_24h(self):
        self._seed_state("SEVERE")
        m, info = pdg.sync_and_multiplier(self.conn)
        self.assertEqual(info["state"], "SEVERE")  # first observation starts the clock only
        self.assertEqual(m, 0.25)
        m, info = pdg.sync_and_multiplier(self.conn)
        self.assertEqual(info["state"], "SEVERE")
        with mock.patch.object(pdg._time, "time", return_value=time.time() + 23 * 3600):
            m, info = pdg.sync_and_multiplier(self.conn)
        self.assertEqual(info["state"], "SEVERE")
        with mock.patch.object(pdg._time, "time", return_value=time.time() + 24.1 * 3600):
            m, info = pdg.sync_and_multiplier(self.conn)
        self.assertEqual(info["state"], "WARNING")
        self.assertEqual(m, 0.5)
        self.assertTrue(info["stale_step_down"])
        ev = self.conn.execute("SELECT detail FROM events WHERE kind='POLY_DRIFT_GUARD' ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertIn("staleness", ev[0])
        m, info = pdg.sync_and_multiplier(self.conn)
        self.assertEqual(info["state"], "WARNING")

    def test_new_close_resets_staleness_clock(self):
        self._seed_state("SEVERE", severe_since=time.time() - 30 * 3600)
        self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status, pnl_usd, fees_usd,"
            " closed_at, mode) VALUES ('x', 'PREDICTION', 'poly-BTC-15M-UP', 'LONG', 0.75, 0.5, 10, 'CLOSED', 3.3, 0,"
            " '2026-12-27 10:00:00 UTC-6', 'PAPER')")
        m, info = pdg.sync_and_multiplier(self.conn)
        self.assertEqual(info["newly_processed"], 1)
        self.assertEqual(info["state"], "SEVERE")
        with mock.patch.object(pdg._time, "time", return_value=time.time() + 2 * 3600):
            m, info = pdg.sync_and_multiplier(self.conn)
        self.assertEqual(info["state"], "SEVERE")


# ------------------------------------------------------------------ Fix 4
class Fix4LiveOrderId(Base):
    def test_migration_idempotent(self):
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(prediction_poly_orders)")]
        self.assertIn("live_order_id", cols)
        pp.ensure_tables(self.conn)
        pp._ensure_live_order_id_column(self.conn)
        cols2 = [r[1] for r in self.conn.execute("PRAGMA table_info(prediction_poly_orders)")]
        self.assertEqual(cols.count("live_order_id"), 1)
        self.assertEqual(cols2.count("live_order_id"), 1)

    def _place_paper_row(self):
        saved = (pp.intel_gate, pp.clob_gate, pp.fundamentals)
        pp.intel_gate = lambda coin, d: (None, "")
        pp.clob_gate = lambda c, now=None: (None, "")
        pp.fundamentals = None
        try:
            with mock.patch.object(pdg, "sync_and_multiplier", return_value=(1.0, {})):
                pp.place_maker_orders(self.conn, {"candidates": [cand("BTC", "Up", END_A)]}, None)
        finally:
            pp.intel_gate, pp.clob_gate, pp.fundamentals = saved
        return self.conn.execute("SELECT * FROM prediction_poly_orders ORDER BY id DESC LIMIT 1").fetchone()

    def test_entry_hook_persists_live_order_id(self):
        row = self._place_paper_row()
        self.assertIsNotNone(row)
        c = {"token_id": row["token_id"], "maker_px": row["limit_px"]}
        with mock.patch.object(pp, "is_poly_live_armed", return_value=True), \
             mock.patch.object(ple, "place_maker_limit_buy",
                               return_value={"ok": True, "order_id": None, "response": {"orderID": "0xLIVE42"}}):
            r = pp._poly_live_entry_hook(self.conn, c, row["size_usd"], row["id"])
        self.assertEqual(r["live_order_id"], "0xLIVE42")
        got = self.conn.execute("SELECT live_order_id FROM prediction_poly_orders WHERE id=?", (row["id"],)).fetchone()[0]
        self.assertEqual(got, "0xLIVE42")
        with mock.patch.object(pp, "is_poly_live_armed", return_value=True), \
             mock.patch.object(ple, "place_maker_limit_buy", return_value={"ok": True, "order_id": "0xLIVE43"}):
            pp._poly_live_entry_hook(self.conn, c, row["size_usd"], row["id"])
        got = self.conn.execute("SELECT live_order_id FROM prediction_poly_orders WHERE id=?", (row["id"],)).fetchone()[0]
        self.assertEqual(got, "0xLIVE43")

    def test_cancel_hook_passes_live_order_id(self):
        row = self._place_paper_row()
        self.conn.execute("UPDATE prediction_poly_orders SET live_order_id='0xLIVE42' WHERE id=?", (row["id"],))
        o = self.conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (row["id"],)).fetchone()
        with mock.patch.object(pp, "PAPER_ONLY", False), \
             mock.patch.object(ple, "_load_env", return_value={"POLYMARKET_LIVE_ENABLED": "1"}), \
             mock.patch.object(ple, "cancel_order", return_value={"ok": True}) as co:
            pp._poly_live_cancel_hook(self.conn, o)
        co.assert_called_once_with(self.conn, "0xLIVE42", dry_run=False)
        # no live id -> no-op
        self.conn.execute("UPDATE prediction_poly_orders SET live_order_id=NULL WHERE id=?", (row["id"],))
        o = self.conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (row["id"],)).fetchone()
        with mock.patch.object(pp, "PAPER_ONLY", False), \
             mock.patch.object(ple, "_load_env", return_value={"POLYMARKET_LIVE_ENABLED": "1"}), \
             mock.patch.object(ple, "cancel_order") as co:
            self.assertIsNone(pp._poly_live_cancel_hook(self.conn, o))
        co.assert_not_called()

    def test_manage_orders_expiry_cancels_live_order(self):
        row = self._place_paper_row()
        self.conn.execute("UPDATE prediction_poly_orders SET live_order_id='0xEXP1', created_epoch=? WHERE id=?",
                          (time.time() - 10 * 3600, row["id"]))
        with mock.patch.object(pp, "PAPER_ONLY", False), \
             mock.patch.object(ple, "_load_env", return_value={"POLYMARKET_LIVE_ENABLED": "1"}), \
             mock.patch.object(ple, "cancel_order", return_value={"ok": True}) as co,              mock.patch.object(ple, "live_order_fill", side_effect=[
                 {"status": "LIVE", "filled": 0.0, "original": 10.0, "price": 0.75, "terminal": False},
                 {"status": "CANCELED", "filled": 0.0, "original": 10.0, "price": 0.75, "terminal": True}]):
            pp.manage_orders(self.conn, time.time())
        st = self.conn.execute("SELECT status FROM prediction_poly_orders WHERE id=?", (row["id"],)).fetchone()[0]
        self.assertEqual(st, "EXPIRED")
        co.assert_called_once_with(self.conn, "0xEXP1", dry_run=False, emergency=True)

    def test_paper_cancel_hook_noop(self):
        row = self._place_paper_row()
        self.conn.execute("UPDATE prediction_poly_orders SET live_order_id='0xLIVE42' WHERE id=?", (row["id"],))
        o = self.conn.execute("SELECT * FROM prediction_poly_orders WHERE id=?", (row["id"],)).fetchone()
        with mock.patch.object(ple, "cancel_order", side_effect=AssertionError("no cancel in PAPER")):
            self.assertIsNone(pp._poly_live_cancel_hook(self.conn, o))


# ------------------------------------------------------------------ Fix 5
class Fix5ContractsAndWallet(unittest.TestCase):
    def test_contract_compat_flags_legacy_v1(self):
        with mock.patch.object(ple, "_pkg_version", side_effect=lambda n: "0.34.6" if n == "py-clob-client" else None):
            cc = ple.contract_compat()
        self.assertFalse(cc["compatible"])
        self.assertIn("py-clob-client-v2", cc["reason"])
        self.assertEqual(cc["required_exchange_v2"], "0xE111180000d2663C0091e4f400237545B87B996B")
        self.assertEqual(cc["required_neg_risk_exchange_v2"], "0xe2222d279d744050d28e00520010520000310F59")

    @mock.patch.object(pp, "PAPER_ONLY", True)
    def test_wallet_check_reports_balances_and_approvals_without_key(self):
        secret = "0x" + "ab" * 32
        maxu = 2 ** 256 - 1

        def fake_rpc(method, params, timeout=8.0):
            if method == "eth_getBalance":
                return hex(2 * 10 ** 18)
            if method == "eth_getTransactionCount":
                return "0x0"
            data = params[0]["data"]
            if data.startswith("0x70a08231"):
                return hex(30 * 10 ** 6) if params[0]["to"].lower() == ple.PUSD.lower() else hex(0)
            if data.startswith("0xdd62ed3e"):
                spender = "0x" + data[-40:]
                return hex(maxu) if spender.lower() != ple.PUSD_SPENDERS[3][1].lower() else hex(0)
            if data.startswith("0xe985e9c5"):
                return hex(1)
            raise AssertionError(data)

        env = {"POLYMARKET_PRIVATE_KEY": secret, "POLYMARKET_LIVE_ENABLED": "0"}
        with mock.patch.object(ple, "_load_env", return_value=env), \
             mock.patch.object(ple, "_rpc", side_effect=fake_rpc), \
             mock.patch.object(ple, "clob_server_version", return_value=2):
            rep = ple.check_wallet()
        txt = json.dumps(rep)
        self.assertNotIn(secret, txt)
        self.assertNotIn("ab" * 32, txt)
        self.assertTrue(rep["address"].startswith("0x"))
        self.assertEqual(rep["pol_gas"], 2.0)
        self.assertEqual(rep["pusd"], 30.0)
        self.assertEqual(len(rep["approvals"]), 4)
        self.assertEqual([a["max_approved"] for a in rep["approvals"]], [True, True, True, False])
        self.assertFalse(rep["all_max_approved"])
        self.assertTrue(rep["all_ctf_approved"])
        self.assertEqual(rep["clob_server_version"], 2)
        self.assertTrue(rep["locks"]["prediction_poly.PAPER_ONLY"])

    def test_cli_check_wallet(self):
        import io, contextlib
        buf = io.StringIO()
        with mock.patch.object(ple, "check_wallet", return_value={"read_only": True, "address": "0x1"}), \
             contextlib.redirect_stdout(buf):
            self.assertEqual(ple._main(["--check-wallet"]), 0)
        self.assertIn("0x1", buf.getvalue())

    def test_protected_files_unchanged(self):
        self.assertEqual(sha(os.path.join(SRC, "risk.py")), RISK_SHA)
        self.assertIsInstance(pp.PAPER_ONLY, bool)
        if os.name != "nt":
            self.assertIs(pp.PAPER_ONLY, True)
        with mock.patch.object(pp, "PAPER_ONLY", True):
            self.assertFalse(ple.poly_live_armed_flags())


if __name__ == "__main__":
    unittest.main(verbosity=2)
