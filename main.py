"""
main.py -- Entry point for the quantitative trading bot.

Usage:
    python main.py backtest      Run a historical backtest
    python main.py paper         Run live paper trading (Ctrl+C to stop)
    python main.py walkforward   Run walk-forward validation
    python main.py live          Run live Alpaca paper trading
    python main.py               Defaults to backtest
"""

import warnings
warnings.filterwarnings("ignore", message="CUDA path could not be detected")

import logging
import os
import sys
import time
from datetime import date, datetime, timedelta

import pandas as pd

# ---------------------------------------------------------------------------
# Project imports
# ---------------------------------------------------------------------------
import config
from data.fetcher import (
    get_historical_data, get_batch_historical_data, get_latest_price,
    get_intraday_data, get_market_regime_data, get_latest_bar,
)
from strategy.data_quality import completed_bars, daily_trend
from strategy.indicators import add_all_indicators
from strategy.signals import SignalGenerator
from risk.manager import RiskManager
from broker.paper import LocalPaperBroker
from backtest.walk_forward import WalkForwardBacktester
from analytics.metrics import PerformanceEngine

# ---------------------------------------------------------------------------
# Logging (module-level, for errors and diagnostics only)
# ---------------------------------------------------------------------------
logger = logging.getLogger("main")
if not logger.handlers:
    handler = logging.StreamHandler()
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
OUTPUTS_DIR = os.path.join(PROJECT_ROOT, "outputs")


def _validate_credentials():
    """Raise immediately if Alpaca credentials are missing from environment."""
    missing = []
    if not config.ALPACA.get("api_key"):
        missing.append("ALPACA_API_KEY")
    if not config.ALPACA.get("secret_key"):
        missing.append("ALPACA_SECRET_KEY")
    if missing:
        raise ValueError(
            f"Missing required environment variables: {', '.join(missing)}\n"
            f"Copy .env.example to .env and fill in your credentials.\n"
            f"Then run: set -a && source .env && set +a (Linux/Mac) "
            f"or use python-dotenv."
        )


def _has_sufficient_trading_time(min_hours: float = 2.0, clock=None) -> bool:
    """
    Return True if there are at least min_hours of trading time remaining today.
    Uses Alpaca's live exchange clock so DST, holidays, and early closes are
    handled by the broker's actual session schedule.
    """
    if clock is None or not getattr(clock, "is_open", False):
        return False
    from datetime import timezone
    close_at = getattr(clock, "next_close", None)
    now = datetime.now(timezone.utc)
    if close_at is None:
        return False
    if close_at.tzinfo is None:
        close_at = close_at.replace(tzinfo=timezone.utc)
    return (close_at - now).total_seconds() >= min_hours * 3600


def _should_allow_new_entries(min_hours_for_entries: float = 1.5, clock=None) -> bool:
    """
    Return True if there is enough trading time remaining to justify
    opening NEW positions. Existing positions are always managed regardless.

    With ATR bracket orders at SL=2×ATR and TP=2.5×ATR on 1-hour bars,
    positions need at least 90 minutes to develop. Entering in the last
    90 minutes guarantees EOD liquidation before brackets can work.

    Default: blocks new entries if less than 1.5 hours remain.
    """
    if clock is None or not getattr(clock, "is_open", False):
        return False
    from datetime import datetime, timezone
    close_at = getattr(clock, "next_close", None)
    if close_at is None:
        return False
    if close_at.tzinfo is None:
        close_at = close_at.replace(tzinfo=timezone.utc)
    remaining = (close_at - datetime.now(timezone.utc)).total_seconds() / 3600
    return remaining >= min_hours_for_entries


def _is_near_market_close(clock, minutes_before: int = 10) -> bool:
    """Return True if market closes within `minutes_before` minutes."""
    if clock is None or not getattr(clock, "is_open", False):
        return False
    from datetime import timezone
    now = datetime.now(timezone.utc)
    close_time = clock.next_close
    if close_time.tzinfo is None:
        next_close = close_time.replace(tzinfo=timezone.utc)
    else:
        next_close = close_time.astimezone(timezone.utc)
    minutes_remaining = (next_close - now).total_seconds() / 60
    return 0 < minutes_remaining <= minutes_before


# ======================================================================
# Component factory -- builds every object from config.py
# ======================================================================

def build_components(db_path: str = None) -> tuple:
    """
    Construct RiskManager, SignalGenerator, and LocalPaperBroker
    from the central ``config`` module.

    Parameters
    ----------
    db_path : str or None
        Override for the SQLite database file path.

    Returns
    -------
    tuple
        (risk_manager, signal_generator, broker)
    """
    rm = RiskManager(
        initial_balance=config.TRADING["initial_balance"],
        max_daily_loss_pct=config.RISK["max_daily_loss_pct"],
        max_trade_loss_pct=config.RISK["max_trade_loss_pct"],
        max_position_pct=config.RISK["max_position_pct"],
        cooldown_minutes=config.RISK["cooldown_minutes"],
    )

    sg = SignalGenerator(
        risk_manager=rm,
        **config.SIGNAL,
    )

    broker = LocalPaperBroker(
        initial_balance=config.TRADING["initial_balance"],
        ticker=config.TRADING["ticker"],
        risk_manager=rm,
        signal_generator=sg,
        min_confidence=config.TRADING["min_confidence"],
        db_path=db_path,
    )

    return rm, sg, broker


