"""Evidence-backed comparison & matched random controls for Macro ETF strategies.

Runs 1x / 2x / 4x cost multipliers, parameter-plateau checks, and seeded
Monte Carlo random controls across the pre-holdout window without auto-promoting.
"""
import hashlib
import json
import math
from pathlib import Path
from typing import Dict
import numpy as np
import pandas as pd

from research.gates import evaluate
from research.macro_strategy import (
    MACRO_UNIVERSE,
    MACRO_DM_RISK_POOL,
    PAA_RISK_POOL,
    build_monthly_schedule,
    core_blend_weights,
    m2_macro_dm_weights,
    paa_macro_weights,
)
from research.portfolio_sim import PortfolioCosts, align_validated_frames, simulate_portfolio


def _download_macro_frames(start: str = "2014-01-01", end: str = "2025-12-31") -> Dict[str, pd.DataFrame]:
    """Download aligned adjusted daily OHLCV via yfinance using SPY as calendar reference."""
    import yfinance as yf
    from datetime import date, timedelta

    end_plus = (date.fromisoformat(end) + timedelta(days=1)).isoformat()
    raw = {}
    for sym in MACRO_UNIVERSE:
        df = yf.Ticker(sym).history(start=start, end=end_plus, interval="1d", auto_adjust=True)
        if df is None or df.empty:
            raise ValueError(f"{sym}: empty history")
        idx = pd.to_datetime(df.index, utc=True)
        df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
        df.index = idx.normalize()
        raw[sym] = df.dropna()

    common = raw["SPY"].index
    for df in raw.values():
        common = common.intersection(df.index)
    common = common.sort_values()
    return {sym: df.loc[common].copy() for sym, df in raw.items()}


def matched_random_sharpes(
    frames: Dict[str, pd.DataFrame],
    candidate_weights: pd.DataFrame,
    risk_pool: tuple[str, ...],
    pick_k: int,
    trials: int = 100,
    costs: PortfolioCosts | None = None,
    seed: int = 77,
    timed_exposure: bool = True,
) -> dict:
    """Compare candidate Sharpe vs seeded matched-exposure random ETF selection."""
    costs = costs or PortfolioCosts()
    symbols = align_validated_frames(frames)
    dates = candidate_weights.index
    months = pd.Series(dates.month, index=dates)
    rebal_mask = (months != months.shift(-1)).values
    exp_series = candidate_weights[list(risk_pool)].sum(axis=1).values
    const_cap = float(exp_series.mean())

    cand_res = simulate_portfolio(frames, candidate_weights, costs=costs)
    cand_sharpe = cand_res["metrics"]["sharpe"]
    rng = np.random.default_rng(seed)
    sym_idx = {s: i for i, s in enumerate(symbols)}
    pool_idx = [sym_idx[p] for p in risk_pool]
    shy_i = sym_idx["SHY"]

    trial_sharpes = []
    for _ in range(trials):
        rw = np.zeros((len(dates), len(symbols)), dtype=float)
        cur = np.zeros(len(symbols), dtype=float)
        cur[shy_i] = 1.0
        for t in range(len(dates)):
            if rebal_mask[t]:
                cap = float(exp_series[t]) if timed_exposure else const_cap
                nw = np.zeros(len(symbols), dtype=float)
                if cap > 0:
                    picks = rng.choice(pool_idx, size=min(pick_k, len(pool_idx)), replace=False)
                    for p in picks:
                        nw[p] = cap / len(picks)
                nw[shy_i] = max(0.0, 1.0 - cap)
                cur = nw
            rw[t] = cur
        res = simulate_portfolio(frames, pd.DataFrame(rw, index=dates, columns=symbols), costs=costs)
        trial_sharpes.append(res["metrics"]["sharpe"])

    arr = np.asarray(trial_sharpes, dtype=float)
    beats = int(np.sum(cand_sharpe > arr))
    return {
        "candidate_sharpe": cand_sharpe,
        "random_median_sharpe": round(float(np.median(arr)), 2),
        "beats_count": beats,
        "trials": trials,
        "beat_fraction": round(beats / max(trials, 1), 3),
        "timed_exposure": timed_exposure,
    }


