"""Trading strategies and the backtester. Plain Python, nothing from Flask in here."""

BOT_FEE = 0.001     # 0.1% per buy and per sell, like a normal exchange
MIN_TRADE = 10.0    # a bot will not place a buy smaller than this (USD)


def sma(values, n):
    """Simple moving average of the last n values."""
    return sum(values[-n:]) / n


def rsi(closes, period=14):
    """Relative Strength Index (0-100). Low = oversold, high = overbought."""
    if len(closes) < period + 1:
        return None

    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    avg_gain = sum(max(d, 0) for d in deltas[:period]) / period
    avg_loss = sum(max(-d, 0) for d in deltas[:period]) / period

    for d in deltas[period:]:
        avg_gain = (avg_gain * (period - 1) + max(d, 0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0)) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - 100 / (1 + rs)


def signal_sma_cross(closes):
    """Buy when the fast average crosses above the slow one, sell when it crosses below."""
    fast, slow = 10, 30
    if len(closes) < slow + 1:
        return None

    fast_now, slow_now = sma(closes, fast), sma(closes, slow)
    previous = closes[:-1]
    fast_before, slow_before = sma(previous, fast), sma(previous, slow)

    if fast_before <= slow_before and fast_now > slow_now:
        return "buy"
    if fast_before >= slow_before and fast_now < slow_now:
        return "sell"
    return None


def signal_rsi(closes):
    """Buy when oversold (RSI below 30), sell when overbought (RSI above 70)."""
    value = rsi(closes[-200:])
    if value is None:
        return None
    if value < 30:
        return "buy"
    if value > 70:
        return "sell"
    return None


STRATEGIES = {
    "sma_cross": {
        "label": "Trend following (SMA 10/30 crossover)",
        "short": "SMA crossover",
        "description": "Buys when the short-term average price (last 10 candles) rises above the "
                       "long-term average (last 30). Sells when it falls back below. "
                       "Tries to ride trends, but struggles when the market moves sideways.",
        "fn": signal_sma_cross,
    },
    "rsi": {
        "label": "Dip buying (RSI 30/70)",
        "short": "RSI",
        "description": "Buys when the price looks oversold (RSI below 30) and sells when it looks "
                       "overbought (RSI above 70). Tries to buy dips, but struggles in strong downtrends.",
        "fn": signal_rsi,
    },
}

STRATEGIES["auto"] = {
    "label": "🌐 Auto-pick: scans the whole market",
    "short": "Auto-pick",
    "description": "Scans every liquid token on the exchange, buys the one with the best risk-adjusted "
                   "momentum that isn't flagged as risky, and sells when it hits your stop loss or take "
                   "profit, falls out of its uptrend, or gets flagged. For this strategy the coin and "
                   "timeframe above are ignored. It holds one token at a time and can't be backtested "
                   "yet, so start small.",
    "fn": None,
}


def run_backtest(candles, strategy, capital, invest_pct, stop_loss_pct, take_profit_pct):
    """Replays a strategy over past candles with the given starting capital.
    Returns a dict of results, or None if there is too little data.
    Assumes trades happen at the close of a candle, with a 0.1% fee on every buy and sell."""
    candles = candles[:-1]  # drop the candle that is still forming
    if len(candles) < 60:
        return None

    fn = STRATEGIES[strategy]["fn"]
    cash = capital
    qty = 0.0
    entry = 0.0
    spent = 0.0
    closes = []
    trades = []
    peak_profit = 0.0
    max_drop = 0.0

    def close_position(price, when, reason):
        nonlocal cash, qty, entry, spent
        proceeds = qty * price
        proceeds -= proceeds * BOT_FEE
        cash += proceeds
        trades.append({
            "time": when, "reason": reason,
            "entry": entry, "exit": price, "profit": proceeds - spent,
        })
        qty = 0.0
        entry = 0.0
        spent = 0.0

    for c in candles:
        # 1) stop loss / take profit for a position opened on an earlier candle
        if qty > 0:
            stop = entry * (1 - stop_loss_pct / 100) if stop_loss_pct > 0 else None
            target = entry * (1 + take_profit_pct / 100) if take_profit_pct > 0 else None
            if stop is not None and c["low"] <= stop:
                close_position(stop, c["time"], "Stop loss")
            elif target is not None and c["high"] >= target:
                close_position(target, c["time"], "Take profit")

        # 2) the strategy decides at the close of the candle
        closes.append(c["close"])
        price = c["close"]
        signal = fn(closes)

        if signal == "buy" and qty == 0:
            spend = round(cash * invest_pct / 100, 2)
            if spend >= MIN_TRADE:
                qty = (spend - spend * BOT_FEE) / price
                cash -= spend
                entry = price
                spent = spend
        elif signal == "sell" and qty > 0:
            close_position(price, c["time"], "Strategy sell signal")

        # 3) track the biggest drop from a profit peak
        profit_now = cash + qty * price - capital
        peak_profit = max(peak_profit, profit_now)
        max_drop = max(max_drop, peak_profit - profit_now)

    final_price = candles[-1]["close"]
    open_position = None
    if qty > 0:
        value = qty * final_price
        open_position = {"entry": entry, "value": value, "profit": value - spent}

    final_value = cash + qty * final_price
    wins = len([t for t in trades if t["profit"] > 0])
    hold_return = (final_price / candles[0]["close"] - 1) * 100

    return {
        "final_value": final_value,
        "total_profit": final_value - capital,
        "total_return": (final_value - capital) / capital * 100,
        "hold_profit": capital * hold_return / 100,
        "hold_return": hold_return,
        "trade_count": len(trades),
        "wins": wins,
        "win_rate": (wins / len(trades) * 100) if trades else 0.0,
        "max_drop": max_drop,
        "max_drop_pct": max_drop / capital * 100,
        "days": (candles[-1]["time"] - candles[0]["time"]) / 86400,
        "candles": len(candles),
        "open_position": open_position,
        "trades": trades[-25:][::-1],  # the 25 most recent, newest first
    }