# ======================================================================
# BACKTEST MODE
# ======================================================================

def run_backtest() -> None:
    """
    Execute a full historical backtest using dates from ``config.BACKTEST``
    and save results to ``outputs/backtest_results.csv``.
    """
    ticker = config.TRADING["ticker"]
    start = config.BACKTEST["start_date"]
    end = config.BACKTEST["end_date"]

    print("=" * 72)
    print("  BACKTEST MODE")
    print("=" * 72)
    print(f"  Ticker:    {ticker}")
    print(f"  Period:    {start}  ->  {end}")
    print(f"  Interval:  {config.TRADING['interval']}")
    print(f"  Balance:   {config.TRADING['initial_balance']:.2f}")
    print("=" * 72)

    # ---- 1. Fetch data ----
    print("\n[1/5] Fetching historical data...")
    raw_df = get_historical_data(
        ticker, start, end, interval=config.TRADING["interval"]
    )
    print(f"      Rows fetched: {len(raw_df)}")

    # ---- 2. Indicators ----
    print("[2/5] Computing technical indicators...")
    df = add_all_indicators(raw_df)

    # ---- 3. Build components (use a dedicated backtest DB) ----
    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    bt_db = os.path.join(OUTPUTS_DIR, "backtest_trades.db")
    if os.path.exists(bt_db):
        os.remove(bt_db)

    rm, sg, broker = build_components(db_path=bt_db)

    # ---- 4. Simulate ----
    print(f"[3/5] Running backtest over {len(df)} bars...\n")

    n = len(df)
    header = (
        f"{'Bar':>5}  {'Date':>12}  {'Close':>10}  {'Action':>18}  "
        f"{'Shares':>7}  {'Cash':>10}  {'Portfolio':>10}"
    )
    print(header)
    print("-" * len(header))

    for i in range(n):
        window = df.iloc[: i + 1]
        result = broker.run_tick(window)

        # Print progress every bar (compact line)
        print(
            f"{i + 1:>5}  "
            f"{str(result['timestamp'])[:10]:>12}  "
            f"{result['price']:>10.2f}  "
            f"{result['action']:>18}  "
            f"{result['shares']:>7}  "
            f"{result['cash']:>10.2f}  "
            f"{result['portfolio_value']:>10.2f}"
        )

    # ---- 5. Results ----
    print(f"\n{'=' * 72}")
    print("  TRADE HISTORY")
    print(f"{'=' * 72}")

    history = broker.get_trade_history()
    if history.empty:
        print("  No trades were executed during the backtest.")
    else:
        display_cols = [
            "timestamp", "action", "ticker", "price",
            "quantity", "cash_after", "pnl", "reason",
        ]
        hist_display = history[display_cols].copy()
        hist_display["reason"] = hist_display["reason"].str[:55]
        print(hist_display.to_string(index=False))

    # Save CSV
    csv_path = os.path.join(OUTPUTS_DIR, "backtest_results.csv")
    history.to_csv(csv_path, index=False)
    print(f"\n  Trade history saved to: {csv_path}")

    # Performance summary
    last_price = float(df.iloc[-1]["Close"])
    summary = broker.get_performance_summary(current_price=last_price)

    print(f"\n{'=' * 72}")
    print("  PERFORMANCE SUMMARY")
    print(f"{'=' * 72}")
    for k, v in summary.items():
        label = k.replace("_", " ").title()
        if "pct" in k.lower():
            print(f"  {label}: {v}%")
        elif isinstance(v, float):
            print(f"  {label}: {v:.2f}")
        else:
            print(f"  {label}: {v}")
    print(f"{'=' * 72}\n")

    # Clean up backtest DB
    if os.path.exists(bt_db):
        os.remove(bt_db)


# ======================================================================
# PAPER TRADING MODE
# ======================================================================

