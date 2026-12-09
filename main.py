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


# ======================================================================
# LIVE TRADING MODE (ALPACA)
# ======================================================================

def run_live():
    _validate_credentials()

    import sys
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True)

    import time
    import subprocess
    from datetime import datetime, timedelta
    import config
    from broker.alpaca import AlpacaPaperBroker
    from data.fetcher import get_intraday_data, get_market_regime_data, get_historical_data
    from strategy.data_quality import completed_bars, daily_trend
    from strategy.indicators import add_all_indicators
    from risk.manager import RiskManager
    from strategy.signals import SignalGenerator
    from analytics.metrics import PerformanceEngine
    import pandas as pd

    # Suppress per-indicator log spam during live scans
    for noisy_logger in ["strategy.indicators", "data.fetcher"]:
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    rm = RiskManager(
        initial_balance=config.TRADING["initial_balance"],
        max_daily_loss_pct=config.RISK["max_daily_loss_pct"],
        max_trade_loss_pct=config.RISK["max_trade_loss_pct"],
        max_position_pct=config.RISK["max_position_pct"],
        cooldown_minutes=config.RISK["cooldown_minutes"],
        max_position_dollars=config.RISK.get("max_position_dollars", 2000.0),
        max_portfolio_heat_pct=config.RISK.get("max_portfolio_heat_pct", 0.60),
        atr_period=config.RISK.get("atr_period", 14),
        atr_multiplier_k=config.RISK.get("atr_multiplier_k", 2.0),
        risk_pct_per_trade=config.RISK.get("risk_pct_per_trade", 0.01),
    )
    sg = SignalGenerator(
        rm,
        **config.SIGNAL,
    )

    tickers = config.TRADING["tickers"]
    interval = config.TRADING.get("interval", "1h")
    lookback_intraday = config.TRADING.get("lookback_days_intraday", 30)
    brokers = {}
    for ticker in tickers:
        brokers[ticker] = AlpacaPaperBroker(
            api_key=config.ALPACA["api_key"],
            secret_key=config.ALPACA["secret_key"],
            base_url=config.ALPACA["base_url"],
            ticker=ticker,
            risk_manager=rm,
            signal_generator=sg,
            min_confidence=config.TRADING["min_confidence"],
            feed=config.ALPACA["feed"],
        )

    scan_interval_mins = config.TRADING.get("scan_interval_minutes", 15)
    scan_interval_secs = scan_interval_mins * 60

    print("=" * 60)
    print(f"  LIVE PAPER TRADING — {len(tickers)} tickers")
    print(f"  {', '.join(tickers)}")
    print(f"  Interval: {interval} | Confidence floor: {config.TRADING['min_confidence']}")
    print(f"  ATR sizing: k={config.RISK.get('atr_multiplier_k', 2.0)}, "
          f"risk/trade={config.RISK.get('risk_pct_per_trade', 0.01):.1%}")
    print(f"  Portfolio heat cap: {config.RISK.get('max_portfolio_heat_pct', 0.60):.0%}")
    print(f"  Bracket orders: SL={config.BRACKET.get('stop_loss_atr_mult', 1.5)}×ATR, "
          f"TP={config.BRACKET.get('take_profit_atr_mult', 3.0)}×ATR")
    print(f"  Checking every {scan_interval_mins} minutes")
    print("  Press Ctrl+C to stop")
    print("=" * 60)

    first_broker = brokers[tickers[0]]
    start_clock = first_broker.get_clock()
    if not _has_sufficient_trading_time(min_hours=0.25, clock=start_clock):
        logger.warning(
            "Exchange clock is closed, unavailable, or within 15 minutes of close. "
            "Live session skipped; no orders submitted."
        )
        return
    # Calendar is required for entry eligibility; exits remain independently managed.
    from zoneinfo import ZoneInfo
    _ny_tz = ZoneInfo("America/New_York")
    try:
        from alpaca.trading.requests import GetCalendarRequest
        ny_today = datetime.now(_ny_tz).date()
        calendar_rows = first_broker.client.get_calendar(GetCalendarRequest(
            start=ny_today - timedelta(days=lookback_intraday + 10), end=ny_today))
        calendar = [{'open': pd.Timestamp(str(r.date)+' '+str(r.open.time()), tz='America/New_York'),
                     'close': pd.Timestamp(str(r.date)+' '+str(r.close.time()), tz='America/New_York')}
                    for r in calendar_rows]
    except Exception:
        calendar = []
        logger.error('Exchange calendar unavailable: new entries blocked')
    account = first_broker.get_account_info()
    print(f"  Equity:       ${account['equity']:,.2f}")
    print(f"  Buying power: ${account['buying_power']:,.2f}\n")

    # Sync circuit breaker baseline to actual broker equity (not config hardcode)
    actual_equity = account.get("equity", config.TRADING["initial_balance"])
    rm.sync_day_start_balance(actual_equity)
    logger.info(f"Session started. Actual broker equity: ${actual_equity:,.2f}")

    # Track session start timestamp for filtering trade history to this session
    from datetime import timezone
    session_start_time = datetime.now(timezone.utc)

    # Performance engine for session wrap-up
    perf_engine = PerformanceEngine()

    _eod_triggered = False
    pending_exposure_dollars = 0.0  # Tracks BUY orders submitted this scan iteration

    try:
        while True:
            now = datetime.now().strftime("%H:%M:%S")
            pending_exposure_dollars = 0.0  # Reset each scan

            # Exit confirmation takes precedence over slow market-data requests.
            close_clock = first_broker.get_clock()
            if close_clock and close_clock.is_open:
                remaining = (close_clock.next_close-close_clock.timestamp).total_seconds()
                if remaining <= 10*60:
                    import json
                    for symbol in tickers:
                        result = brokers[symbol].eod_liquidate_all(reason="EOD_auto_close")
                        print('EXIT_STATUS ' + json.dumps({'ticker':symbol,**result}),flush=True)
                    time.sleep(20)
                    continue
            elif close_clock and not close_clock.is_open:
                break

            # --- Market regime check (SPY SMA-200) ---
            regime_cfg = getattr(config, "MARKET_REGIME", {})
            completed_dates=[r["close"].date().isoformat() for r in calendar if r["close"]<=datetime.now(timezone.utc)]
            completed_session=max(completed_dates) if completed_dates else None
            regime = get_market_regime_data(
                ticker=regime_cfg.get("ticker", "SPY"),
                sma_period=regime_cfg.get("sma_period", 200),
                completed_session=completed_session,
            )
            regime_str = "UNKNOWN" if regime["is_bullish"] is None else "BULL" if regime["is_bullish"] else "BEAR"

            print(f"\n[{now}] Scanning {len(tickers)} tickers... "
                  f"| SPY regime: {regime_str} "
                  f"(${regime['price']:.2f} vs SMA-200 ${regime['sma']:.2f})")
            print(f"  {'Ticker':<8} {'Price':>8} {'Signal':<6} "
                  f"{'Conf':>5} {'ATR':>8} {'Position':>12}")
            print(f"  {'-'*55}")

            action_alerts = []

            # Block new BUY entries if less than 90 minutes remain
            entry_clock = first_broker.get_clock()
            allow_new_entries = _should_allow_new_entries(
                min_hours_for_entries=1.5,
                clock=entry_clock,
            )
            if not allow_new_entries:
                logger.info(
                    "Late session (<90 min to close): blocking new BUY entries. "
                    "Existing positions managed by brackets."
                )

            for ticker in tickers:
                try:
                    # Fetch 5-minute intraday bars
                    df = get_intraday_data(
                        ticker, lookback_intraday, interval
                    )
                    raw_intraday_csv = df.to_csv()
                    data_as_of = datetime.now(timezone.utc)
                    df, bar_status = completed_bars(df, calendar, data_as_of, interval)
                    df = add_all_indicators(df) if not df.empty else df

                    # Multi-timeframe: check daily trend
                    daily_trend_bullish = None
                    daily_df = None
                    try:
                        ny_today = datetime.now(_ny_tz).date()
                        daily_df = get_historical_data(
                            ticker,
                            (ny_today - timedelta(days=50)).strftime("%Y-%m-%d"),
                            (ny_today + timedelta(days=1)).strftime("%Y-%m-%d"),
                            "1d", strict=True,
                        )
                        daily_trend_bullish = daily_trend(daily_df, completed_session)
                    except Exception:
                        logger.warning('Daily evidence unavailable for %s', ticker)
                    entry_allowed = (allow_new_entries and bar_status == 'FRESH'
                                     and daily_trend_bullish is not None
                                     and regime['is_bullish'] is not None)

                    from analytics.decision_trace import record_tick
                    tick, evidence = record_tick(brokers[ticker], df, dict(
                        market_regime_bullish=regime["is_bullish"],
                        daily_trend_bullish=daily_trend_bullish,
                        pending_exposure=pending_exposure_dollars,
                        allow_new_entries=entry_allowed,
                    ))
                    evidence['source_inputs']={'intraday_csv':raw_intraday_csv,
                        'daily_csv':daily_df.to_csv() if daily_df is not None else None,
                        'regime_csv':regime.get('bars_csv'),'provider':'yfinance',
                        'data_as_of':data_as_of.isoformat(),'completed_daily_session':completed_session,
                        'bar_status':bar_status,'interval':interval,
                        'calendar':[{'open':r['open'].isoformat(),'close':r['close'].isoformat()} for r in calendar]}
                    import json
                    proposals=evidence.get('proposed_orders',[])
                    action=tick.get('action','HOLD')
                    if proposals and any(p['acknowledged'] for p in proposals):
                        action='SELL' if proposals[-1]['method']=='broker.submit_sell' else 'BUY'
                    elif proposals:
                        action='ORDER_REJECTED'
                    event = {'event':'decision_v2','ticker':ticker,'revision':evidence['revision'],
                             'observed_at':evidence['recorded_at'],'bar_status':bar_status,
                             'daily_status':'UNKNOWN' if daily_trend_bullish is None else 'AVAILABLE',
                             'entry_allowed':entry_allowed,'signal':tick.get('signal'),
                             'action':action,'reason':tick.get('reason'),'proposed_orders':proposals,
                             'config_sha256':__import__('hashlib').sha256(json.dumps(evidence['config'],sort_keys=True).encode()).hexdigest()}
                    try:
                        from analytics.private_evidence import archive_payload
                        event['evidence_sha256'] = archive_payload(evidence, enqueue=False)
                    except Exception as exc:
                        event['evidence_error'] = type(exc).__name__
                    print('DECISION ' + json.dumps(event,sort_keys=True), flush=True)

                    # Track pending exposure for subsequent tickers in this scan
                    if tick.get("action") == "BUY":
                        order_value = tick.get("order_value", 0.0)
                        pending_exposure_dollars += order_value
                        logger.info(
                            f"Pending exposure updated: +${order_value:.0f} "
                            f"(total pending: ${pending_exposure_dollars:.0f})"
                        )

                    price = tick.get("price", 0)
                    signal = tick.get("signal", "HOLD")
                    confidence = tick.get("confidence", 0)
                    position = tick.get("position")
                    pos_str = (f"{position['shares']:.0f}sh"
                                if position else "none")

                    # ATR value for display
                    atr_val = float(df["ATR_14"].iloc[-1]) if "ATR_14" in df.columns else 0.0

                    print(f"  {ticker:<8} ${price:>7.2f} "
                          f"{signal:<6} {confidence:>5.2f} "
                          f"${atr_val:>7.2f} "
                          f"{pos_str:>12}")

                    if signal in ("BUY", "SELL"):
                        action_alerts.append(
                            f"{ticker}:{signal}@${price:.2f}"
                        )

                except Exception as e:
                    logger.error('DECISION_ERROR ticker=%s error_type=%s', ticker, type(e).__name__)
                    print(f"  {ticker:<8} ERROR: {type(e).__name__}")
                    continue

            try:
                from analytics.private_evidence import enqueue_pending
                enqueue_pending()
            except Exception as exc:
                logger.warning("Private replay batch enqueue failed (%s).", type(exc).__name__)

            # Portfolio summary
            try:
                account = first_broker.get_account_info()
                all_pos = first_broker.get_all_positions()
                long_exposure = sum(
                    p["shares"] * p["current_price"] for p in all_pos.values()
                )
                heat_pct = (long_exposure / account["equity"] * 100
                            if account["equity"] > 0 else 0)
                print(f"\n  Equity: ${account['equity']:,.2f} | "
                      f"Long exposure: ${long_exposure:,.0f} ({heat_pct:.1f}%) | "
                      f"Cash: ${account['cash']:,.2f}")
            except Exception:
                pass

            # EOD force-close: liquidate all positions 10 minutes before market close
            try:
                clock = first_broker.get_clock()
                if _is_near_market_close(clock, minutes_before=10) and not _eod_triggered:
                    _eod_triggered = True
                    logger.warning("EOD LIQUIDATION TRIGGERED — market closes in <10 minutes")
                    for ticker in tickers:
                        eod_result = brokers[ticker].eod_liquidate_all(
                            reason="EOD_auto_close"
                        )
                        if eod_result["position_closed"]:
                            logger.warning(
                                f"EOD closed {eod_result['qty_closed']}sh {ticker}"
                            )
            except Exception as e:
                logger.error(f"EOD liquidation check failed: {e}")

            # Market close countdown
            mins_left = None
            try:
                clock = first_broker.get_clock()
                if clock and clock.is_open:
                    mins_left = max(0, int((clock.next_close - clock.timestamp).total_seconds() / 60))
                elif clock and not clock.is_open:
                    mins_left = 0
            except Exception:
                pass

            if mins_left is None:
                try:
                    import zoneinfo
                    tz_et = zoneinfo.ZoneInfo("America/New_York")
                    now_et = datetime.now(tz_et)
                    close_et = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
                    open_et = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
                    if open_et <= now_et <= close_et and now_et.weekday() < 5:
                        mins_left = max(0, int((close_et - now_et).total_seconds() / 60))
                    else:
                        mins_left = 0
                except Exception:
                    pass

            if mins_left is not None and mins_left > 0:
                print(f"  Market closes in: {mins_left} mins")
                print(f"  Next scan:        in {scan_interval_mins} minutes")
                # Windows popup for any BUY/SELL (Windows desktop only)
                if action_alerts and sys.platform.startswith("win"):
                    try:
                        alert_text = ' | '.join(action_alerts)
                        cmd_str = f'Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.MessageBox]::Show("{alert_text}", "AutoTrader Alert")'
                        subprocess.Popen(['powershell', '-command', cmd_str])
                    except Exception:
                        pass
                time.sleep(min(scan_interval_secs, max(1, (mins_left - 9) * 60)))
            else:
                next_open_str = ""
                try:
                    if clock and clock.next_open:
                        next_open_str = f" (Next open: {clock.next_open.strftime('%Y-%m-%d %H:%M %Z')})"
                except Exception:
                    pass
                print(f"  Market status:    CLOSED{next_open_str} — session completed.")
                break

    except KeyboardInterrupt:
        print("\n  [INFO] Session interrupted by user (Ctrl+C).")
    finally:
        print("\n" + "=" * 60)
        print("  SESSION WRAP-UP")
        live_eq = None
        try:
            account = first_broker.get_account_info()
            live_eq = account.get("equity")
            print(f"  Final equity: ${live_eq:,.2f}")
        except Exception:
            pass

        # Generate performance metrics
        try:
            from analytics.reporting import run_report
            from scripts.reconcile_paper_account import PaperReader
            result, _ = run_report(reader=PaperReader(first_broker.api_key, first_broker.secret_key),
                                   since=session_start_time.isoformat())
            print("Fill-based measurement:", result['summary']['status'])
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

