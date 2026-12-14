import os

# Optionally load environment variables from .env file if python-dotenv is installed
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# config.py -- Single source of truth for ALL trading bot settings.
#
# Edit the values below to configure the bot.
# No code changes needed elsewhere -- every module reads from here.
# ---------------------------------------------------------------

TRADING = {
    "ticker": "NVDA",                  # primary asset / default fallback
    "tickers": [
        "NVDA", "AAPL", "MSFT", "TSLA", "AMZN",
        "GOOGL", "META", "AMD", "NFLX", "CRM",
        "JPM", "GS", "BAC", "V", "MA",
        "LLY", "UNH", "JNJ", "PG", "XOM"
    ],
    "strategy_mode": "core_plus_swing",
    "eod_liquidate": False,            # Multi-day swings & Macro ETFs hold overnight cleanly
    "interval": "1h",                  # Legacy intraday fallback / indicator interval
    "interval_daily": "1d",            # daily bars for Macro Core & Multi-Day Swing
    "initial_balance": 100000.0,
    "min_confidence": 0.70,
    "lookback_days": 60,
    "lookback_days_intraday": 30,
    "scan_interval_minutes": 15,
}

MACRO_CORE = {
    "enabled": True,
    "allocation_pct": 0.70,
    "etfs": ["SPY", "QQQ", "IWM", "EFA", "GLD", "TLT", "IEF", "SHY"],
    "m2_weight": 0.50,
    "paa_weight": 0.50,
    "m2_sma": 150,
    "paa_sma": 126,
    "paa_vol_cap": 0.14,
    "min_rebalance_dollars": 500.0,
    "rebalance_drift_pct": 0.025,
}

SWING = {
    "enabled": True,
    "allocation_pct": 0.29,            # Leaves ~1% unallocated cash buffer with 70% Macro Core
    "max_positions": 5,
    "min_momentum_20d": 0.02,
    "max_hold_trading_days": 15,
    "require_bull_regime": True,
}

SIGNAL = {
    "rsi_oversold": 37.0,              # Dip entry fallback threshold
    "rsi_overbought": 70.0,            # Momentum exhaustion / take-profit threshold
    "rsi_momentum_min": 40.0,          # Pure momentum corridor minimum
    "rsi_momentum_max": 65.0,          # Pure momentum corridor maximum
    "require_confirmation": False,
    "adx_min": 20.0,                   # Calibrated 24.0 -> 20.0: prevents blocking healthy 1h consolidations
    "adx_period": 14,                  # standard lookback for ADX calculation
}

RISK = {
    "max_daily_loss_pct": 0.05,
    "max_trade_loss_pct": 0.05,        # loosened 4%→5%: fewer premature stop-outs
    "max_position_pct": 0.06,          # 6% per swing trade (~29% sleeve / 5 slots)
    "max_position_dollars": 6000.0,    # $6000 per swing trade
    "cooldown_minutes": 5,             # reduced 15→5 min: re-enter much faster after stop-loss
    "max_portfolio_heat_pct": 0.60,    # max 60% of equity in risk-asset swing exposure
    # ATR-based position sizing
    "atr_period": 14,
    "atr_multiplier_k": 2.0,          # denominator multiplier for ATR sizing
    "risk_pct_per_trade": 0.01,        # risk 1% of equity per trade via ATR
}

BRACKET = {
    "stop_loss_atr_mult": 2.0,        # 2× daily ATR initial stop
    "take_profit_atr_mult": 2.5,      # 2.5× daily ATR profit target
    "trailing_activation_atr": 1.0,   # begin ratcheting broker stop once +1×ATR in profit
    "trailing_stop_atr_mult": 2.0,    # trail 2×ATR behind current price via replace_order_by_id
}

MARKET_REGIME = {
    "ticker": "SPY",                   # broad market trend filter
    "sma_period": 200,                 # 200-day SMA for regime detection
}

ALERTS = {
    "telegram_token": os.getenv("TELEGRAM_BOT_TOKEN", ""),
    "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", ""),
    "enabled": False,
}

BACKTEST = {
    "start_date": "2024-01-01",
    "end_date": "2025-01-01",
    "interval": "1d",
}

WALK_FORWARD = {
    "start_date": "2023-01-01",
    "end_date": "2025-01-01",          # 2 years gives a good number of windows
    "train_months": 6,
    "test_months": 3,
}

ALPACA = {
    "api_key": os.getenv("ALPACA_API_KEY"),
    "secret_key": os.getenv("ALPACA_SECRET_KEY"),
    "base_url": "https://paper-api.alpaca.markets",
    "feed": "iex",
}