def run_paper() -> None:
    """
    Run a live paper-trading loop that polls market data every 60
    seconds and executes trades through ``LocalPaperBroker``.

    Press **Ctrl+C** to stop gracefully.
    """
    ticker = config.TRADING["ticker"]
    lookback = config.TRADING["lookback_days"]
    interval = config.TRADING["interval"]

    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    paper_db = os.path.join(OUTPUTS_DIR, "paper_trades.db")

    rm, sg, broker = build_components(db_path=paper_db)

    print("=" * 72)
    print("  PAPER TRADING MODE")
    print("=" * 72)
    print(f"  Ticker:    {ticker}")
    print(f"  Balance:   {config.TRADING['initial_balance']:.2f}")
    print(f"  Lookback:  {lookback} days")
    print(f"  Interval:  {interval}")
    print(f"  DB:        {paper_db}")
    print("=" * 72)
    print("\n  Paper trading started. Press Ctrl+C to stop.\n")

    tick_count = 0

    try:
        while True:
            tick_count += 1
            try:
                # (a) Fetch recent history
                end_date = date.today()
                start_date = end_date - timedelta(days=lookback)
                raw_df = get_historical_data(
                    ticker, str(start_date), str(end_date), interval=interval
                )

                # (b) Compute indicators
                df = add_all_indicators(raw_df)

                # (c) Run one tick
                result = broker.run_tick(df)

                # (d) Print status line
                now_str = datetime.now().strftime("%H:%M:%S")
                action = result["action"]
                price = result["price"]
                portfolio = result["portfolio_value"]
                shares = result["shares"]

                print(
                    f"  [{now_str}] {ticker} | "
                    f"Price: ${price:.2f} | "
                    f"Portfolio: ${portfolio:.2f} | "
                    f"Shares: {shares} | "
                    f"Signal: {action}"
                )

            except Exception as e:
                logger.error("Error during tick %d: %s", tick_count, e)
                print(f"  [ERROR] Tick {tick_count} failed: {e}")

            # (e) Sleep
            time.sleep(60)

    except KeyboardInterrupt:
        print("\n\n  Ctrl+C received -- shutting down gracefully.\n")

    # Final summary on exit
    try:
        last_price = get_latest_price(ticker)
    except Exception:
        last_price = None

    summary = broker.get_performance_summary(current_price=last_price)

    print(f"{'=' * 72}")
    print("  FINAL PERFORMANCE SUMMARY")
    print(f"{'=' * 72}")
    for k, v in summary.items():
        label = k.replace("_", " ").title()
        if "pct" in k.lower():
            print(f"  {label}: {v}%")
        elif isinstance(v, float):
            print(f"  {label}: {v:.2f}")
        else:
            print(f"  {label}: {v}")

    history = broker.get_trade_history()
    if not history.empty:
        csv_path = os.path.join(OUTPUTS_DIR, "paper_results.csv")
        history.to_csv(csv_path, index=False)
        print(f"\n  Trade history saved to: {csv_path}")

    print(f"{'=' * 72}\n")


# ======================================================================
# WALK-FORWARD MODE
# ======================================================================

def run_walkforward() -> None:
    """
    Run a walk-forward backtest using dates and window sizes from
    ``config.WALK_FORWARD`` and save per-window results to
    ``outputs/walkforward_results.csv``.
    """
    wf_cfg = config.WALK_FORWARD
    ticker = config.TRADING["ticker"]

    wf = WalkForwardBacktester(
        ticker=ticker,
        start_date=wf_cfg["start_date"],
        end_date=wf_cfg["end_date"],
        train_months=wf_cfg["train_months"],
        test_months=wf_cfg["test_months"],
        initial_balance=config.TRADING["initial_balance"],
    )

    results = wf.run()
    wf.print_report(results)

    # Save per-window results to CSV
    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    if results["windows"]:
        csv_path = os.path.join(OUTPUTS_DIR, "walkforward_results.csv")
        pd.DataFrame(results["windows"]).to_csv(csv_path, index=False)
        print(f"  Results saved to: {csv_path}\n")


def _minutes_since_open(calendar: list[dict], now_utc: datetime) -> float | None:
    """Return elapsed minutes since today's New York regular session open, or None."""
    from zoneinfo import ZoneInfo
    today_ny = now_utc.astimezone(ZoneInfo("America/New_York")).date()
    for row in calendar:
        open_ts = row.get("open")
        if open_ts is not None and open_ts.date() == today_ny:
            open_utc = open_ts.tz_convert("UTC") if open_ts.tzinfo else open_ts.tz_localize("UTC")
            return (now_utc - open_utc.to_pydatetime()).total_seconds() / 60.0
    return None


def _trading_days_between(calendar: list[dict], fill_time, current_ny_date: str) -> int | None:
    """Count completed trading sessions strictly between entry fill date and current NY date."""
    if not calendar or fill_time is None:
        return None
    from zoneinfo import ZoneInfo
    ts = pd.Timestamp(fill_time)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    fill_date = ts.tz_convert(ZoneInfo("America/New_York")).date().isoformat()
    return sum(
        1 for row in calendar
        if fill_date <= row["open"].date().isoformat() < current_ny_date
    )


def _pending_order_symbols(client) -> tuple[set[str] | None, str | None]:
    """Return symbols with open orders, or (None, error) failing closed on API errors."""
    try:
        from alpaca.trading.requests import GetOrdersRequest
        from alpaca.trading.enums import QueryOrderStatus
        orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500))
        return {getattr(o, "symbol", "") for o in (orders or []) if getattr(o, "symbol", "")}, None
    except Exception as exc:
        return None, type(exc).__name__


