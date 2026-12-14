"""Daily-confirmed Multi-Day Equity Trend/ATR Swing strategy (MD_ATR rules).

Evaluates strictly completed daily bars (never intraday forming candles or forced
same-day EOD liquidation). Positions enter only in BULL SPY>SMA-200 regimes when
Close > SMA-20 > SMA-50 and 20-day momentum exceeds +2%, managed by real broker
ATR brackets/trailing stops with max holding period and regime-bear exits.
"""
import math
from typing import Optional
import pandas as pd


def evaluate_daily_swing(
    daily_df: pd.DataFrame,
    completed_session: Optional[str],
    market_regime_bullish: Optional[bool],
    min_momentum_20d: float = 0.02,
    atr_period: int = 14,
) -> dict:
    """Evaluate a symbol on completed daily bars for Multi-Day Trend/ATR entry."""
    base = {
        "eligible": False,
        "status": "UNKNOWN",
        "price": 0.0,
        "atr": 0.0,
        "momentum_20d": 0.0,
        "sma_20": 0.0,
        "sma_50": 0.0,
        "reason": "",
    }
    if daily_df is None or daily_df.empty or not completed_session:
        base["reason"] = "Missing daily bars or completed session"
        return base

    for col in ("High", "Low", "Close"):
        if col not in daily_df.columns:
            base["reason"] = f"Missing column {col}"
            return base

    dates = [
        (pd.Timestamp(ts).tz_convert("America/New_York").date().isoformat()
         if pd.Timestamp(ts).tzinfo is not None else pd.Timestamp(ts).date().isoformat())
        for ts in daily_df.index
    ]
    sub = daily_df.loc[[d <= completed_session for d in dates]]
    if sub.empty:
        base["reason"] = "No completed daily bars"
        return base
    last_ts = pd.Timestamp(sub.index[-1])
    last_str = (
        last_ts.tz_convert("America/New_York").date().isoformat()
        if last_ts.tzinfo is not None else last_ts.date().isoformat()
    )
    if last_str != completed_session:
        base["status"] = "STALE"
        base["reason"] = f"Daily data stale ({last_str} != {completed_session})"
        return base
    if len(sub) < 55:
        base["status"] = "INSUFFICIENT"
        base["reason"] = f"Only {len(sub)} completed daily bars (<55)"
        return base

    tail = sub[["High", "Low", "Close"]].tail(55).astype(float)
    if tail.isna().any().any() or not tail.map(math.isfinite).all().all():
        base["status"] = "INVALID"
        base["reason"] = "Non-finite daily OHLC values"
        return base
    if (tail <= 0).any().any():
        base["status"] = "INVALID"
        base["reason"] = "Non-positive daily OHLC values"
        return base

    close_s = sub["Close"].astype(float)
    sma_20 = float(close_s.rolling(20).mean().iloc[-1])
    sma_50 = float(close_s.rolling(50).mean().iloc[-1])
    price = float(close_s.iloc[-1])
    prev_20 = float(close_s.iloc[-21])
    mom_20 = (price / prev_20 - 1.0) if prev_20 > 0 else 0.0

    hi = sub["High"].astype(float)
    lo = sub["Low"].astype(float)
    pc = close_s.shift(1)
    tr = pd.concat([(hi - lo), (hi - pc).abs(), (lo - pc).abs()], axis=1).max(axis=1)
    atr_14 = float(tr.rolling(atr_period).mean().iloc[-1])

    out = {
        "eligible": False,
        "status": "READY",
        "price": round(price, 4),
        "atr": round(atr_14, 4),
        "momentum_20d": round(mom_20, 6),
        "sma_20": round(sma_20, 4),
        "sma_50": round(sma_50, 4),
        "reason": "",
    }
    if not math.isfinite(atr_14) or atr_14 <= 0:
        out["reason"] = "ATR_14 invalid"
        return out
    if market_regime_bullish is None:
        out["reason"] = "BLOCKED: Broad market regime UNKNOWN"
        return out
    if not market_regime_bullish:
        out["reason"] = "BLOCKED: Market regime bearish (SPY < SMA-200)"
        return out
    if not (price > sma_20 > sma_50):
        out["reason"] = f"Trend unaligned (Close {price:.2f}, SMA20 {sma_20:.2f}, SMA50 {sma_50:.2f})"
        return out
    if mom_20 <= min_momentum_20d:
        out["reason"] = f"20d momentum {mom_20:.1%} <= {min_momentum_20d:.1%}"
        return out

    out["eligible"] = True
    out["reason"] = f"MD_ATR swing confirmed (Close>{sma_20:.2f}>{sma_50:.2f}, Mom20={mom_20:+.1%})"
    return out


def check_swing_position_exit(
    market_regime_bullish: Optional[bool],
    trading_days_held: Optional[int],
    max_hold_trading_days: int = 15,
    require_bull_regime: bool = True,
) -> tuple[bool, str]:
    """Return (should_exit, reason) for non-bracket macro/time exits on open Swing trades."""
    if require_bull_regime and market_regime_bullish is False:
        return True, "Regime flip BEAR (SPY < SMA-200)"
    if trading_days_held is not None and trading_days_held >= max_hold_trading_days:
        return True, f"Max swing hold reached ({trading_days_held} >= {max_hold_trading_days} sessions)"
    return False, "HOLD"
