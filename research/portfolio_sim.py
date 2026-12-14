"""Multi-asset portfolio next-open simulator with realistic transaction costs.

Shares cash across all symbols in a portfolio, marks daily equity at Close,
executes weight rebalances at next bar's Open (zero lookahead), and reports
CAGR, Sharpe, Sortino, Max Drawdown, Calmar, and annual turnover.
"""
from dataclasses import dataclass
import math
from typing import Dict
import numpy as np
import pandas as pd

from research.simulator import validate_bars


@dataclass(frozen=True)
class PortfolioCosts:
    spread_bps: float = 2.0
    slippage_bps: float = 3.0
    fee_per_share: float = 0.005

    def __post_init__(self):
        if any(not math.isfinite(v) or v < 0 for v in vars(self).values()):
            raise ValueError("PortfolioCosts must be finite and nonnegative")

    def execution_price(self, raw_price: float, buy: bool) -> float:
        impact = (self.spread_bps / 2.0 + self.slippage_bps) / 10000.0
        return raw_price * (1.0 + impact if buy else 1.0 - impact)


def align_validated_frames(frames: Dict[str, pd.DataFrame]) -> list[str]:
    """Validate OHLCV integrity and verify identical timezone-aware calendars."""
    if not frames:
        raise ValueError("At least one symbol frame is required")
    symbols = sorted(frames.keys())
    reference = None
    for sym in symbols:
        df = frames[sym]
        validate_bars(df)
        if reference is None:
            reference = df.index
        elif not df.index.equals(reference):
            raise ValueError(f"{sym}: unaligned bar index; explicit calendar alignment required")
    return symbols


def portfolio_metrics(equity: pd.Series, total_turnover: float) -> dict:
    """Compute portfolio return, risk-adjusted ratios, and calendar-year PnL."""
    clean = equity.astype(float)
    rets = clean.pct_change().dropna()
    n_days = max(len(clean) - 1, 1)
    years = n_days / 252.0
    cagr = ((clean.iloc[-1] / clean.iloc[0]) ** (1.0 / years) - 1.0) * 100.0 if years > 0 else 0.0
    std = float(rets.std()) if len(rets) > 1 else 0.0
    sharpe = (float(rets.mean()) / std * math.sqrt(252.0)) if std > 0 else 0.0
    down = rets[rets < 0]
    down_std = float(down.std()) if len(down) > 1 else 0.0
    sortino = (float(rets.mean()) / down_std * math.sqrt(252.0)) if down_std > 0 else 0.0
    drawdown = (clean / clean.cummax() - 1.0) * 100.0
    max_dd = float(drawdown.min())
    calmar = (cagr / abs(max_dd)) if max_dd < 0 else 0.0

    yearly = {}
    if isinstance(clean.index, pd.DatetimeIndex):
        for yr in sorted(set(clean.index.year)):
            yr_vals = clean[clean.index.year == yr]
            prior = clean[clean.index.year < yr]
            start_val = float(prior.iloc[-1]) if not prior.empty else float(yr_vals.iloc[0])
            yearly[str(yr)] = round((float(yr_vals.iloc[-1]) / start_val - 1.0) * 100.0, 2)

    return {
        "final_equity": round(float(clean.iloc[-1]), 2),
        "net_pnl": round(float(clean.iloc[-1] - clean.iloc[0]), 2),
        "return_pct": round((float(clean.iloc[-1] / clean.iloc[0]) - 1.0) * 100.0, 2),
        "cagr_pct": round(cagr, 2),
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "calmar": round(calmar, 2),
        "annual_turnover": round(float(total_turnover / years), 2) if years > 0 else 0.0,
        "calendar_year_return_pct": yearly,
    }


