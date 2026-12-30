import datetime as dt
import os
import sqlite3
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import hip3_shadow as H  # noqa: E402

CST = H.CST


def ms(y, mo, d, h, mi=0):
    return int(dt.datetime(y, mo, d, h, mi, tzinfo=CST).timestamp() * 1000)


def mk_conn():
    c = sqlite3.connect(':memory:')
    c.row_factory = sqlite3.Row
    c.execute('CREATE TABLE positions (id INTEGER PRIMARY KEY, symbol TEXT, status TEXT)')
    c.execute('CREATE TABLE desk_state (id INTEGER PRIMARY KEY, equity_usd REAL, paper_trading_pnl_usd REAL)')
    c.execute("INSERT INTO positions (symbol, status) VALUES ('SOL', 'OPEN')")
    c.execute('INSERT INTO desk_state (id, equity_usd, paper_trading_pnl_usd) VALUES (1, 1551.88, -3.03)')
    return c


def flat_bars(start_ms, n, px=100.0):
    return [dict(t=start_ms + i * H.HOUR_MS, o=px, h=px * 1.001, l=px * 0.999, c=px) for i in range(n)]


def snapshot(conn):
    return (tuple(conn.execute('SELECT COUNT(*), MAX(id) FROM positions').fetchone()),
            tuple(conn.execute('SELECT equity_usd, paper_trading_pnl_usd FROM desk_state').fetchone()))