def run_macro_evaluation(
    frames: Dict[str, pd.DataFrame],
    eval_start: str = "2015-01-01",
    eval_end: str = "2025-12-31",
    holdout_start: str = "2026-12-15",
    trials: int = 100,
    base_costs: PortfolioCosts | None = None,
) -> dict:
    """Evaluate Macro candidates & plateau checks across 1x/2x/4x costs and controls."""
    if eval_end >= holdout_start:
        raise ValueError("Reserved prospective holdout cannot be accessed in research comparison")
    align_validated_frames(frames)
    base_costs = base_costs or PortfolioCosts(spread_bps=2.0, slippage_bps=3.0, fee_per_share=0.005)

    all_dates = frames[next(iter(frames))].index
    eval_mask = (all_dates >= pd.Timestamp(eval_start, tz=all_dates.tz)) & (
        all_dates <= pd.Timestamp(eval_end, tz=all_dates.tz)
    )
    val_mask = (all_dates >= pd.Timestamp("2023-01-01", tz=all_dates.tz)) & (
        all_dates <= pd.Timestamp(eval_end, tz=all_dates.tz)
    )
    eval_frames = {s: df.loc[eval_mask].copy() for s, df in frames.items()}
    val_frames = {s: df.loc[val_mask].copy() for s, df in frames.items()}

    # Build schedules on full history (including 2014 warmup), then slice cleanly without lookahead
    specs = {
        "passive_spy": pd.DataFrame({"SPY": 1.0}, index=all_dates).reindex(columns=sorted(frames), fill_value=0.0),
        "m2_macro_dm": build_monthly_schedule(frames, lambda c: m2_macro_dm_weights(c, trend_sma=150)),
        "paa_macro_6": build_monthly_schedule(frames, lambda c: paa_macro_weights(c, sma_days=126, vol_cap=0.14)),
        "core_blend_50_50": build_monthly_schedule(frames, lambda c: core_blend_weights(c)),
        "plateau_m2_sma126": build_monthly_schedule(frames, lambda c: m2_macro_dm_weights(c, trend_sma=126)),
        "plateau_m2_sma200": build_monthly_schedule(frames, lambda c: m2_macro_dm_weights(c, trend_sma=200)),
        "plateau_paa_sma160": build_monthly_schedule(frames, lambda c: paa_macro_weights(c, sma_days=160, vol_cap=0.14)),
    }

    runs = []
    for name, full_w in specs.items():
        for mult in (1, 2, 4):
            c = PortfolioCosts(base_costs.spread_bps * mult, base_costs.slippage_bps * mult, base_costs.fee_per_share * mult)
            res_all = simulate_portfolio(eval_frames, full_w.loc[eval_mask], costs=c)["metrics"]
            res_val = simulate_portfolio(val_frames, full_w.loc[val_mask], costs=c)["metrics"]
            runs.append({
                "candidate": name,
                "cost_multiplier": mult,
                "full_period": res_all,
                "validation_2023_plus": res_val,
            })

    controls = {
        "core_blend_vs_timed_random": matched_random_sharpes(
            eval_frames, specs["core_blend_50_50"].loc[eval_mask],
            MACRO_DM_RISK_POOL, pick_k=2, trials=trials, costs=base_costs, timed_exposure=True,
        ),
        "core_blend_vs_unconditional_random": matched_random_sharpes(
            eval_frames, specs["core_blend_50_50"].loc[eval_mask],
            MACRO_DM_RISK_POOL, pick_k=2, trials=trials, costs=base_costs, timed_exposure=False,
        ),
        "paa_vs_timed_random": matched_random_sharpes(
            eval_frames, specs["paa_macro_6"].loc[eval_mask],
            PAA_RISK_POOL, pick_k=3, trials=trials, costs=base_costs, timed_exposure=True,
        ),
    }

    core_1x = next(r for r in runs if r["candidate"] == "core_blend_50_50" and r["cost_multiplier"] == 1)
    core_4x = next(r for r in runs if r["candidate"] == "core_blend_50_50" and r["cost_multiplier"] == 4)
    evidence = {
        "live_replay_parity": None,
        "positive_net_validation": bool(core_1x["validation_2023_plus"]["net_pnl"] > 0),
        "positive_net_stressed_costs": bool(core_4x["validation_2023_plus"]["net_pnl"] > 0 and core_4x["full_period"]["net_pnl"] > 0),
        "complete_prospective_holdout": None,
        "acceptable_drawdown": bool(core_1x["full_period"]["max_drawdown_pct"] >= -18.0),
        "independent_review": None,
    }
    return {
        "status": "RESEARCH_CANDIDATE_EVALUATED",
        "period": [eval_start, eval_end],
        "runs": runs,
        "random_controls": controls,
        "gates": evaluate(evidence, cannot_promote_before="2027-06-15"),
        "automatic_promotion": False,
    }