def simulate_portfolio(
    frames: Dict[str, pd.DataFrame],
    target_weights: pd.DataFrame,
    initial: float = 100000.0,
    costs: PortfolioCosts | None = None,
    fractional: bool = True,
) -> dict:
    """Execute close-decided target weights at next bar's Open across aligned assets.

    target_weights row i represents weights decided AFTER bar i Close; those
    weights are executed at bar i+1 Open. Last-bar signals remain unfilled.
    """
    if not math.isfinite(initial) or initial <= 0:
        raise ValueError("Invalid initial capital")
    symbols = align_validated_frames(frames)
    dates = frames[symbols[0]].index
    if not target_weights.index.equals(dates):
        raise ValueError("target_weights index must match aligned bar index")

    missing_cols = [s for s in target_weights.columns if s not in frames]
    if missing_cols:
        raise ValueError(f"Unknown symbols in target_weights: {missing_cols}")

    weights_df = target_weights.reindex(columns=symbols, fill_value=0.0).fillna(0.0)
    if (weights_df < -1e-9).any().any() or (weights_df.sum(axis=1) > 1.0 + 1e-6).any():
        raise ValueError("Weights must be long-only and sum to <= 1.0")

    costs = costs or PortfolioCosts()
    w_arr = np.clip(weights_df.values.astype(float), 0.0, 1.0)
    o_arr = np.column_stack([frames[s]["Open"].values.astype(float) for s in symbols])
    c_arr = np.column_stack([frames[s]["Close"].values.astype(float) for s in symbols])

    n_bars, n_syms = o_arr.shape
    shares = np.zeros(n_syms, dtype=float)
    cash = float(initial)
    equity = np.empty(n_bars, dtype=float)
    equity[0] = cash
    total_turnover = 0.0
    total_fees = 0.0
    fills = []

    for t in range(1, n_bars):
        port_open = cash + float(np.dot(shares, o_arr[t]))
        tgt_w = w_arr[t - 1]
        desired_shares = np.where(o_arr[t] > 0, (port_open * tgt_w) / o_arr[t], 0.0)
        if not fractional:
            desired_shares = np.floor(desired_shares)

        # Execute sells first so proceeds fund buys under cash accounting
        deltas = desired_shares - shares
        for idx in sorted(range(n_syms), key=lambda i: 0 if deltas[i] < 0 else 1):
            delta = float(deltas[idx])
            if abs(delta) < (1e-6 if fractional else 1.0):
                continue
            buy = delta > 0
            exec_px = costs.execution_price(float(o_arr[t, idx]), buy=buy)
            qty = abs(delta)
            if buy:
                affordable = max(0.0, cash / (exec_px + costs.fee_per_share))
                if not fractional:
                    affordable = math.floor(affordable)
                qty = min(qty, affordable)
                if qty <= (1e-6 if fractional else 0):
                    continue
                fee = qty * costs.fee_per_share
                cash -= qty * exec_px + fee
                shares[idx] += qty
            else:
                qty = min(qty, shares[idx])
                if qty <= (1e-6 if fractional else 0):
                    continue
                fee = qty * costs.fee_per_share
                cash += qty * exec_px - fee
                shares[idx] -= qty
            total_fees += fee
            total_turnover += (qty * float(o_arr[t, idx])) / max(port_open, 1e-12)
            fills.append({
                "time": str(dates[t]),
                "symbol": symbols[idx],
                "side": "buy" if buy else "sell",
                "qty": round(qty, 6),
                "price": round(exec_px, 4),
                "fee": round(fee, 4),
            })

        equity[t] = cash + float(np.dot(shares, c_arr[t]))

    eq_series = pd.Series(equity, index=dates)
    metrics = portfolio_metrics(eq_series, total_turnover)
    metrics["total_fees"] = round(total_fees, 2)
    metrics["fill_count"] = len(fills)
    metrics["final_weights"] = {
        sym: round(float(shares[i] * c_arr[-1, i] / max(equity[-1], 1e-12)), 4)
        for i, sym in enumerate(symbols)
        if shares[i] * c_arr[-1, i] > 1.0
    }
    return {
        "metrics": metrics,
        "equity_curve": [{"time": str(dates[t]), "equity": round(float(equity[t]), 2)} for t in range(n_bars)],
        "fills": fills,
    }
