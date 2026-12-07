#!/usr/bin/env python3
"""Unit tests for chart-timemachine analyze_setup.py (offline, deterministic)."""

import datetime as dt
import math
import os
import sys
import unittest

sys.path.insert(
    0,
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"),
)

import analyze_setup as tm  # noqa: E402


def make_synthetic_bars(n=1200, start_price=100.0, drift=0.0002, step_sec=300):
    """Build deterministic 5-minute OHLCV bars for offline testing."""
    import random

    rng = random.Random(42)
    bars = []
    price = start_price
    t0 = int(dt.datetime(2026, 10, 1, 0, 0, tzinfo=dt.timezone.utc).timestamp())
    for i in range(n):
        ret = drift + rng.gauss(0, 0.003)
        o = price
        c = max(1.0, o * (1.0 + ret))
        wiggle_up = abs(rng.gauss(0, 0.002))
        wiggle_dn = abs(rng.gauss(0, 0.002))
        h = max(o, c) * (1.0 + wiggle_up)
        l = min(o, c) * (1.0 - wiggle_dn)
        v = 1000.0 + rng.random() * 500.0
        bars.append(
            {
                "ts": t0 + i * step_sec,
                "open": round(o, 4),
                "high": round(h, 4),
                "low": round(l, 4),
                "close": round(c, 4),
                "volume": round(v, 2),
            }
        )
        price = c
    return bars


class TestSymbolNormalization(unittest.TestCase):
    def test_crypto_pairs(self):
        self.assertEqual(tm.resolve_market_symbol("BTC/USDT", "auto"), ("crypto", "BTC-USDT"))
        self.assertEqual(tm.resolve_market_symbol("ethusdt", "auto"), ("crypto", "ETH-USDT"))
        self.assertEqual(tm.resolve_market_symbol("SOL-USDT", "auto"), ("crypto", "SOL-USDT"))

    def test_tw_and_us_stocks(self):
        self.assertEqual(tm.resolve_market_symbol("2330", "auto"), ("yahoo", "2330.TW"))
        self.assertEqual(tm.resolve_market_symbol("2330.TW", "auto"), ("yahoo", "2330.TW"))
        self.assertEqual(tm.resolve_market_symbol("TSLA", "auto"), ("yahoo", "TSLA"))
        self.assertEqual(tm.resolve_market_symbol("NQ=F", "auto"), ("yahoo", "NQ=F"))


class TestPlanValidationAndAutoLevels(unittest.TestCase):
    def test_invalid_long_and_short_rejected(self):
        with self.assertRaises(ValueError):
            tm.validate_plan("long", entry=100.0, stop=101.0, target=105.0)
        with self.assertRaises(ValueError):
            tm.validate_plan("long", entry=100.0, stop=98.0, target=99.0)
        with self.assertRaises(ValueError):
            tm.validate_plan("short", entry=100.0, stop=99.0, target=95.0)
        with self.assertRaises(ValueError):
            tm.validate_plan("short", entry=100.0, stop=102.0, target=101.0)

    def test_auto_levels_long_and_short(self):
        bars = make_synthetic_bars(400)
        ctx = tm.compute_indicators(bars)
        p_long = tm.build_or_complete_plan(ctx, side="long", entry=None, stop=None, target=None)
        self.assertLess(p_long["stop"], p_long["entry"])
        self.assertGreater(p_long["target"], p_long["entry"])

        p_short = tm.build_or_complete_plan(ctx, side="short", entry=None, stop=None, target=None)
        self.assertGreater(p_short["stop"], p_short["entry"])
        self.assertLess(p_short["target"], p_short["entry"])


class TestMonteCarloAndBacktest(unittest.TestCase):
    def test_conservative_ambiguous_bar_counts_as_stop(self):
        # Single ratio bar with huge high AND huge low that hits both SL and TP:
        # must ALWAYS count as stop_first for both long and short!
        ambiguous_ratio = (1.0, 1.10, 0.90, 1.0)
        outcome_l, r_l, _ = tm.simulate_single_path(
            [ambiguous_ratio], side="long", entry=100.0, stop=95.0, target=105.0
        )
        self.assertEqual(outcome_l, "stop")
        self.assertAlmostEqual(r_l, -1.0)

        outcome_s, r_s, _ = tm.simulate_single_path(
            [ambiguous_ratio], side="short", entry=100.0, stop=105.0, target=95.0
        )
        self.assertEqual(outcome_s, "stop")
        self.assertAlmostEqual(r_s, -1.0)

    def test_reproducibility_and_probability_sum_long_and_short(self):
        bars = make_synthetic_bars(1200, drift=0.0001)
        last_c = bars[-1]["close"]

        mc1 = tm.run_monte_carlo(
            bars,
            side="long",
            entry=last_c,
            stop=round(last_c * 0.985, 4),
            target=round(last_c * 1.03, 4),
            horizon_bars=36,
            replays=2000,
            seed=19,
        )
        mc2 = tm.run_monte_carlo(
            bars,
            side="long",
            entry=last_c,
            stop=round(last_c * 0.985, 4),
            target=round(last_c * 1.03, 4),
            horizon_bars=36,
            replays=2000,
            seed=19,
        )
        self.assertEqual(mc1["target_first_pct"], mc2["target_first_pct"])
        self.assertEqual(mc1["stop_first_pct"], mc2["stop_first_pct"])
        self.assertAlmostEqual(
            mc1["target_first_pct"] + mc1["stop_first_pct"] + mc1["neither_pct"],
            100.0,
            places=1,
        )
        self.assertTrue(math.isclose(mc1["breakeven_winrate_pct"], 100.0 / 3.0, rel_tol=1e-2))

        mc_short = tm.run_monte_carlo(
            bars,
            side="short",
            entry=last_c,
            stop=round(last_c * 1.015, 4),
            target=round(last_c * 0.97, 4),
            horizon_bars=36,
            replays=2000,
            seed=19,
        )
        self.assertAlmostEqual(
            mc_short["target_first_pct"] + mc_short["stop_first_pct"] + mc_short["neither_pct"],
            100.0,
            places=1,
        )

    def test_historical_backtest_and_optimizer(self):
        bars = make_synthetic_bars(1200, drift=0.00015)
        ctx = tm.compute_indicators(bars)
        last_c = bars[-1]["close"]
        hist = tm.run_historical_setup_backtest(
            bars,
            ctx,
            side="long",
            entry=last_c,
            stop=round(last_c * 0.99, 4),
            target=round(last_c * 1.02, 4),
            horizon_bars=24,
        )
        self.assertIn("fires", hist)
        self.assertEqual(hist["fires"], hist["tp_hits"] + hist["sl_hits"] + hist["neither"])

        grid = tm.optimize_sl_tp_grid(
            bars,
            side="long",
            entry=last_c,
            base_stop=round(last_c * 0.99, 4),
            horizon_bars=24,
            replays=500,
            seed=19,
        )
        self.assertGreaterEqual(len(grid), 6)
        # Sorted descending by expected_r
        self.assertGreaterEqual(grid[0]["expected_r"], grid[-1]["expected_r"])


if __name__ == "__main__":
    unittest.main()
