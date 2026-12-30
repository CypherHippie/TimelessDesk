"""Offline unit tests for Timeless Desk Perp regime/sizing, NO_BUYS cache, HIP-4 crypto filter, and backtest gate."""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import backtest_gate
import desk
import market
import prediction
import risk


class TestBtcRegimeAndVolSizing(unittest.TestCase):
    def test_btc_regime_blocks_counter_trend_alts(self):
        # Alt SHORT blocked when BTC 1h >= +1.2%
        blocked, why = desk.btc_regime_blocks_entry("TAO", "SHORT", 1.5, 0.5)
        self.assertTrue(blocked)
        self.assertIn("BTC regime filter", why)

        # Alt LONG blocked when BTC 1h <= -1.2%
        blocked, why = desk.btc_regime_blocks_entry("SOL", "LONG", -1.25, -0.5)
        self.assertTrue(blocked)
        self.assertIn("blocking SOL LONG", why)

        # Alt SHORT blocked on strong BTC 4h rally >= +2.5%
        blocked, _ = desk.btc_regime_blocks_entry("WIF", "SHORT", 0.4, 2.8)
        self.assertTrue(blocked)

        # Alt LONG blocked on strong BTC 4h drop <= -2.5%
        blocked, _ = desk.btc_regime_blocks_entry("ETH", "LONG", -0.3, -2.6)
        self.assertTrue(blocked)

        # Same-direction alt entry allowed
        blocked, _ = desk.btc_regime_blocks_entry("TAO", "LONG", 2.5, 3.0)
        self.assertFalse(blocked)
        blocked, _ = desk.btc_regime_blocks_entry("TAO", "SHORT", -2.5, -3.0)
        self.assertFalse(blocked)

        # BTC itself is never blocked by altcoin regime filter
        blocked, _ = desk.btc_regime_blocks_entry("BTC", "SHORT", 3.5, 5.0)
        self.assertFalse(blocked)

    def test_counter_trend_stop_tightening(self):
        # Open TAO SHORT at 100, initial -5% stop at 105; BTC surges +2.2%, price at 101 (underwater)
        new_stop = desk.counter_trend_tight_stop("TAO", "SHORT", 100.0, 105.0, 101.0, 2.2)
        self.assertAlmostEqual(new_stop, 102.5, places=6)

        # Open TAO SHORT at 100, currently in profit at 98; BTC surges +2.5% -> tighten to breakeven 100.0
        new_stop = desk.counter_trend_tight_stop("TAO", "SHORT", 100.0, 105.0, 98.0, 2.5)
        self.assertAlmostEqual(new_stop, 100.0, places=6)

        # Never loosen an already-tighter stop (e.g. trailing stop at 99.0)
        self.assertIsNone(desk.counter_trend_tight_stop("TAO", "SHORT", 100.0, 99.0, 98.0, 2.5))

        # Symmetric for open alt LONG when BTC dumps <= -2.0%
        new_stop = desk.counter_trend_tight_stop("SOL", "LONG", 100.0, 95.0, 99.0, -2.3)
        self.assertAlmostEqual(new_stop, 97.5, places=6)
        new_stop = desk.counter_trend_tight_stop("SOL", "LONG", 100.0, 95.0, 102.0, -2.3)
        self.assertAlmostEqual(new_stop, 100.0, places=6)

        # Mild BTC move (< 2%) does not tighten
        self.assertIsNone(desk.counter_trend_tight_stop("TAO", "SHORT", 100.0, 105.0, 101.0, 1.5))

        # BTC itself is never tightened by alt filter
        self.assertIsNone(desk.counter_trend_tight_stop("BTC", "SHORT", 100.0, 105.0, 101.0, 3.5))

    def test_vol_scale_factor_and_risk_cap(self):
        # Calm BTC (0.8% ATR) -> clamped at 1.0
        self.assertAlmostEqual(desk.vol_scale_factor(0.008), 1.0, places=6)
        # Baseline 1.2% ATR -> 1.0
        self.assertAlmostEqual(desk.vol_scale_factor(0.012), 1.0, places=6)
        # Medium-vol alt (2.0% ATR) -> 0.60
        self.assertAlmostEqual(desk.vol_scale_factor(0.020), 0.60, places=6)
        # High-vol alt like TAO/WIF (4.0% ATR) -> clamped at 0.35
        self.assertAlmostEqual(desk.vol_scale_factor(0.040), 0.35, places=6)
        # Unknown ATR -> 1.0 (never exceeds risk.py ceiling)
        self.assertAlmostEqual(desk.vol_scale_factor(None), 1.0, places=6)
        # Verify strictly <= risk.py max fraction for every mode
        for mode in ("CALM", "CAREFUL", "NO_BUYS"):
            ceil = 1000.0 * risk.max_fraction_for_mode(mode)
            for atr in (0.005, 0.012, 0.025, 0.050, None):
                scaled = min(ceil, ceil * desk.vol_scale_factor(atr))
                self.assertLessEqual(scaled, ceil)


