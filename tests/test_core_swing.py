import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import numpy as np
import pandas as pd

import config
from analytics.decision_trace import record_swing_decision, replay_tick
from broker.alpaca import AlpacaPaperBroker
from main import _minutes_since_open, _trading_days_between
from strategy.macro_core import (
    MACRO_UNIVERSE,
    compute_core_targets,
    plan_rebalance_orders,
    should_rebalance_macro,
)
from strategy.swing_daily import check_swing_position_exit, evaluate_daily_swing


def _make_daily_frames(end_date: str = "2026-12-11", n_days: int = 320, bullish: bool = True) -> dict:
    dates = pd.bdate_range(end=end_date, periods=n_days, tz="America/New_York")
    rng = np.random.default_rng(42)
    frames = {}
    for sym in MACRO_UNIVERSE:
        drift = 0.0008 if (bullish and sym in ("SPY", "QQQ", "GLD")) else (-0.0005 if sym == "TLT" else 0.0002)
        rets = drift + rng.normal(0.0, 0.006 if sym != "SHY" else 0.0003, size=n_days)
        close = 100.0 * np.exp(np.cumsum(rets))
        frames[sym] = pd.DataFrame(
            {"Open": close * 0.999, "High": close * 1.005, "Low": close * 0.995, "Close": close, "Volume": 10000.0},
            index=dates,
        )
    return frames


