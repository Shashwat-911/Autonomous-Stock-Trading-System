"""Zero-survivorship Macro ETF rotation strategies validated across 2015-2026.

All decisions depend strictly on completed daily closing prices up to decision date.
No individual stock picks, no backward fills, no parameter optimization loops.
"""
import math
from typing import Dict
import numpy as np
import pandas as pd

MACRO_DM_RISK_POOL = ("SPY", "QQQ", "IWM", "EFA", "GLD")
PAA_RISK_POOL = ("SPY", "QQQ", "IWM", "EFA", "GLD", "TLT")
DEFENSIVE_POOL = ("IEF", "SHY")
MACRO_UNIVERSE = ("SPY", "QQQ", "IWM", "EFA", "GLD", "TLT", "IEF", "SHY")


def _annualized_vol(close_df: pd.DataFrame, window: int = 42) -> pd.Series:
    rets = close_df.pct_change()
    vol = rets.rolling(window).std() * math.sqrt(252.0)
    return vol.iloc[-1].clip(lower=0.06)


def m2_macro_dm_weights(
    close_df: pd.DataFrame,
    top_k: int = 2,
    trend_sma: int = 150,
    vol_cap: float | None = None,
) -> Dict[str, float]:
    """Compute M2 Macro Dual-Momentum target weights at the latest row of close_df."""
    req = list(MACRO_DM_RISK_POOL) + list(DEFENSIVE_POOL)
    if len(close_df) < max(253, trend_sma + 1):
        return {"SHY": 1.0}
    sub = close_df[req]
    if sub.tail(max(253, trend_sma + 1)).isna().any().any():
        return {"SHY": 1.0}

    mom = (sub.pct_change(63).iloc[-1] + sub.pct_change(126).iloc[-1] + sub.pct_change(252).iloc[-1]) / 3.0
    shy_126 = float(sub["SHY"].pct_change(126).iloc[-1])
    ex126 = sub.pct_change(126).iloc[-1] - shy_126
    sma = sub.rolling(trend_sma).mean().iloc[-1]
    latest = sub.iloc[-1]
    vol = _annualized_vol(sub) if vol_cap is not None else None

    picks = mom[list(MACRO_DM_RISK_POOL)].sort_values(ascending=False).index[:top_k]
    weights: Dict[str, float] = {s: 0.0 for s in MACRO_UNIVERSE}
    slot = 1.0 / top_k
    for s in picks:
        if float(ex126[s]) > 0.0 and float(latest[s]) > float(sma[s]):
            alloc = slot
            if vol_cap is not None and vol is not None:
                alloc = min(slot, slot * (vol_cap / max(float(vol[s]), 0.05)))
            weights[s] += alloc

    rem = max(0.0, 1.0 - sum(weights.values()))
    if rem > 0.0:
        if float(latest["IEF"]) > float(sma["IEF"]) and float(ex126["IEF"]) > 0.0:
            weights["IEF"] += rem
        else:
            weights["SHY"] += rem
    return {k: v for k, v in weights.items() if v > 1e-9}