class DateGating(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(H.MARKETS, ('xyz:SP500', 'xyz:XYZ100', 'xyz:NVDA', 'xyz:CL'))
        self.assertEqual(H.TEST_DATES, (dt.date(2026, 12, 28), dt.date(2026, 12, 29)))
        self.assertEqual(H.NOTIONAL, 250.0)
        self.assertEqual(H.MAX_POS, 3)
        self.assertAlmostEqual(H.TAKER_FEE, 0.00009)

    def test_entries_only_on_test_days_in_session(self):
        for day in (26, 27, 30, 31):
            for h in range(24):
                self.assertFalse(H.entries_allowed(ms(2026, 12, day, h)), (day, h))
        for day in (28, 29):
            for h in range(24):
                self.assertEqual(H.entries_allowed(ms(2026, 12, day, h)), 9 <= h < 15, (day, h))
        self.assertFalse(H.entries_allowed(ms(2026, 12, 28, 8)))

    def test_session_close(self):
        self.assertFalse(H.session_close_bar(ms(2026, 12, 28, 14)))
        self.assertTrue(H.session_close_bar(ms(2026, 12, 28, 15)))
        self.assertTrue(H.session_close_bar(ms(2026, 12, 26, 10)))

    def test_past_test_end(self):
        self.assertFalse(H.past_test_end(ms(2026, 12, 29, 14, 59)))
        self.assertTrue(H.past_test_end(ms(2026, 12, 29, 15, 0)))
        self.assertTrue(H.past_test_end(ms(2026, 12, 30, 9)))
        self.assertFalse(H.past_test_end(ms(2026, 12, 26, 10)))


class Costs(unittest.TestCase):
    def test_fee_and_slippage_split(self):
        fees, slip = H.trade_costs('xyz:SP500', 100.0, 100.0)
        self.assertAlmostEqual(fees, 0.00009 * 250 * 2)
        self.assertAlmostEqual(slip, (0.14 / 2 / 1e4 + 0.0001) * 250 * 2)
        fees, slip = H.trade_costs('xyz:NVDA', 100.0, 110.0)
        self.assertAlmostEqual(fees + slip, H.side_cost('xyz:NVDA') * 250 * 2.1)

    def test_funding_sign(self):
        conn = mk_conn()
        H.ensure_tables(conn)
        eng = H.Engine(conn, {}, {'xyz:CL': {ms(2026, 12, 28, 10) // H.HOUR_MS: 0.0001}})
        p = eng._open('xyz:CL', 1, ms(2026, 12, 28, 10), 80.0, 1.0, ms(2026, 12, 28, 10))
        eng._funding(p, ms(2026, 12, 28, 10))
        self.assertAlmostEqual(p['funding_usd'], -0.0001 * 250)
        eng._funding(p, ms(2026, 12, 28, 10))
        self.assertAlmostEqual(p['funding_usd'], -0.0001 * 250)
        q = eng._open('xyz:CL', -1, ms(2026, 12, 28, 11), 80.0, 1.0, ms(2026, 12, 28, 11))
        eng._funding(q, ms(2026, 12, 28, 10))
        self.assertAlmostEqual(q['funding_usd'], 0.0001 * 250)


def breakout_data(day, direction=1):
    start = ms(2026, 12, day, 8) - 120 * H.HOUR_MS
    data = dict(candles={}, funding={}, mids={}, marks={}, symbols_ok=list(H.MARKETS), errors=[])
    for k, c in enumerate(H.MARKETS):
        bars = flat_bars(start, 140, 100.0 + k)
        for b in bars:
            if b['t'] == ms(2026, 12, day, 8):
                if direction == 1:
                    b.update(h=b['c'] * 1.05, c=b['c'] * 1.04)
                else:
                    b.update(l=b['c'] * 0.95, c=b['c'] * 0.96)
            if b['t'] == ms(2026, 12, day, 9):
                f = 1.04 if direction == 1 else 0.96
                b.update(o=b['c'] * f, c=b['c'] * f, h=b['c'] * f * 1.002, l=b['c'] * f * 0.998)
        for b in bars:
            if b['t'] > ms(2026, 12, day, 9):
                px = b['c'] * (1.04 if direction == 1 else 0.96)
                b.update(o=px, c=px, h=px * 1.001, l=px * 0.999)
        data['candles'][c] = bars
        data['funding'][c] = {}
    return data


class EngineFlow(unittest.TestCase):
    def _run_day(self, day, direction=1):
        conn = mk_conn()
        before = snapshot(conn)
        data = breakout_data(day, direction)
        H.ensure_tables(conn)
        H._set(conn, 'last_closed_bar_ms', ms(2026, 12, day, 7))
        H.step(conn, data, ms(2026, 12, day, 9, 5))
        return conn, data, before

    def test_entry_on_test_day_max3_and_sizing(self):
        conn, data, before = self._run_day(28)
        rows = [dict(r) for r in conn.execute('SELECT * FROM hip3_shadow_positions ORDER BY id')]
        self.assertEqual(len(rows), 3)
        self.assertEqual([r['symbol'] for r in rows], list(H.MARKETS[:3]))
        for r in rows:
            self.assertEqual(r['side'], 'LONG')
            self.assertEqual(r['size_usd'], 250.0)
            self.assertAlmostEqual(r['qty'], 250.0 / r['entry_price'])
            self.assertEqual(r['entry_time'], '2026-12-28 09:00:00')
            self.assertEqual(r['status'], 'OPEN')
            self.assertAlmostEqual(r['stop_price'], r['entry_price'] - 2 * r['atr_entry'])
        self.assertEqual(snapshot(conn), before)

    def test_short_entry(self):
        conn, data, before = self._run_day(29, direction=-1)
        rows = [dict(r) for r in conn.execute('SELECT * FROM hip3_shadow_positions')]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r['side'] == 'SHORT' for r in rows))
        self.assertTrue(all(r['stop_price'] > r['entry_price'] for r in rows))

    def test_no_entry_outside_test_days(self):
        for day in (24, 26, 27, 30, 31):
            conn, _, before = self._run_day(day)
            n = conn.execute('SELECT COUNT(*) FROM hip3_shadow_positions').fetchone()[0]
            self.assertEqual(n, 0, day)
            self.assertEqual(snapshot(conn), before)

    def test_session_close_exit_and_pnl(self):
        conn, data, before = self._run_day(28)
        H.step(conn, data, ms(2026, 12, 28, 15, 1))
        rows = [dict(r) for r in conn.execute('SELECT * FROM hip3_shadow_positions')]
        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertEqual(r['status'], 'CLOSED')
            self.assertEqual(r['exit_reason'], 'session_close')
            self.assertEqual(r['exit_time'], '2026-12-28 15:00:00')
            self.assertAlmostEqual(r['net_pnl_usd'], r['gross_pnl_usd'] - r['fees_usd'] - r['slippage_usd'] + r['funding_usd'])
            self.assertAlmostEqual(r['fees_usd'], H.TAKER_FEE * 250 * (1 + r['exit_price'] / r['entry_price']))
        self.assertEqual(snapshot(conn), before)

    def test_flatten_after_test_end(self):
        conn, data, before = self._run_day(29)
        conn.execute("UPDATE hip3_shadow_positions SET status='OPEN', exit_reason=NULL")
        data['mids'] = {c: 101.0 for c in H.MARKETS}
        H.step(conn, data, ms(2026, 12, 29, 15, 30))
        rows = [dict(r) for r in conn.execute('SELECT * FROM hip3_shadow_positions')]
        self.assertTrue(rows)
        self.assertTrue(all(r['status'] == 'CLOSED' for r in rows))
        self.assertEqual(H._get(conn, 'test_complete'), '1')
        self.assertEqual(snapshot(conn), before)


class TickSafety(unittest.TestCase):
    def test_api_timeout_is_graceful(self):
        conn = mk_conn()
        before = snapshot(conn)

        def boom(now_ms):
            raise TimeoutError('simulated timeout')
        res = H.tick(conn, now_ms=ms(2026, 12, 26, 10), fetch=boom, force=True)
        self.assertFalse(res['ok'])
        kinds = [r[0] for r in conn.execute('SELECT kind FROM hip3_shadow_log')]
        self.assertIn('ERROR', kinds)
        self.assertEqual(snapshot(conn), before)

    def test_feed_unavailable_logs_scan(self):
        conn = mk_conn()
        res = H.tick(conn, now_ms=ms(2026, 12, 26, 10), force=True,
                     fetch=lambda n: dict(candles={}, funding={}, errors=['candles: timeout']))
        self.assertFalse(res['ok'])
        r = conn.execute('SELECT kind, feed_ok FROM hip3_shadow_log').fetchone()
        self.assertEqual((r[0], r[1]), ('SCAN', 0))

    def test_saturday_tick_logs_and_opens_nothing(self):
        conn = mk_conn()
        before = snapshot(conn)
        data = breakout_data(26)
        res = H.tick(conn, now_ms=ms(2026, 12, 26, 10, 30), fetch=lambda n: data, force=True)
        self.assertTrue(res['ok'])
        self.assertEqual(res['phase'], 'PRE_TEST')
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM hip3_shadow_positions').fetchone()[0], 0)
        r = conn.execute("SELECT kind, feed_ok FROM hip3_shadow_log WHERE kind='SCAN'").fetchone()
        self.assertEqual(r[1], 1)
        self.assertEqual(snapshot(conn), before)

    def test_rate_limit(self):
        conn = mk_conn()
        H._last_tick = 0.0
        data = breakout_data(26)
        H.tick(conn, now_ms=ms(2026, 12, 26, 10), fetch=lambda n: data)
        r2 = H.tick(conn, now_ms=ms(2026, 12, 26, 10), fetch=lambda n: data)
        self.assertEqual(r2.get('skipped'), 'rate_limited')

    def test_no_trading_code_paths(self):
        with open(os.path.join(BASE, 'hip3_shadow.py'), encoding='utf-8') as f:
            src = f.read()
        for bad in ('INSERT INTO positions', 'UPDATE positions', 'UPDATE desk_state', 'INSERT INTO orders',
                    '/exchange', 'live_exec', 'import risk'):
            self.assertNotIn(bad, src)


class DeskHook(unittest.TestCase):
    def test_desk_starts_shadow_thread(self):
        with open(os.path.join(BASE, 'desk.py'), encoding='utf-8') as f:
            src = f.read()
        self.assertIn('hip3_shadow', src)
        self.assertIn('GB-75', src)


if __name__ == '__main__':
    unittest.main()