class CoreAndSwingTests(unittest.TestCase):
    def test_macro_core_anchors_prior_completed_month_and_blocks_stale(self):
        frames = _make_daily_frames(end_date="2026-12-11", n_days=320)
        res = compute_core_targets(frames, completed_session="2026-12-11")
        self.assertEqual(res["status"], "READY")
        self.assertEqual(res["signal_month"], "2026-11")
        self.assertAlmostEqual(sum(res["target_weights"].values()), 1.0, places=4)

        # Future-session forming candle after 2026-12-11 must not alter 2026-11 targets
        frames_forming = {k: v.copy() for k, v in frames.items()}
        extra_dt = pd.Timestamp("2026-12-14", tz="America/New_York")
        for sym in frames_forming:
            row = frames_forming[sym].iloc[-1:].copy()
            row.index = pd.DatetimeIndex([extra_dt])
            row["Close"] = row["Close"] * 0.5
            frames_forming[sym] = pd.concat([frames_forming[sym], row])
        res2 = compute_core_targets(frames_forming, completed_session="2026-12-11")
        self.assertEqual(res["target_weights"], res2["target_weights"])

        # Stale data fails closed
        stale = compute_core_targets(frames, completed_session="2026-12-14")
        self.assertTrue(stale["status"].startswith("STALE_"))
        self.assertEqual(stale["target_weights"], {})

    def test_plan_rebalance_orders_sells_first_and_respects_drift_and_restart(self):
        orders = plan_rebalance_orders(
            target_weights={"QQQ": 0.50, "SHY": 0.50},
            sleeve_budget_dollars=70000.0,
            total_equity=100000.0,
            positions={
                "SPY": {"shares": 50, "current_price": 500.0},
                "QQQ": {"shares": 65, "current_price": 500.0},
            },
            latest_prices={"SPY": 500.0, "QQQ": 500.0, "SHY": 80.0},
            pending_symbols={"TLT"},
            min_rebalance_dollars=500.0,
            drift_pct=0.025,
        )
        # SPY must be sold (dropped to 0), QQQ drift is only $2,500 (at boundary < tol or >=? 65*500=32500 vs 35000=2500 -> exact tol)
        self.assertEqual(orders[0]["symbol"], "SPY")
        self.assertEqual(orders[0]["side"], "SELL")
        self.assertEqual(orders[-1]["symbol"], "SHY")
        self.assertEqual(orders[-1]["side"], "BUY")

        # Disk wipe restart when already aligned within 5% avoids spurious rebalance
        rebal, _ = should_rebalance_macro(
            "2026-11", {}, [{"delta_dollars": 1200.0, "reason": "trim"}],
            total_equity=100000.0, macro_exposure=68000.0, sleeve_budget_dollars=70000.0,
        )
        self.assertFalse(rebal)
        # Initial rollout (macro_exposure == 0) must align immediately
        rebal_init, _ = should_rebalance_macro(
            "2026-11", {}, orders, total_equity=100000.0, macro_exposure=0.0, sleeve_budget_dollars=70000.0,
        )
        self.assertTrue(rebal_init)

    def test_daily_swing_evaluation_and_exits(self):
        dates = pd.bdate_range(end="2026-12-11", periods=70, tz="America/New_York")
        close = np.linspace(100.0, 140.0, 70)
        df = pd.DataFrame(
            {"Open": close - 0.5, "High": close + 1.0, "Low": close - 1.0, "Close": close, "Volume": 10000.0},
            index=dates,
        )
        bull_res = evaluate_daily_swing(df, "2026-12-11", market_regime_bullish=True)
        self.assertTrue(bull_res["eligible"])
        self.assertEqual(bull_res["status"], "READY")
        self.assertGreater(bull_res["atr"], 0.0)

        bear_res = evaluate_daily_swing(df, "2026-12-11", market_regime_bullish=False)
        self.assertFalse(bear_res["eligible"])
        self.assertIn("BEAR", bear_res["reason"].upper())

        unk_res = evaluate_daily_swing(df, "2026-12-11", market_regime_bullish=None)
        self.assertFalse(unk_res["eligible"])

        self.assertTrue(check_swing_position_exit(False, 2)[0])
        self.assertTrue(check_swing_position_exit(True, 15, max_hold_trading_days=15)[0])
        self.assertFalse(check_swing_position_exit(True, 5, max_hold_trading_days=15)[0])

    def test_real_broker_trailing_stop_replacement_reconstructs_after_restart(self):
        b = object.__new__(AlpacaPaperBroker)
        b.ticker = "NVDA"
        b._trailing_state = {}
        b._atr_cache = {"NVDA": 4.0}
        b.client = Mock()
        stop_order = SimpleNamespace(
            id="stop-order-123",
            side="sell",
            order_type="stop",
            stop_price=92.0,
        )
        b.client.get_orders.return_value = [stop_order]
        b.client.replace_order_by_id.return_value = SimpleNamespace(id="stop-order-124")

        # Price below activation (+1*ATR=104) must NOT replace broker order
        self.assertIsNone(b._update_trailing_stop("NVDA", 102.0, entry_price=100.0))
        b.client.replace_order_by_id.assert_not_called()

        # Price at 108 (+2*ATR) triggers real replace_order_by_id -> new stop = 108 - 2*4 = 100.0
        old_bracket = dict(config.BRACKET)
        try:
            config.BRACKET["trailing_activation_atr"] = 1.0
            config.BRACKET["trailing_stop_atr_mult"] = 2.0
            res = b._update_trailing_stop("NVDA", 108.0, entry_price=100.0)
        finally:
            config.BRACKET.update(old_bracket)

        self.assertEqual(res, {"order_id": "stop-order-124", "old_stop": 92.0, "new_stop": 100.0})
        b.client.replace_order_by_id.assert_called_once()
        req = b.client.replace_order_by_id.call_args.args[1]
        self.assertEqual(req.stop_price, 100.0)

    def test_schema3_swing_decision_replay_matches_and_detects_tamper(self):
        dates = pd.bdate_range(end="2026-12-11", periods=70, tz="America/New_York")
        close = np.linspace(100.0, 140.0, 70)
        df = pd.DataFrame(
            {"Open": close - 0.5, "High": close + 1.0, "Low": close - 1.0, "Close": close, "Volume": 10000.0},
            index=dates,
        )
        dec = evaluate_daily_swing(df, "2026-12-11", market_regime_bullish=True)
        bundle = record_swing_decision("NVDA", df, "2026-12-11", True, dec)
        self.assertEqual(replay_tick(bundle)["status"], "MATCH")

        tampered = dict(bundle)
        tampered["market_regime_bullish"] = False
        self.assertEqual(replay_tick(tampered)["status"], "MISMATCH")

    def test_trading_days_and_open_grace_helpers(self):
        cal = [
            {"open": pd.Timestamp("2026-12-09 09:30", tz="America/New_York")},
            {"open": pd.Timestamp("2026-12-10 09:30", tz="America/New_York")},
            {"open": pd.Timestamp("2026-12-11 09:30", tz="America/New_York")},
            {"open": pd.Timestamp("2026-12-14 09:30", tz="America/New_York")},
        ]
        self.assertEqual(_trading_days_between(cal, "2026-12-10T15:00:00Z", "2026-12-14"), 2)
        mins = _minutes_since_open(cal, datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc))
        self.assertAlmostEqual(mins, 30.0, places=1)
