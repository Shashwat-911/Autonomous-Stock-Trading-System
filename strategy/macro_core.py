"""Completed-bar Macro ETF Core strategy (M2 Dual-Momentum + PAA Breadth blend).

Computes deterministic monthly target weights exclusively from completed daily
closes up through the latest completed calendar month. Never reads forming bars
or triggers mid-month churn.
"""
import math
from typing import Dict, Iterable, Optional, Sequence
import pandas as pd

MACRO_DM_POOL = ("SPY", "QQQ", "IWM", "EFA", "GLD")
PAA_RISK_POOL = ("SPY", "QQQ", "IWM", "EFA", "GLD", "TLT")
DEFENSIVE_POOL = ("IEF", "SHY")
MACRO_UNIVERSE = ("SPY", "QQQ", "IWM", "EFA", "GLD", "TLT", "IEF", "SHY")


def extract_completed_closes(
    frames: Dict[str, pd.DataFrame],
    symbols: Sequence[str],
    completed_session: Optional[str],
    min_bars: int = 253,
) -> tuple[Optional[pd.DataFrame], Optional[str], str]:
    """Align and validate completed daily Close prices up through completed_session.

    Returns (close_df_through_completed_month, target_month_tag, status).
    Status is 'READY' only when every symbol has valid finite bars through
    completed_session and at least one completed calendar month with >= min_bars.
    """
    if not completed_session:
        return None, None, "UNKNOWN_COMPLETED_SESSION"

    series_map = {}
    for sym in symbols:
        df = frames.get(sym)
        if df is None or df.empty or "Close" not in df.columns:
            return None, None, f"MISSING_{sym}"
        dates = [pd.Timestamp(ts).tz_convert("America/New_York").date().isoformat()
                 if pd.Timestamp(ts).tzinfo is not None else pd.Timestamp(ts).date().isoformat()
                 for ts in df.index]
        sub = df.loc[[d <= completed_session for d in dates]]
        if sub.empty:
            return None, None, f"EMPTY_{sym}"
        last_date = pd.Timestamp(sub.index[-1])
        last_str = (last_date.tz_convert("America/New_York").date().isoformat()
                    if last_date.tzinfo is not None else last_date.date().isoformat())
        if last_str != completed_session:
            return None, None, f"STALE_{sym}"
        idx_norm = pd.Index([
            (pd.Timestamp(ts).tz_convert("America/New_York").date().isoformat()
             if pd.Timestamp(ts).tzinfo is not None else pd.Timestamp(ts).date().isoformat())
            for ts in sub.index
        ])
        s = pd.Series(sub["Close"].astype(float).values, index=idx_norm)
        s = s[~s.index.duplicated(keep="last")]
        series_map[sym] = s

    close_df = pd.DataFrame(series_map).dropna(how="any").sort_index()
    if close_df.empty or close_df.index[-1] != completed_session:
        return None, None, "UNALIGNED_CLOSES"

    # Anchor signal strictly to the latest completed calendar month-end bar
    # (or completed_session itself if it IS the month's final session; safely wait
    # until month turns in live trading so current_month != latest_completed_month).
    session_month = completed_session[:7]
    prior_month_bars = close_df.loc[[d[:7] < session_month for d in close_df.index]]
    if len(prior_month_bars) < min_bars:
        return None, None, "INSUFFICIENT_HISTORY"

    tail = prior_month_bars.tail(min_bars).values.ravel()
    if any((not math.isfinite(float(v))) or float(v) <= 0.0 for v in tail):
        return None, None, "INVALID_PRICES"

    target_month = str(prior_month_bars.index[-1])[:7]
    return prior_month_bars, target_month, "READY"


