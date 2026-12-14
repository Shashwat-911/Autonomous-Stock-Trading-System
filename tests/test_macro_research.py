import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
import numpy as np
import pandas as pd

from research.macro_controls import matched_random_sharpes, run_macro_evaluation
from research.macro_shadow import MissedMacroShadowSessionError, advance_macro_shadow
from research.macro_strategy import MACRO_UNIVERSE, build_monthly_schedule, core_blend_weights, m2_macro_dm_weights, paa_macro_weights
from research.portfolio_sim import PortfolioCosts, simulate_portfolio


def _make_synthetic_macro_frames(n_days: int = 360, start: str = "2020-01-02") -> dict:
    dates = pd.bdate_range(start=start, periods=n_days, tz="UTC")
    rng = np.random.default_rng(123)
    frames = {}
    slopes = {"SPY": 0.0005, "QQQ": 0.0007, "IWM": 0.0003, "EFA": 0.0002, "GLD": 0.0004, "TLT": -0.0001, "IEF": 0.00005, "SHY": 0.0001}
    for sym in MACRO_UNIVERSE:
        rets = slopes[sym] + rng.normal(0.0, 0.008 if sym != "SHY" else 0.0005, size=n_days)
        close = 100.0 * np.exp(np.cumsum(rets))
        open_p = np.roll(close, 1)
        open_p[0] = 100.0
        high = np.maximum(open_p, close) * 1.005
        low = np.minimum(open_p, close) * 0.995
        frames[sym] = pd.DataFrame(
            {"Open": open_p, "High": high, "Low": low, "Close": close, "Volume": np.full(n_days, 10000.0)},
            index=dates,
        )
    return frames


class MacroResearchTests(unittest.TestCase):
    def test_portfolio_sim_executes_next_open_with_no_last_bar_fill(self):
        dates = pd.bdate_range("2025-01-02", periods=3, tz="UTC")
        df = pd.DataFrame(
            {"Open": [100.0, 120.0, 130.0], "High": [105.0, 125.0, 135.0],
             "Low": [98.0, 118.0, 128.0], "Close": [102.0, 122.0, 132.0], "Volume": [1000, 1000, 1000]},
            index=dates,
        )
        w = pd.DataFrame({"SPY": [1.0, 1.0, 0.0]}, index=dates)
        res = simulate_portfolio({"SPY": df}, w, initial=10000.0, costs=PortfolioCosts(0.0, 0.0, 0.0))
        self.assertEqual(len(res["fills"]), 1)
        self.assertEqual(res["fills"][0]["price"], 120.0)
        self.assertAlmostEqual(res["metrics"]["final_equity"], 10000.0 * (132.0 / 120.0), places=1)

    def test_core_blend_weights_sum_to_one_and_fail_defensive_on_short_history(self):
        frames = _make_synthetic_macro_frames(n_days=100)
        close_df = pd.DataFrame({s: frames[s]["Close"] for s in MACRO_UNIVERSE})
        self.assertEqual(m2_macro_dm_weights(close_df), {"SHY": 1.0})
        self.assertEqual(paa_macro_weights(close_df), {"SHY": 1.0})

        long_frames = _make_synthetic_macro_frames(n_days=320)
        long_close = pd.DataFrame({s: long_frames[s]["Close"] for s in MACRO_UNIVERSE})
        w = core_blend_weights(long_close)
        self.assertAlmostEqual(sum(w.values()), 1.0, places=5)
        self.assertTrue(all(v >= 0.0 for v in w.values()))

    def test_macro_evaluation_refuses_holdout_overlap_and_tracks_costs(self):
        frames = _make_synthetic_macro_frames(n_days=3400, start="2014-01-02")
        with self.assertRaises(ValueError):
            run_macro_evaluation(frames, eval_start="2015-01-01", eval_end="2026-12-20", holdout_start="2026-12-15", trials=3)

        report = run_macro_evaluation(frames, eval_start="2015-01-01", eval_end="2025-12-31", holdout_start="2026-12-15", trials=4)
        self.assertFalse(report["automatic_promotion"])
        self.assertEqual(report["gates"]["checks"]["complete_prospective_holdout"], "UNKNOWN")
        c1 = next(r for r in report["runs"] if r["candidate"] == "core_blend_50_50" and r["cost_multiplier"] == 1)
        c4 = next(r for r in report["runs"] if r["candidate"] == "core_blend_50_50" and r["cost_multiplier"] == 4)
        self.assertGreaterEqual(c1["full_period"]["final_equity"], c4["full_period"]["final_equity"])

    def test_macro_shadow_waits_and_first_day_has_no_same_day_fills(self):
        dates = pd.bdate_range(end="2026-12-15", periods=280, tz="America/New_York")
        cal = [{"date": d.date().isoformat(), "close": "16:00"} for d in dates]
        rng = np.random.default_rng(7)
        with tempfile.TemporaryDirectory() as folder, \
             patch("research.macro_shadow.PaperReader") as reader, \
             patch("research.macro_shadow.yf.Ticker") as ticker:
            def hist_for(*_a, **_kw):
                close = 100.0 + np.cumsum(rng.normal(0.05, 0.5, len(dates)))
                return pd.DataFrame(
                    {"Open": close - 0.1, "High": close + 0.5, "Low": close - 0.5, "Close": close, "Volume": 10000.0},
                    index=dates,
                )
            ticker.return_value.history.side_effect = hist_for
            reader.return_value.get.return_value = cal[:-1]
            advance_macro_shadow(folder, now=datetime(2026, 12, 14, 23, 0, tzinfo=timezone.utc), halt_on_gap=True)
            self.assertEqual(json.loads((Path(folder) / "status.json").read_text())["status"], "WAITING_FOR_START")

            reader.return_value.get.return_value = cal
            now_dec15 = datetime(2026, 12, 15, 23, 0, tzinfo=timezone.utc)
            self.assertTrue(advance_macro_shadow(folder, now=now_dec15, halt_on_gap=True))
            res = json.loads((Path(folder) / "2026-12-15" / "result.json").read_text())
            self.assertEqual(res["equity"], 100000.0)
            self.assertEqual(res["fills"], [])
            self.assertTrue(advance_macro_shadow(folder, now=now_dec15, halt_on_gap=True))

    def test_macro_shadow_halts_on_gap(self):
        with tempfile.TemporaryDirectory() as folder, patch("research.macro_shadow.PaperReader") as reader:
            reader.return_value.get.return_value = [{"date": "2026-12-16", "close": "16:00"}]
            with self.assertRaises(MissedMacroShadowSessionError):
                advance_macro_shadow(folder, now=datetime(2026, 12, 17, 23, 0, tzinfo=timezone.utc), halt_on_gap=True)
            self.assertEqual(json.loads((Path(folder) / "status.json").read_text())["status"], "HALTED_MISSED_SESSION")
            reader.reset_mock()
            self.assertFalse(advance_macro_shadow(folder, now=datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc), halt_on_gap=True))
            reader.assert_not_called()