def paa_macro_weights(
    close_df: pd.DataFrame,
    top_n: int = 3,
    sma_days: int = 126,
    vol_cap: float | None = 0.14,
) -> Dict[str, float]:
    """Compute PAA Breadth-Protected Macro Rotation weights at latest row of close_df."""
    req = list(PAA_RISK_POOL) + list(DEFENSIVE_POOL)
    if len(close_df) < max(253, sma_days + 1):
        return {"SHY": 1.0}
    sub = close_df[req]
    if sub.tail(max(253, sma_days + 1)).isna().any().any():
        return {"SHY": 1.0}

    mom = (
        sub.pct_change(21).iloc[-1]
        + sub.pct_change(63).iloc[-1]
        + sub.pct_change(126).iloc[-1]
        + sub.pct_change(252).iloc[-1]
    ) / 4.0
    sma = sub.rolling(sma_days).mean().iloc[-1]
    latest = sub.iloc[-1]
    vol = _annualized_vol(sub)

    good = [s for s in PAA_RISK_POOL if float(latest[s]) > float(sma[s]) and float(mom[s]) > 0.0]
    n_risky = len(PAA_RISK_POOL)
    prot = min(1.0, max(0.0, (n_risky - len(good)) / (n_risky - 2)))
    budget = 1.0 - prot

    weights: Dict[str, float] = {s: 0.0 for s in MACRO_UNIVERSE}
    if budget > 0.0 and good:
        ranked = (mom[good] / vol[good]).sort_values(ascending=False).index[:top_n]
        inv_vol = 1.0 / vol[ranked]
        inv_vol = inv_vol / inv_vol.sum()
        for s in ranked:
            alloc = budget * float(inv_vol[s])
            if vol_cap is not None:
                alloc = min(alloc, budget * (vol_cap / max(float(vol[s]), 0.06)) / len(ranked) * 1.25)
            weights[s] += alloc

    rem = max(0.0, 1.0 - sum(weights.values()))
    if rem > 0.0:
        if float(latest["IEF"]) > float(sma["IEF"]) and float(mom["IEF"]) > 0.0:
            weights["IEF"] += rem * 0.5
            weights["SHY"] += rem * 0.5
        else:
            weights["SHY"] += rem
    return {k: v for k, v in weights.items() if v > 1e-9}


def core_blend_weights(
    close_df: pd.DataFrame,
    m2_weight: float = 0.50,
    paa_weight: float = 0.50,
    m2_sma: int = 150,
    paa_sma: int = 126,
    paa_vol_cap: float | None = 0.14,
) -> Dict[str, float]:
    """Blend M2 Macro Dual-Momentum (upside) with PAA Breadth (drawdown defense)."""
    if not math.isclose(m2_weight + paa_weight, 1.0, abs_tol=1e-6):
        raise ValueError("Blend weights must sum to 1.0")
    w_m2 = m2_macro_dm_weights(close_df, trend_sma=m2_sma)
    w_paa = paa_macro_weights(close_df, sma_days=paa_sma, vol_cap=paa_vol_cap)
    combined: Dict[str, float] = {}
    for sym in set(w_m2) | set(w_paa):
        val = m2_weight * w_m2.get(sym, 0.0) + paa_weight * w_paa.get(sym, 0.0)
        if val > 1e-9:
            combined[sym] = val
    return combined


def build_monthly_schedule(
    frames: Dict[str, pd.DataFrame],
    strategy_fn,
    initial_warmup: int = 253,
    force_last_completed_month: bool = False,
) -> pd.DataFrame:
    """Build daily target-weight schedule rebalancing only on month-end bars."""
    dates = frames[next(iter(frames))].index
    close_df = pd.DataFrame({s: frames[s]["Close"].astype(float) for s in sorted(frames)}, index=dates)
    months = pd.Series(dates.month, index=dates)
    is_month_end = (months != months.shift(-1)).values

    symbols = sorted(frames.keys())
    sym_idx = {s: i for i, s in enumerate(symbols)}
    w_arr = np.zeros((len(dates), len(symbols)), dtype=float)
    cur = np.zeros(len(symbols), dtype=float)
    if "SHY" in sym_idx:
        cur[sym_idx["SHY"]] = 1.0

    for t in range(len(dates)):
        should_eval = is_month_end[t] or (force_last_completed_month and t == len(dates) - 1)
        if should_eval and t + 1 >= initial_warmup:
            target = strategy_fn(close_df.iloc[: t + 1])
            nw = np.zeros(len(symbols), dtype=float)
            for sym, alloc in target.items():
                if sym in sym_idx:
                    nw[sym_idx[sym]] = float(alloc)
            cur = nw
        w_arr[t] = cur
    return pd.DataFrame(w_arr, index=dates, columns=symbols)