def m2_macro_dm_weights(close_df: pd.DataFrame, top_k: int = 2, trend_sma: int = 150) -> Dict[str, float]:
    """M2 Macro Dual-Momentum target weights summing to 1.0."""
    req = list(MACRO_DM_POOL) + list(DEFENSIVE_POOL)
    if len(close_df) < max(253, trend_sma + 1):
        return {"SHY": 1.0}
    sub = close_df[req]
    mom = (sub.pct_change(63).iloc[-1] + sub.pct_change(126).iloc[-1] + sub.pct_change(252).iloc[-1]) / 3.0
    shy_126 = float(sub["SHY"].pct_change(126).iloc[-1])
    ex126 = sub.pct_change(126).iloc[-1] - shy_126
    sma = sub.rolling(trend_sma).mean().iloc[-1]
    latest = sub.iloc[-1]

    picks = mom[list(MACRO_DM_POOL)].sort_values(ascending=False).index[:top_k]
    weights: Dict[str, float] = {s: 0.0 for s in MACRO_UNIVERSE}
    slot = 1.0 / top_k
    for sym in picks:
        if float(ex126[sym]) > 0.0 and float(latest[sym]) > float(sma[sym]):
            weights[sym] += slot

    rem = max(0.0, 1.0 - sum(weights.values()))
    if rem > 0.0:
        if float(latest["IEF"]) > float(sma["IEF"]) and float(ex126["IEF"]) > 0.0:
            weights["IEF"] += rem
        else:
            weights["SHY"] += rem
    return {k: round(float(v), 6) for k, v in weights.items() if v > 1e-9}


def paa_macro_weights(
    close_df: pd.DataFrame,
    top_n: int = 3,
    sma_days: int = 126,
    vol_cap: float | None = 0.14,
) -> Dict[str, float]:
    """PAA Breadth-Protected Macro Rotation target weights summing to 1.0."""
    req = list(PAA_RISK_POOL) + list(DEFENSIVE_POOL)
    if len(close_df) < max(253, sma_days + 1):
        return {"SHY": 1.0}
    sub = close_df[req]
    mom = (
        sub.pct_change(21).iloc[-1]
        + sub.pct_change(63).iloc[-1]
        + sub.pct_change(126).iloc[-1]
        + sub.pct_change(252).iloc[-1]
    ) / 4.0
    sma = sub.rolling(sma_days).mean().iloc[-1]
    vol = (sub.pct_change().rolling(42).std() * math.sqrt(252.0)).iloc[-1].clip(lower=0.06)
    latest = sub.iloc[-1]

    good = [s for s in PAA_RISK_POOL if float(latest[s]) > float(sma[s]) and float(mom[s]) > 0.0]
    n_risky = len(PAA_RISK_POOL)
    prot = min(1.0, max(0.0, (n_risky - len(good)) / (n_risky - 2)))
    budget = 1.0 - prot

    weights: Dict[str, float] = {s: 0.0 for s in MACRO_UNIVERSE}
    if budget > 0.0 and good:
        ranked = (mom[good] / vol[good]).sort_values(ascending=False).index[:top_n]
        inv_vol = 1.0 / vol[ranked]
        inv_vol = inv_vol / inv_vol.sum()
        for sym in ranked:
            alloc = budget * float(inv_vol[sym])
            if vol_cap is not None:
                alloc = min(alloc, budget * (vol_cap / max(float(vol[sym]), 0.06)) / len(ranked) * 1.25)
            weights[sym] += alloc

    rem = max(0.0, 1.0 - sum(weights.values()))
    if rem > 0.0:
        if float(latest["IEF"]) > float(sma["IEF"]) and float(mom["IEF"]) > 0.0:
            weights["IEF"] += rem * 0.5
            weights["SHY"] += rem * 0.5
        else:
            weights["SHY"] += rem
    return {k: round(float(v), 6) for k, v in weights.items() if v > 1e-9}


def compute_core_targets(
    frames: Dict[str, pd.DataFrame],
    completed_session: Optional[str],
    m2_weight: float = 0.50,
    paa_weight: float = 0.50,
    m2_sma: int = 150,
    paa_sma: int = 126,
    paa_vol_cap: float | None = 0.14,
) -> dict:
    """Compute completed-month Macro Core target weights with explicit readiness status."""
    close_df, month_tag, status = extract_completed_closes(frames, MACRO_UNIVERSE, completed_session)
    if status != "READY" or close_df is None:
        return {"status": status, "signal_month": None, "target_weights": {}}

    w_m2 = m2_macro_dm_weights(close_df, trend_sma=m2_sma)
    w_paa = paa_macro_weights(close_df, sma_days=paa_sma, vol_cap=paa_vol_cap)
    blended = {}
    for sym in MACRO_UNIVERSE:
        w = m2_weight * w_m2.get(sym, 0.0) + paa_weight * w_paa.get(sym, 0.0)
        if w > 1e-6:
            blended[sym] = round(float(w), 6)
    return {"status": "READY", "signal_month": month_tag, "target_weights": blended}