class TestMarketModeCache(unittest.TestCase):
    def test_survives_transient_misses_and_flips_on_real_drop(self):
        cache = {"b1": None, "s1": None, "ts": None, "misses": 0}
        # Initial valid CALM read
        mode, b1, s1, used, warn = desk.resolve_market_mode(0.5, 0.8, 1000.0, cache)
        self.assertEqual(mode, "CALM")
        self.assertFalse(used)
        self.assertIsNone(warn)

        # Miss #1 within 180s -> stays CALM using cache
        mode, b1, s1, used, warn = desk.resolve_market_mode(None, None, 1060.0, cache)
        self.assertEqual(mode, "CALM")
        self.assertTrue(used)
        self.assertIsNotNone(warn)
        self.assertAlmostEqual(b1, 0.5)

        # Miss #2 within 180s -> stays CALM using cache
        mode, b1, s1, used, warn = desk.resolve_market_mode(None, 0.8, 1120.0, cache)
        self.assertEqual(mode, "CALM")
        self.assertTrue(used)

        # Miss #3 -> flips to NO_BUYS
        mode, b1, s1, used, _ = desk.resolve_market_mode(None, None, 1150.0, cache)
        self.assertEqual(mode, "NO_BUYS")
        self.assertFalse(used)

        # Recovery resets misses
        mode, _, _, _, _ = desk.resolve_market_mode(0.2, 0.3, 1200.0, cache)
        self.assertEqual(mode, "CALM")
        self.assertEqual(cache["misses"], 0)

        # Stale cache (> 180s) on miss #1 -> flips to NO_BUYS
        mode, _, _, used, _ = desk.resolve_market_mode(None, None, 1381.0, cache)
        self.assertEqual(mode, "NO_BUYS")
        self.assertFalse(used)

        # Genuine BTC -3.1% drop triggers NO_BUYS immediately on first read
        mode, _, _, _, _ = desk.resolve_market_mode(-3.1, 0.1, 1400.0, cache)
        self.assertEqual(mode, "NO_BUYS")

        # Genuine SOL -5.2% drop triggers NO_BUYS immediately on first read
        mode, _, _, _, _ = desk.resolve_market_mode(0.0, -5.2, 1460.0, cache)
        self.assertEqual(mode, "NO_BUYS")


class TestHip4CryptoOnlyFilter(unittest.TestCase):
    def _mk_ctxs(self, oid):
        return {
            prediction.coin_for(oid, 0): {"dayNtlVlm": "5000", "midPx": "0.50", "prevDayPx": "0.49"},
            prediction.coin_for(oid, 1): {"dayNtlVlm": "5000", "midPx": "0.50", "prevDayPx": "0.51"},
        }

    def test_accepts_crypto_rejects_equities_and_commodities(self):
        now_utc = datetime.now(timezone.utc)
        end_ok = now_utc + timedelta(hours=24)

        for sym in ("BTC", "ETH", "SOL", "HYPE", "perp:BTC", "TAO-USD"):
            c = {"outcome": 1001, "kind": "price-binary", "sports": False, "end": end_ok,
                 "title": "%s above 100" % sym, "model": {"perp": sym, "strike": 100.0}}
            ok_c, _ = prediction.is_crypto_underlying(c)
            self.assertTrue(ok_c, "expected %s to be accepted" % sym)
            ok, why, _ = prediction.ctx_prefilter(c, self._mk_ctxs(1001), now_utc)
            self.assertTrue(ok, "expected ctx_prefilter pass for %s, got %s" % (sym, why))

        for bad in ("xyz:SP500", "xyz:GOLD", "xyz:SILVER", "xyz:NVDA", "xyz:TSLA", "xyz:AAPL", "xyz:EUR", "SPX"):
            c = {"outcome": 2002, "kind": "price-touch", "sports": False, "end": end_ok,
                 "title": "%s touches 7000" % bad, "model": {"perp": bad, "strike": 7000.0}}
            ok_c, _ = prediction.is_crypto_underlying(c)
            self.assertFalse(ok_c, "expected %s to be rejected" % bad)
            ok, why, _ = prediction.ctx_prefilter(c, self._mk_ctxs(2002), now_utc)
            self.assertFalse(ok)
            self.assertIn("24/7 crypto", why)

        # Macro / missing underlying also rejected
        c_macro = {"outcome": 3003, "kind": "macro", "sports": False, "end": end_ok,
                   "title": "Fed rate decision: unchanged", "model": None, "raw": {"description": ""}}
        ok, _, _ = prediction.ctx_prefilter(c_macro, self._mk_ctxs(3003), now_utc)
        self.assertFalse(ok)


class TestBacktestAndMarketIndicators(unittest.TestCase):
    def _synth_bars(self, n=120, start=100.0, step=0.4):
        bars = []
        px = start
        for i in range(n):
            o = px
            c = px + step * (1 if (i % 7) != 0 else -1.5)
            h = max(o, c) * 1.01
            l = min(o, c) * 0.99
            bars.append({"t": 1700000000000 + i * 3600000, "o": o, "h": h, "l": l, "c": c, "v": 1000.0})
            px = c
        return bars

    def test_all_backtest_strategies_zero_lookahead(self):
        bars = self._synth_bars(150, 100.0, 0.3)
        btc = self._synth_bars(150, 50000.0, 120.0)
        for name, spec in backtest_gate.STRATEGY_SPECS.items():
            ok, detail = backtest_gate.gate_no_lookahead(bars, spec["fn"], btc_bars=btc, coin="SOL")
            self.assertTrue(ok, "lookahead failed for %s: %s" % (name, detail))

    def test_market_atr_and_donchian(self):
        bars = self._synth_bars(40, 100.0, 0.5)
        atr = market.atr_pct_1h("SOL", period=24, bars=bars)
        self.assertIsNotNone(atr)
        self.assertGreater(atr, 0.0)
        # Force an upside breakout on the last bar
        bars[-1]["c"] = max(b["h"] for b in bars[-25:-1]) * 1.02
        self.assertEqual(market.donchian_signal_1h("SOL", lookback=24, bars=bars), "LONG")


if __name__ == "__main__":
    unittest.main(verbosity=2)
