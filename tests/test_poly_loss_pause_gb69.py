"""GB-69 unit tests: Polymarket closes feed the shared 3-consecutive-loss -> 30-min pause.
Offline (no network), temp DB. risk.py is only read."""
import hashlib, os, sys, tempfile, time, unittest
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, SRC)
TMP = tempfile.mkdtemp(prefix="gb69_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")
os.environ["TIMELESS_POLY_INTEL_SNAPSHOT"] = os.path.join(TMP, "poly_intel_snapshot.json")
import db as _db0  # noqa: E402
_db0.init_db()

import db  # noqa: E402
import risk  # noqa: E402
import prediction  # noqa: E402
import prediction_poly as pp  # noqa: E402

RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"
END_A = 1798300800.0


def cand(coin, direction, end_ts, edge, tf="15m", maker=0.75):
    slug = "%s-updown-%s-%d" % (coin.lower(), tf, int(end_ts) - pp.TIMEFRAMES[tf])
    return {"coin": coin, "timeframe": tf, "slug": slug, "question": "%s Up or Down %s" % (coin, tf),
            "condition_id": "cond-" + slug, "start_ts": end_ts - pp.TIMEFRAMES[tf], "end_ts": end_ts,
            "s_open": 100.0, "s_now": 100.5, "outcome": direction, "token_id": "tok-" + slug + direction,
            "best_bid": maker - 0.01, "best_ask": maker + 0.01, "maker_px": maker, "p_est": 0.85,
            "edge": edge + 0.01, "stressed_edge": edge, "weight": 0.0075, "fee_rate": 0.07, "tick": 0.01}


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC-6")


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        pp.ensure_tables(self.conn)
        pp.ensure_loss_streak_table(self.conn)  # install marker before any test close
        for t in ("prediction_poly_orders", "prediction_poly_positions", pp.LOSS_STREAK_SEEN_TABLE):
            self.conn.execute("DELETE FROM " + t)
        self.conn.execute("DELETE FROM positions")
        self.conn.execute("DELETE FROM decisions")
        self.conn.execute("DELETE FROM events WHERE kind IN ('LOSS_PAUSE','POLY_LOSS_STREAK_INIT')")
        self.conn.execute("UPDATE desk_state SET equity_usd=1000, kill_switch=0, consecutive_losses=0,"
                          " pause_until=NULL WHERE id=1")
        self.conn.commit()
        pp._skip_logged.clear()
        self.saved = (pp.intel_gate, pp.clob_gate, pp.fundamentals, pp.resolution, prediction.entry_block)
        pp.intel_gate = lambda coin, d: (None, "")
        pp.clob_gate = lambda c, now=None: (None, "")
        pp.fundamentals = None
        prediction.entry_block = lambda conn: None  # isolate the GB-69 gate inside place_maker_orders

    def tearDown(self):
        pp.intel_gate, pp.clob_gate, pp.fundamentals, pp.resolution, prediction.entry_block = self.saved
        self.conn.close()

    # ---- helpers
    def st(self):
        return db.state(self.conn)

    def set_streak(self, n, pause_until=None):
        self.conn.execute("UPDATE desk_state SET consecutive_losses=?, pause_until=? WHERE id=1", (n, pause_until))
        self.conn.commit()

    def add_poly(self, coin="BTC", direction="Up", tf="15m", entry=0.75, size=10.0, end_ts=None):
        sym = pp.pos_symbol(coin, tf, direction)
        end_ts = end_ts if end_ts is not None else time.time() + 600
        cur = self.conn.execute(
            "INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
            " pnl_usd, mint, remaining_frac, realized_usd, mode, entry_mint_sig)"
            " VALUES (?,?,?,'LONG',?,0.6,?,'OPEN',0,?,1.0,0,'PAPER',?)",
            (db.ts(), pp.SLEEVE, sym, entry, size, "tok-" + sym, "cond-" + sym))
        pid = cur.lastrowid
        self.conn.execute(
            "INSERT INTO prediction_poly_positions (position_id, slug, coin, timeframe, direction, token_id,"
            " condition_id, start_ts, end_ts, s_open, s_entry, p_est, fee_rate, tp_price, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "s-" + sym, coin, tf, direction, "tok-" + sym, "cond-" + sym, end_ts - 900, end_ts,
             100.0, 100.0, 0.85, 0.07, 0.95, db.ts()))
        self.conn.commit()
        return pid

    def close_via_close_paper(self, pid, exit_px, closed_at=None):
        pos = self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        r = prediction.close_paper(self.conn, pos, exit_px, "Polymarket window settled -> $%.2f (test)" % exit_px, 0.0)
        if closed_at:
            self.conn.execute("UPDATE positions SET closed_at=? WHERE id=?", (closed_at, pid))
            self.conn.commit()
        return r

    def dashboard_settle(self, pid, pnl, closed_at=None):
        """Mimic dashboard._gb63_settle_poly: closes the row directly, never touches the streak."""
        self.conn.execute("UPDATE positions SET status='CLOSED', closed_at=?, pnl_usd=?, exit_reason=?,"
                          " last_price=0.5 WHERE id=?",
                          (closed_at or db.ts(), pnl, "MANUAL PAPER SETTLE (dashboard)", pid))
        self.conn.commit()

    def perps_close(self, realized):
        """Replicates desk.py exit_position() streak arithmetic for a PERPS close."""
        st = self.st()
        if realized < 0:
            cl = st["consecutive_losses"] + 1
            pause = None
            if cl >= risk.CONSECUTIVE_LOSSES_PAUSE:
                pause = fmt(db.now_local() + timedelta(minutes=risk.LOSS_PAUSE_MINUTES))
                cl = 0
            self.conn.execute("UPDATE desk_state SET consecutive_losses=?, pause_until=COALESCE(?, pause_until)"
                              " WHERE id=1", (cl, pause))
        else:
            self.conn.execute("UPDATE desk_state SET consecutive_losses=0 WHERE id=1")
        self.conn.commit()

    def events(self, kind="LOSS_PAUSE"):
        return self.conn.execute("SELECT * FROM events WHERE kind=? ORDER BY id", (kind,)).fetchall()

    def pause_skips(self):
        return self.conn.execute("SELECT * FROM decisions WHERE sleeve='PREDICTION' AND action='SKIP'"
                                 " AND reason LIKE 'Polymarket SKIP: Loss streak pause active%' ORDER BY id").fetchall()

    def place(self, cands, block=None):
        return pp.place_maker_orders(self.conn, {"candidates": list(cands)}, block)[0]

    def orders(self):
        return self.conn.execute("SELECT * FROM prediction_poly_orders ORDER BY id").fetchall()