def plan_rebalance_orders(
    target_weights: Dict[str, float],
    sleeve_budget_dollars: float,
    total_equity: float,
    positions: Dict[str, dict],
    latest_prices: Dict[str, float],
    pending_symbols: Iterable[str] = (),
    min_rebalance_dollars: float = 500.0,
    drift_pct: float = 0.025,
    universe: Sequence[str] = MACRO_UNIVERSE,
) -> list[dict]:
    """Compute idempotent SELL-before-BUY whole-share orders respecting drift tolerance."""
    if total_equity <= 0 or sleeve_budget_dollars <= 0:
        return []
    pending = set(pending_symbols)
    tolerance_dollars = max(min_rebalance_dollars, total_equity * drift_pct)
    sells, buys = [], []

    for sym in universe:
        if sym in pending:
            continue
        pos = positions.get(sym)
        cur_shares = int(pos["shares"]) if pos and pos.get("shares", 0) > 0 else 0
        px = latest_prices.get(sym) or (pos.get("current_price") if pos else None)
        if px is None or not math.isfinite(float(px)) or float(px) <= 0:
            continue
        px_f = float(px)
        cur_val = cur_shares * px_f
        tgt_val = sleeve_budget_dollars * float(target_weights.get(sym, 0.0))
        diff = tgt_val - cur_val

        # Full exit from an ETF dropped to 0 target whenever at least 1 share exists
        # and notional is meaningful (>= min_rebalance_dollars or full sleeve cleanup).
        if tgt_val == 0.0 and cur_shares > 0:
            sells.append({
                "symbol": sym,
                "side": "SELL",
                "qty": cur_shares,
                "price": px_f,
                "delta_dollars": -cur_val,
                "reason": "Macro Core monthly rotation exit",
            })
            continue

        if abs(diff) < tolerance_dollars:
            continue

        qty = int(abs(diff) // px_f)
        if qty <= 0:
            continue
        if diff < 0:
            sell_qty = min(qty, cur_shares)
            if sell_qty > 0:
                sells.append({
                    "symbol": sym,
                    "side": "SELL",
                    "qty": sell_qty,
                    "price": px_f,
                    "delta_dollars": -sell_qty * px_f,
                    "reason": "Macro Core monthly rebalance trim",
                })
        else:
            buys.append({
                "symbol": sym,
                "side": "BUY",
                "qty": qty,
                "price": px_f,
                "delta_dollars": qty * px_f,
                "reason": f"Macro Core target allocation ({target_weights.get(sym, 0.0):.1%})",
            })

    return sells + buys


def load_macro_state(path: str = "outputs/macro_rebalance_state.json") -> dict:
    import json
    from pathlib import Path
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_macro_state(state: dict, path: str = "outputs/macro_rebalance_state.json") -> None:
    import json
    from pathlib import Path
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2), encoding="utf-8")


def should_rebalance_macro(
    signal_month: Optional[str],
    state: dict,
    planned_orders: list[dict],
    total_equity: float,
    macro_exposure: float,
    sleeve_budget_dollars: float,
) -> tuple[bool, str]:
    """Trigger monthly rebalance cleanly while preventing mid-month churn after restarts."""
    if not signal_month or not planned_orders:
        return False, "No actionable rebalance delta"
    if state.get("last_signal_month") != signal_month:
        # Even across ephemeral disk resets, avoid mid-month churn if already aligned within 5%
        has_full_exit = any(o.get("reason") == "Macro Core monthly rotation exit" for o in planned_orders)
        max_delta = max(abs(float(o.get("delta_dollars", 0.0))) for o in planned_orders)
        unaligned_sleeve = sleeve_budget_dollars > 0 and macro_exposure < sleeve_budget_dollars * 0.50
        if unaligned_sleeve or has_full_exit or max_delta >= max(500.0, total_equity * 0.05) or bool(state):
            return True, f"New completed month {signal_month} alignment"
        return False, f"Already aligned within 5% tolerance after restart (month={signal_month})"
    return False, f"Already rebalanced for {signal_month}"