def _run_macro_core_cycle(
    brokers: dict,
    macro_cfg: dict,
    calendar: list[dict],
    completed_session: str | None,
    equity: float,
    total_long_exposure: float,
    all_pos: dict,
    pending_syms: set[str],
    allow_macro_orders: bool,
    rm: RiskManager,
    macro_cache: dict,
) -> float:
    """Run completed-month Macro ETF Core rebalance (SELLs first, then BUYs).

    Returns incremental dollar exposure added/removed by Macro Core orders.
    """
    import hashlib
    import json
    from zoneinfo import ZoneInfo
    from datetime import timezone
    from data.fetcher import get_historical_data, get_latest_price
    from strategy.macro_core import (
        MACRO_UNIVERSE,
        compute_core_targets,
        load_macro_state,
        plan_rebalance_orders,
        save_macro_state,
        should_rebalance_macro,
    )

    if not macro_cfg.get("enabled", True) or equity <= 0:
        return 0.0

    etfs = list(macro_cfg.get("etfs", MACRO_UNIVERSE))
    if macro_cache.get("session") != completed_session:
        ny_today = datetime.now(ZoneInfo("America/New_York")).date()
        frames = {}
        for sym in etfs:
            try:
                frames[sym] = get_historical_data(
                    sym,
                    (ny_today - timedelta(days=460)).strftime("%Y-%m-%d"),
                    (ny_today + timedelta(days=1)).strftime("%Y-%m-%d"),
                    "1d",
                    strict=True,
                )
            except Exception as exc:
                logger.warning("Macro Core history unavailable for %s (%s).", sym, type(exc).__name__)
        macro_cache["session"] = completed_session
        macro_cache["frames"] = frames
    else:
        frames = macro_cache.get("frames", {})

    targets = compute_core_targets(
        frames,
        completed_session=completed_session,
        m2_weight=float(macro_cfg.get("m2_weight", 0.50)),
        paa_weight=float(macro_cfg.get("paa_weight", 0.50)),
        m2_sma=int(macro_cfg.get("m2_sma", 150)),
        paa_sma=int(macro_cfg.get("paa_sma", 126)),
        paa_vol_cap=macro_cfg.get("paa_vol_cap", 0.14),
    )

    macro_set = set(etfs)
    macro_exposure = sum(p["shares"] * p["current_price"] for s, p in all_pos.items() if s in macro_set)
    sleeve_budget = equity * float(macro_cfg.get("allocation_pct", 0.70))
    signal_month = targets.get("signal_month")
    target_weights = targets.get("target_weights", {})

    if targets.get("status") != "READY":
        logger.warning("Macro Core skipped (status=%s).", targets.get("status"))
        return 0.0

    latest_prices = {}
    for sym in etfs:
        pos = all_pos.get(sym)
        if pos and pos.get("current_price", 0) > 0:
            latest_prices[sym] = float(pos["current_price"])
        elif sym in frames and not frames[sym].empty:
            try:
                latest_prices[sym] = float(get_latest_price(sym))
            except Exception:
                latest_prices[sym] = float(frames[sym]["Close"].iloc[-1])

    orders = plan_rebalance_orders(
        target_weights=target_weights,
        sleeve_budget_dollars=sleeve_budget,
        total_equity=equity,
        positions=all_pos,
        latest_prices=latest_prices,
        pending_symbols=pending_syms,
        min_rebalance_dollars=float(macro_cfg.get("min_rebalance_dollars", 500.0)),
        drift_pct=float(macro_cfg.get("rebalance_drift_pct", 0.025)),
        universe=etfs,
    )
    state = load_macro_state()
    rebal_needed, rebal_reason = should_rebalance_macro(
        signal_month, state, orders, equity, macro_exposure, sleeve_budget,
    )

    macro_event = {
        "event": "macro_core_v1",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "completed_session": completed_session,
        "signal_month": signal_month,
        "target_weights": target_weights,
        "macro_exposure": round(macro_exposure, 2),
        "sleeve_budget": round(sleeve_budget, 2),
        "planned_orders": [{"symbol": o["symbol"], "side": o["side"], "qty": o["qty"]} for o in orders],
        "rebalance_needed": rebal_needed,
        "reason": rebal_reason,
        "config_sha256": hashlib.sha256(json.dumps(macro_cfg, sort_keys=True).encode()).hexdigest(),
    }
    print("MACRO_CORE " + json.dumps(macro_event, sort_keys=True), flush=True)

    if not (rebal_needed and allow_macro_orders):
        return 0.0

    can_buy, block_reason = rm.can_trade(equity)
    delta_exposure = 0.0
    sells = [o for o in orders if o["side"] == "SELL"]
    buys = [o for o in orders if o["side"] == "BUY"]
    for o in sells:
        sym = o["symbol"]
        b = brokers[sym]
        held_qty = int(all_pos.get(sym, {}).get("shares", 0))
        qty_arg = "ALL" if o["qty"] >= held_qty else o["qty"]
        receipt = b.submit_sell(qty_arg, o["reason"], ticker=sym)
        if receipt and (receipt.get("order_id") or receipt.get("id")):
            delta_exposure -= o["qty"] * o["price"]
    if sells:
        time.sleep(2.0)

    buy_attempted = 0
    buy_succeeded = 0
    if can_buy:
        avail_cap = max(0.0, equity * 0.99 - (total_long_exposure + delta_exposure))
        for o in buys:
            sym = o["symbol"]
            px = o["price"]
            qty = min(o["qty"], int(avail_cap // px)) if px > 0 else 0
            if qty <= 0:
                continue
            buy_attempted += 1
            receipt = brokers[sym].submit_buy(qty=qty, reason=o["reason"], current_price=px, ticker=sym)
            if receipt and (receipt.get("order_id") or receipt.get("id")):
                buy_succeeded += 1
                avail_cap -= qty * px
                delta_exposure += qty * px
    else:
        logger.warning("Macro Core BUYs blocked by risk manager: %s", block_reason)

    # Lock month state once all planned SELL/BUY orders succeeded without pending blockers.
    if len(buys) == 0 or (can_buy and buy_succeeded == len(buys) and not pending_syms):
        save_macro_state({
            "last_signal_month": signal_month,
            "target_weights": target_weights,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
    return delta_exposure


# ======================================================================
# LIVE TRADING MODE (ALPACA)
# ======================================================================

def run_live():
    _validate_credentials()

    import hashlib
    import json
    from datetime import timezone
    from zoneinfo import ZoneInfo
    from alpaca.trading.requests import GetCalendarRequest
    from broker.alpaca import AlpacaPaperBroker
    from data.fetcher import get_historical_data, get_market_regime_data
    from strategy.macro_core import MACRO_UNIVERSE
    from strategy.swing_daily import check_swing_position_exit, evaluate_daily_swing

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True)

    # Suppress per-indicator/fetcher log spam during live scans
    for noisy_logger in ["strategy.indicators", "data.fetcher"]:
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    rm = RiskManager(
        initial_balance=config.TRADING["initial_balance"],
        max_daily_loss_pct=config.RISK["max_daily_loss_pct"],
        max_trade_loss_pct=config.RISK["max_trade_loss_pct"],
        max_position_pct=config.RISK["max_position_pct"],
        cooldown_minutes=config.RISK["cooldown_minutes"],
        max_position_dollars=config.RISK.get("max_position_dollars", 6000.0),
        max_portfolio_heat_pct=config.RISK.get("max_portfolio_heat_pct", 0.60),
        atr_period=config.RISK.get("atr_period", 14),
        atr_multiplier_k=config.RISK.get("atr_multiplier_k", 2.0),
        risk_pct_per_trade=config.RISK.get("risk_pct_per_trade", 0.01),
    )
    sg = SignalGenerator(rm, **config.SIGNAL)

    macro_cfg = getattr(config, "MACRO_CORE", {"enabled": True, "etfs": list(MACRO_UNIVERSE), "allocation_pct": 0.70})
    swing_cfg = getattr(config, "SWING", {"enabled": True, "allocation_pct": 0.29, "max_positions": 5, "min_momentum_20d": 0.02, "max_hold_trading_days": 15, "require_bull_regime": True})
    tickers = list(config.TRADING["tickers"])
    macro_etfs = list(macro_cfg.get("etfs", MACRO_UNIVERSE))
    all_symbols = list(dict.fromkeys(macro_etfs + tickers))

    brokers = {
        sym: AlpacaPaperBroker(
            api_key=config.ALPACA["api_key"],
            secret_key=config.ALPACA["secret_key"],
            base_url=config.ALPACA["base_url"],
            ticker=sym,
            risk_manager=rm,
            signal_generator=sg,
            min_confidence=config.TRADING["min_confidence"],
            feed=config.ALPACA["feed"],
        )
        for sym in all_symbols
    }

    scan_interval_mins = config.TRADING.get("scan_interval_minutes", 15)
    scan_interval_secs = scan_interval_mins * 60
    eod_liquidate = bool(config.TRADING.get("eod_liquidate", False))

    print("=" * 64)
    print(f"  LIVE PAPER TRADING — Core ({macro_cfg.get('allocation_pct', 0.70):.0%} Macro ETFs) + Swing ({swing_cfg.get('allocation_pct', 0.29):.0%} Equities)")
    print(f"  Macro ETFs ({len(macro_etfs)}): {', '.join(macro_etfs)}")
    print(f"  Swing Pool ({len(tickers)}): {', '.join(tickers)}")
    print(f"  ATR sizing: k={config.RISK.get('atr_multiplier_k', 2.0)}, risk/trade={config.RISK.get('risk_pct_per_trade', 0.01):.1%}, max_pos=${config.RISK.get('max_position_dollars', 6000):.0f}")
    print(f"  Brackets: SL={config.BRACKET.get('stop_loss_atr_mult', 2.0)}×ATR, TP={config.BRACKET.get('take_profit_atr_mult', 2.5)}×ATR | EOD liquidate={eod_liquidate}")
    print(f"  Checking every {scan_interval_mins} minutes | Press Ctrl+C to stop")
    print("=" * 64)

    first_broker = brokers[all_symbols[0]]
    start_clock = first_broker.get_clock()
    if not _has_sufficient_trading_time(min_hours=0.25, clock=start_clock):
        logger.warning(
            "Exchange clock is closed, unavailable, or within 15 minutes of close. "
            "Live session skipped; no orders submitted."
        )
        return

    _ny_tz = ZoneInfo("America/New_York")
    try:
        ny_today = datetime.now(_ny_tz).date()
        calendar_rows = first_broker.client.get_calendar(
            GetCalendarRequest(start=ny_today - timedelta(days=430), end=ny_today)
        )
        calendar = [
            {
                "open": pd.Timestamp(str(r.date) + " " + str(r.open.time()), tz="America/New_York"),
                "close": pd.Timestamp(str(r.date) + " " + str(r.close.time()), tz="America/New_York"),
            }
            for r in calendar_rows
        ]
    except Exception:
        calendar = []
        logger.error("Exchange calendar unavailable: new entries blocked")

    account = first_broker.get_account_info()
    print(f"  Equity:       ${account['equity']:,.2f}")
    print(f"  Buying power: ${account['buying_power']:,.2f}\n")

    actual_equity = account.get("equity", config.TRADING["initial_balance"])
    rm.sync_day_start_balance(actual_equity)
    logger.info(f"Session started. Actual broker equity: ${actual_equity:,.2f}")

    session_start_time = datetime.now(timezone.utc)
    macro_cache: dict = {}
    _eod_triggered = False

    try:
        while True:
            now_utc = datetime.now(timezone.utc)
            now_str = datetime.now().strftime("%H:%M:%S")
            close_clock = first_broker.get_clock()
            if close_clock and close_clock.is_open:
                remaining_sec = (close_clock.next_close - close_clock.timestamp).total_seconds()
                if remaining_sec <= 10 * 60:
                    if eod_liquidate:
                        for symbol in tickers:
                            result = brokers[symbol].eod_liquidate_all(reason="EOD_auto_close")
                            print("EXIT_STATUS " + json.dumps({"ticker": symbol, **result}), flush=True)
                    else:
                        logger.info("Late session (<10 min to close): retaining multi-day Macro Core & Swing positions.")
                    time.sleep(min(20, max(5, int(remaining_sec))))
                    continue
            elif close_clock and not close_clock.is_open:
                break

            # --- Market regime check (SPY > SMA-200) ---
            regime_cfg = getattr(config, "MARKET_REGIME", {})
            completed_dates = [r["close"].date().isoformat() for r in calendar if r["close"] <= now_utc]
            completed_session = max(completed_dates) if completed_dates else None
            regime = get_market_regime_data(
                ticker=regime_cfg.get("ticker", "SPY"),
                sma_period=regime_cfg.get("sma_period", 200),
                completed_session=completed_session,
            )
            regime_str = "UNKNOWN" if regime["is_bullish"] is None else "BULL" if regime["is_bullish"] else "BEAR"

            account = first_broker.get_account_info()
            equity = float(account.get("equity", 0.0))
            all_pos = first_broker.get_all_positions()
            pending_syms, pend_err = _pending_order_symbols(first_broker.client)
            orders_safe = pending_syms is not None
            if not orders_safe:
                logger.warning("Open orders check unavailable (%s); new entries blocked.", pend_err)
                pending_syms = set(all_symbols)

            macro_set = set(macro_etfs)
            swing_set = set(tickers) - macro_set
            macro_exposure = sum(p["shares"] * p["current_price"] for s, p in all_pos.items() if s in macro_set)
            swing_exposure = sum(p["shares"] * p["current_price"] for s, p in all_pos.items() if s in swing_set)
            total_long_exposure = macro_exposure + swing_exposure

            mins_since_open = _minutes_since_open(calendar, now_utc)
            mins_to_close = (
                (close_clock.next_close - close_clock.timestamp).total_seconds() / 60.0
                if close_clock and close_clock.is_open else 0.0
            )
            allow_macro_orders = orders_safe and mins_since_open is not None and mins_since_open >= 15.0 and mins_to_close >= 15.0
            allow_swing_entries = (
                orders_safe
                and mins_since_open is not None
                and mins_since_open >= 15.0
                and _should_allow_new_entries(min_hours_for_entries=0.5, clock=close_clock)
            )

            print(f"\n[{now_str}] Scanning Macro Core + {len(tickers)} Swing stocks | SPY regime: {regime_str} (${regime['price']:.2f} vs SMA-200 ${regime['sma']:.2f})")

            # --- Sleeve 1: Macro ETF Core (70%) ---
            macro_delta = _run_macro_core_cycle(
                brokers=brokers,
                macro_cfg=macro_cfg,
                calendar=calendar,
                completed_session=completed_session,
                equity=equity,
                total_long_exposure=total_long_exposure,
                all_pos=all_pos,
                pending_syms=pending_syms,
                allow_macro_orders=allow_macro_orders,
                rm=rm,
                macro_cache=macro_cache,
            )
            total_long_exposure += macro_delta
            if macro_delta != 0:
                all_pos = first_broker.get_all_positions()
                macro_exposure = sum(p["shares"] * p["current_price"] for s, p in all_pos.items() if s in macro_set)
                swing_exposure = sum(p["shares"] * p["current_price"] for s, p in all_pos.items() if s in swing_set)
                total_long_exposure = macro_exposure + swing_exposure

            # --- Sleeve 2: Multi-Day Equity Trend/ATR Swing (29%) ---
            print(f"  {'Ticker':<8} {'Price':>8} {'Status':<10} {'Mom20':>7} {'ATR':>8} {'Position':>12}")
            print(f"  {'-'*60}")
            ny_today_str = now_utc.astimezone(_ny_tz).date().isoformat()
            ny_today_dt = now_utc.astimezone(_ny_tz).date()
            candidates = []
            open_swing_syms = {s for s in swing_set if s in all_pos and all_pos[s]["shares"] > 0}
            can_trade_swing, block_reason = rm.can_trade(equity)
            swing_cfg_hash = hashlib.sha256(json.dumps({"SWING": swing_cfg, "RISK": config.RISK, "BRACKET": config.BRACKET}, sort_keys=True).encode()).hexdigest()

            for ticker in tickers:
                try:
                    daily_df = get_historical_data(
                        ticker,
                        (ny_today_dt - timedelta(days=130)).strftime("%Y-%m-%d"),
                        (ny_today_dt + timedelta(days=1)).strftime("%Y-%m-%d"),
                        "1d",
                        strict=True,
                    )
                    swing_res = evaluate_daily_swing(
                        daily_df,
                        completed_session=completed_session,
                        market_regime_bullish=regime["is_bullish"],
                        min_momentum_20d=float(swing_cfg.get("min_momentum_20d", 0.02)),
                        atr_period=int(config.RISK.get("atr_period", 14)),
                    )
                    pos = all_pos.get(ticker)
                    if swing_res["atr"] > 0:
                        brokers[ticker]._atr_cache[ticker] = swing_res["atr"]

                    action = "HOLD"
                    reason = swing_res["reason"]
                    if pos is not None and pos.get("shares", 0) > 0:
                        live_px = float(pos.get("current_price") or swing_res["price"] or 0.0)
                        trail_res = brokers[ticker]._update_trailing_stop(
                            ticker, live_px, entry_price=pos.get("avg_entry_price"),
                        )
                        fill_info = brokers[ticker].get_latest_buy_fill(ticker)
                        days_held = _trading_days_between(
                            calendar, fill_info["filled_at"] if fill_info else None, ny_today_str,
                        )
                        should_exit, exit_reason = check_swing_position_exit(
                            regime["is_bullish"],
                            days_held,
                            max_hold_trading_days=int(swing_cfg.get("max_hold_trading_days", 15)),
                            require_bull_regime=bool(swing_cfg.get("require_bull_regime", True)),
                        )
                        if should_exit and ticker not in pending_syms:
                            exit_res = brokers[ticker].eod_liquidate_all(reason=exit_reason)
                            action = "SELL"
                            reason = exit_reason
                            print("EXIT_STATUS " + json.dumps({"ticker": ticker, **exit_res}), flush=True)
                        elif trail_res:
                            reason = f"Trailing stop raised ${trail_res['old_stop']:.2f}->{trail_res['new_stop']:.2f}"
                    elif swing_res["eligible"] and ticker not in pending_syms:
                        candidates.append((swing_res["momentum_20d"], ticker, swing_res))

                    from analytics.decision_trace import record_swing_decision
                    from analytics.private_evidence import archive_payload
                    ev_bundle = record_swing_decision(
                        ticker, daily_df, completed_session, regime["is_bullish"], swing_res,
                        min_momentum_20d=float(swing_cfg.get("min_momentum_20d", 0.02)),
                        atr_period=int(config.RISK.get("atr_period", 14)),
                    )
                    decision_ev = {
                        "event": "swing_daily_v1",
                        "ticker": ticker,
                        "revision": ev_bundle["revision"],
                        "observed_at": ev_bundle["recorded_at"],
                        "completed_session": completed_session,
                        "status": swing_res["status"],
                        "eligible": swing_res["eligible"],
                        "action": action,
                        "reason": reason,
                        "config_sha256": swing_cfg_hash,
                    }
                    try:
                        decision_ev["evidence_sha256"] = archive_payload(ev_bundle, enqueue=False)
                    except Exception as exc:
                        decision_ev["evidence_error"] = type(exc).__name__
                    print("DECISION " + json.dumps(decision_ev, sort_keys=True), flush=True)

                    pos_str = f"{pos['shares']:.0f}sh" if pos else "none"
                    print(
                        f"  {ticker:<8} ${swing_res['price']:>7.2f} "
                        f"{('READY' if swing_res['eligible'] else swing_res['status']):<10} "
                        f"{swing_res['momentum_20d']:>+6.1%} ${swing_res['atr']:>7.2f} {pos_str:>12}"
                    )
                except Exception as exc:
                    logger.error("SWING_SCAN_ERROR ticker=%s error_type=%s", ticker, type(exc).__name__)
                    print(f"  {ticker:<8} ERROR: {type(exc).__name__}")

            # Rank and enter strongest qualified Multi-Day ATR swing setups up to sleeve cap
            if swing_cfg.get("enabled", True) and allow_swing_entries and can_trade_swing and candidates:
                candidates.sort(key=lambda item: item[0], reverse=True)
                max_pos = int(swing_cfg.get("max_positions", 5))
                swing_budget = equity * float(swing_cfg.get("allocation_pct", 0.29))
                slot_budget = swing_budget / max(max_pos, 1)
                sl_mult = float(config.BRACKET.get("stop_loss_atr_mult", 2.0))
                tp_mult = float(config.BRACKET.get("take_profit_atr_mult", 2.5))

                for _, sym, res in candidates:
                    if len(open_swing_syms) >= max_pos:
                        break
                    rem_swing = max(0.0, swing_budget - swing_exposure)
                    rem_total = max(0.0, equity * 0.99 - total_long_exposure)
                    cap_dollars = min(slot_budget, rem_swing, rem_total)
                    if cap_dollars < 500.0 or res["price"] <= 0 or res["atr"] <= 0:
                        break
                    atr_shares = rm.get_position_size_atr(equity, res["price"], res["atr"])
                    qty = min(atr_shares, int(cap_dollars // res["price"]))
                    if qty <= 0:
                        continue
                    receipt = brokers[sym].submit_bracket_buy(
                        qty=qty,
                        reason=res["reason"],
                        current_price=res["price"],
                        atr=res["atr"],
                        stop_loss_mult=sl_mult,
                        take_profit_mult=tp_mult,
                        ticker=sym,
                    )
                    if receipt and (receipt.get("order_id") or receipt.get("id")):
                        brokers[sym]._last_buy_time[sym] = datetime.now()
                        open_swing_syms.add(sym)
                        added_val = qty * res["price"]
                        swing_exposure += added_val
                        total_long_exposure += added_val
                        print("SWING_ENTRY " + json.dumps({"ticker": sym, "qty": qty, **receipt}, sort_keys=True), flush=True)
            elif candidates and not can_trade_swing:
                logger.info("Swing entries blocked by risk manager: %s", block_reason)

            try:
                from analytics.private_evidence import enqueue_pending
                enqueue_pending()
            except Exception as exc:
                logger.warning("Private replay batch enqueue failed (%s).", type(exc).__name__)

            # Portfolio summary
            try:
                refreshed = first_broker.get_account_info()
                all_pos = first_broker.get_all_positions()
                long_exp = sum(p["shares"] * p["current_price"] for p in all_pos.values())
                m_exp = sum(p["shares"] * p["current_price"] for s, p in all_pos.items() if s in macro_set)
                s_exp = sum(p["shares"] * p["current_price"] for s, p in all_pos.items() if s in swing_set)
                eq_val = max(float(refreshed["equity"]), 1.0)
                print(
                    f"\n  Equity: ${refreshed['equity']:,.2f} | "
                    f"Macro Core: ${m_exp:,.0f} ({m_exp/eq_val:.1%}) | "
                    f"Swing: ${s_exp:,.0f} ({s_exp/eq_val:.1%}) | "
                    f"Total Exposure: ${long_exp:,.0f} ({long_exp/eq_val:.1%}) | "
                    f"Cash: ${refreshed['cash']:,.2f}"
                )
            except Exception:
                pass

            if eod_liquidate:
                try:
                    clock = first_broker.get_clock()
                    if _is_near_market_close(clock, minutes_before=10) and not _eod_triggered:
                        _eod_triggered = True
                        for ticker in tickers:
                            brokers[ticker].eod_liquidate_all(reason="EOD_auto_close")
                except Exception as e:
                    logger.error(f"EOD liquidation check failed: {e}")

            mins_left = None
            try:
                clock = first_broker.get_clock()
                if clock and clock.is_open:
                    mins_left = max(0, int((clock.next_close - clock.timestamp).total_seconds() / 60))
                elif clock and not clock.is_open:
                    mins_left = 0
            except Exception:
                pass

            if mins_left is not None and mins_left > 0:
                print(f"  Market closes in: {mins_left} mins | Next scan: in {scan_interval_mins} minutes")
                sleep_secs = min(scan_interval_secs, max(1, (mins_left - 9) * 60)) if eod_liquidate else min(scan_interval_secs, max(15, mins_left * 60))
                time.sleep(sleep_secs)
            else:
                print("  Market status: CLOSED — session completed.")
                break

    except KeyboardInterrupt:
        print("\n  [INFO] Session interrupted by user (Ctrl+C).")
    finally:
        print("\n" + "=" * 60)
        print("  SESSION WRAP-UP")
        try:
            account = first_broker.get_account_info()
            print(f"  Final equity: ${account.get('equity', 0.0):,.2f}")
        except Exception:
            pass
        try:
            from analytics.reporting import run_report
            from scripts.reconcile_paper_account import PaperReader
            result, _ = run_report(
                reader=PaperReader(first_broker.api_key, first_broker.secret_key),
                since=session_start_time.isoformat(),
            )
            print("Fill-based measurement:", result["summary"]["status"])
        except Exception as e:
            print(f"  Performance metrics error: {e}")
        try:
            from analytics.private_evidence import flush
            remaining = flush(timeout=20.0)
            if remaining:
                logger.warning("Private replay flush left %d pending bundle(s) on local disk.", remaining)
        except Exception as exc:
            logger.warning("Private replay flush skipped (%s).", type(exc).__name__)
        print("=" * 60)


def view_logs() -> None:
    """
    Display recent live trading logs from outputs/trader.log.
    """
    log_file_path = os.path.join(OUTPUTS_DIR, "trader.log")
    if not os.path.exists(log_file_path):
        print("\n  [INFO] No trader.log file found in outputs directory yet.\n")
        return

    with open(log_file_path, "r", encoding="utf-8") as f:
        content = f.read()

    print("\n" + "=" * 60)
    print("  LIVE TRADING LOGS (outputs/trader.log)")
    print("=" * 60)
    # Print the last ~50 lines or full content
    lines = content.strip().split("\n")
    recent = lines[-60:] if len(lines) > 60 else lines
    print("\n".join(recent))
    print("=" * 60 + "\n")


# ======================================================================
# Entry point
# ======================================================================

def main() -> None:
    """
    Parse the command-line mode argument and dispatch to the
    appropriate runner.
    """
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else "backtest"

    if mode == "backtest":
        run_backtest()
    elif mode == "paper":
        run_paper()
    elif mode == "walkforward":
        run_walkforward()
    elif mode == "live":
        run_live()
    elif mode in ("status", "logs"):
        view_logs()
    else:
        print(f"Unknown mode: '{mode}'")
        print("Usage: python main.py [backtest|paper|walkforward|live|logs]")
        sys.exit(1)


if __name__ == "__main__":
    main()