class TestStreakCounting(Base):
    def test_constants_read_from_risk(self):
        self.assertEqual(risk.CONSECUTIVE_LOSSES_PAUSE, 3)
        self.assertEqual(risk.LOSS_PAUSE_MINUTES, 30)
        with open(os.path.join(SRC, "risk.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), RISK_SHA)

    def test_close_paper_alone_does_not_touch_streak_gap(self):
        pid = self.add_poly()
        self.close_via_close_paper(pid, 0.0)
        self.assertEqual(self.st()["consecutive_losses"], 0)  # the pre-GB-69 gap, inside prediction.py

    def test_first_and_second_poly_loss_increment_without_pause(self):
        p1 = self.add_poly("BTC")
        self.close_via_close_paper(p1, 0.0)
        self.assertEqual(pp.sync_loss_streak(self.conn), [p1])
        self.assertEqual(self.st()["consecutive_losses"], 1)
        self.assertIsNone(self.st()["pause_until"])
        p2 = self.add_poly("ETH")
        self.close_via_close_paper(p2, 0.0)
        pp.sync_loss_streak(self.conn)
        self.assertEqual(self.st()["consecutive_losses"], 2)
        self.assertIsNone(self.st()["pause_until"])
        self.assertEqual(len(self.events()), 0)

    def test_third_poly_loss_sets_pause_30min_and_logs_event(self):
        self.set_streak(2)
        pid = self.add_poly("SOL")
        self.close_via_close_paper(pid, 0.0)
        before = db.now_local()
        pp.sync_loss_streak(self.conn)
        st = self.st()
        self.assertTrue(st["pause_until"].endswith(" UTC-6"))
        pu = datetime.strptime(st["pause_until"][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
        self.assertAlmostEqual((pu - before).total_seconds(), 30 * 60, delta=5)
        self.assertEqual(st["consecutive_losses"], 0)  # desk.py resets the streak when the pause starts
        ev = self.events()
        self.assertEqual(len(ev), 1)
        self.assertIn("#%d" % pid, ev[0]["detail"])

    def test_mixed_perps_then_poly_loss_triggers_pause(self):
        self.perps_close(-5.0)
        self.perps_close(-3.0)
        self.assertEqual(self.st()["consecutive_losses"], 2)
        pid = self.add_poly("XRP", "Down")
        self.dashboard_settle(pid, -9.67)  # dashboard manual settle path
        pp.sync_loss_streak(self.conn)
        self.assertIsNotNone(self.st()["pause_until"])
        self.assertTrue(prediction.pause_active(self.st()["pause_until"]))
        self.assertEqual(len(self.events()), 1)

    def test_winning_poly_trade_resets_streak(self):
        self.set_streak(2)
        pid = self.add_poly("BTC")
        self.close_via_close_paper(pid, 1.0)
        pp.sync_loss_streak(self.conn)
        self.assertEqual(self.st()["consecutive_losses"], 0)
        self.assertIsNone(self.st()["pause_until"])

    def test_win_does_not_clear_existing_pause_like_desk(self):
        fut = fmt(db.now_local() + timedelta(minutes=20))
        self.set_streak(0, fut)
        pid = self.add_poly("BTC")
        self.close_via_close_paper(pid, 1.0)
        pp.sync_loss_streak(self.conn)
        self.assertEqual(self.st()["pause_until"], fut)

    def test_each_close_counted_once(self):
        pid = self.add_poly("BTC")
        self.close_via_close_paper(pid, 0.0)
        pp.sync_loss_streak(self.conn)
        pp.sync_loss_streak(self.conn)
        pp.manage_positions(self.conn)
        self.assertEqual(self.st()["consecutive_losses"], 1)

    def test_closes_applied_in_close_time_order(self):
        # loss closed earlier, win closed later -> final streak 0
        a = self.add_poly("BTC")
        b = self.add_poly("ETH")
        t0 = db.now_local()
        self.dashboard_settle(b, +3.0, fmt(t0 + timedelta(seconds=2)))
        self.dashboard_settle(a, -3.0, fmt(t0 + timedelta(seconds=1)))
        pp.sync_loss_streak(self.conn)
        self.assertEqual(self.st()["consecutive_losses"], 0)
        # reverse: win earlier, loss later -> streak 1
        self.conn.execute("DELETE FROM " + pp.LOSS_STREAK_SEEN_TABLE)
        self.conn.execute("UPDATE positions SET closed_at=? WHERE id=?", (fmt(t0 + timedelta(seconds=1)), b))
        self.conn.execute("UPDATE positions SET closed_at=? WHERE id=?", (fmt(t0 + timedelta(seconds=2)), a))
        self.conn.commit()
        pp.sync_loss_streak(self.conn)
        self.assertEqual(self.st()["consecutive_losses"], 1)

    def test_non_poly_prediction_rows_ignored(self):
        self.conn.execute("INSERT INTO positions (opened_at, closed_at, sleeve, symbol, side, entry_price, stop_price,"
                          " size_usd, status, pnl_usd) VALUES (?,?,'PREDICTION','#1230','LONG',0.5,0.4,5,'CLOSED',-5)",
                          (db.ts(), db.ts()))
        self.conn.commit()
        self.assertEqual(pp.sync_loss_streak(self.conn), [])
        self.assertEqual(self.st()["consecutive_losses"], 0)

    def test_manage_positions_settlement_counts_loss(self):
        pid = self.add_poly("BTC", end_ts=time.time() - 5)
        pp.resolution = lambda meta, pos: 0.0
        pp.manage_positions(self.conn)
        row = self.conn.execute("SELECT status, pnl_usd FROM positions WHERE id=?", (pid,)).fetchone()
        self.assertEqual(row["status"], "CLOSED")
        self.assertLess(row["pnl_usd"], 0)
        self.assertEqual(self.st()["consecutive_losses"], 1)

    def test_engine_step_counts_dashboard_settle(self):
        eng = pp.PolyEngine()
        eng.last_manage = time.time() + 1e6
        eng.last_scan = time.time() + 1e6
        pid = self.add_poly("SOL")
        self.dashboard_settle(pid, -10.0)
        eng.step(self.conn)
        self.assertEqual(self.st()["consecutive_losses"], 1)

    def test_pre_existing_closed_positions_not_replayed_at_install(self):
        pid = self.add_poly("BTC")
        self.dashboard_settle(pid, -10.0)
        self.conn.execute("DROP TABLE " + pp.LOSS_STREAK_SEEN_TABLE)
        self.conn.commit()
        pp.ensure_loss_streak_table(self.conn)
        self.assertEqual(pp.sync_loss_streak(self.conn), [])
        self.assertEqual(self.st()["consecutive_losses"], 0)


class TestEntryGate(Base):
    def test_active_pause_blocks_new_maker_orders_with_skip(self):
        self.set_streak(0, fmt(db.now_local() + timedelta(minutes=25)))
        placed = self.place([cand("BTC", "Up", END_A, 0.09), cand("ETH", "Down", END_A + 900, 0.08)])
        self.assertEqual(placed, 0)
        self.assertEqual(len(self.orders()), 0)
        sk = self.pause_skips()
        self.assertEqual(len(sk), 2)
        self.assertIn("min left", sk[0]["reason"])
        self.assertEqual(sk[0]["sleeve"], "PREDICTION")

    def test_active_pause_still_settles_open_positions(self):
        self.set_streak(0, fmt(db.now_local() + timedelta(minutes=25)))
        pid = self.add_poly("BTC", end_ts=time.time() - 5)
        pp.resolution = lambda meta, pos: 1.0
        pp.manage_positions(self.conn)
        row = self.conn.execute("SELECT status, pnl_usd FROM positions WHERE id=?", (pid,)).fetchone()
        self.assertEqual(row["status"], "CLOSED")
        self.assertGreater(row["pnl_usd"], 0)

    def test_expired_pause_allows_entries(self):
        self.set_streak(0, fmt(db.now_local() - timedelta(minutes=1)))
        placed = self.place([cand("BTC", "Up", END_A, 0.09)])
        self.assertEqual(placed, 1)
        self.assertEqual(len(self.pause_skips()), 0)

    def test_no_pause_allows_entries(self):
        placed = self.place([cand("ETH", "Down", END_A, 0.09)])
        self.assertEqual(placed, 1)

    def test_third_loss_then_block_end_to_end(self):
        self.set_streak(2)
        pid = self.add_poly("SOL", end_ts=time.time() - 5)
        pp.resolution = lambda meta, pos: 0.0
        pp.manage_positions(self.conn)
        self.assertTrue(prediction.pause_active(self.st()["pause_until"]))
        self.assertEqual(self.place([cand("BTC", "Up", END_A, 0.09)]), 0)
        self.assertEqual(len(self.pause_skips()), 1)
        # pause expires -> entries allowed again
        self.conn.execute("UPDATE desk_state SET pause_until=? WHERE id=1",
                          (fmt(db.now_local() - timedelta(seconds=1)),))
        self.conn.commit()
        self.assertEqual(self.place([cand("BTC", "Up", END_A, 0.09)]), 1)

    def test_dashboard_pause_parser_compatible(self):
        self.set_streak(2)
        pid = self.add_poly("XRP")
        self.close_via_close_paper(pid, 0.0)
        pp.sync_loss_streak(self.conn)
        pu = self.st()["pause_until"]
        try:
            import dashboard
            self.assertTrue(dashboard.pause_is_active(pu))
        except ImportError:
            pass
        # dashboard.pause_is_active parses pu[:19] as '%Y-%m-%d %H:%M:%S' in db.TZ
        parsed = datetime.strptime(str(pu)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
        self.assertGreater(parsed, db.now_local())
        self.assertTrue(pp.loss_pause_block(self.conn))


if __name__ == "__main__":
    unittest.main()
