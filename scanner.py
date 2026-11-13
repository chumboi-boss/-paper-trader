"""Market scanner: looks at the liquid USDT tokens on Binance, scores them from recent price action,
and flags which look like the best setups and which to avoid. Plain Python, no Flask.
These are rules applied to PAST prices. They are not predictions."""

import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from prices import get_market, get_book, get_klines
from strategies import rsi

MIN_VOLUME_USD = 10_000_000   # tokens trading less than this per day are ignored
MAX_DEEP = 60                 # how many of the most-traded tokens get a full analysis
SCAN_INTERVAL = 300           # seconds between scans

# Reasons to avoid a token
MAX_SPREAD_PCT = 0.15         # wide spread = expensive to trade
MAX_HOURLY_VOL = 3.5          # average hourly swing (%), above this is extremely volatile
CRASH_PCT = -8.0              # already falling hard over 24h
PUMP_PCT = 35.0               # already pumped a lot over 24h, risky to chase
OVERBOUGHT_RSI = 80

STABLE_BASES = {
    "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "USDE", "USD1", "PYUSD",
    "AEUR", "EUR", "XUSD", "BFUSD", "USDS", "RLUSD",
}

_scan = {"ts": 0, "tokens": [], "picks": [], "avoid": [], "universe": 0}
_lock = threading.Lock()


def _analyze(row):
    candles = get_klines(row["symbol"], "1h", 100)
    if len(candles) < 80:
        return None

    price = row["price"]
    series = [c["close"] for c in candles[:-1]] + [price]

    ret_6h = (series[-1] / series[-7] - 1) * 100
    ret_24h = (series[-1] / series[-25] - 1) * 100
    ret_72h = (series[-1] / series[-73] - 1) * 100
    sma24 = sum(series[-24:]) / 24
    sma72 = sum(series[-72:]) / 72

    window = series[-73:]
    hourly = [(window[i] / window[i - 1] - 1) * 100 for i in range(1, len(window))]
    vol = statistics.pstdev(hourly)
    rsi_value = rsi(series)

    bid, ask = row["bid"], row["ask"]
    spread = (ask - bid) / ask * 100 if ask > 0 and bid > 0 else 0.0
    change_24h = row["change_24h"]

    trend_up = price > sma24 > sma72
    below_sma24 = price < sma24

    reasons = []
    if spread > MAX_SPREAD_PCT:
        reasons.append(f"Wide spread ({spread:.2f}%)")
    if change_24h <= CRASH_PCT:
        reasons.append(f"Crashing ({change_24h:+.1f}% in 24h)")
    if vol > MAX_HOURLY_VOL:
        reasons.append(f"Extreme volatility ({vol:.1f}% per hour)")
    if change_24h >= PUMP_PCT:
        reasons.append(f"Already pumped ({change_24h:+.1f}% in 24h), risky to chase")
    if rsi_value is not None and rsi_value >= OVERBOUGHT_RSI:
        reasons.append(f"Overbought (RSI {rsi_value:.0f})")
    if price < sma72 and ret_24h < 0:
        reasons.append("Downtrend")

    momentum = 0.6 * ret_24h + 0.4 * (ret_72h / 3)
    score = momentum / max(vol, 0.3)

    if reasons:
        status = "avoid"
    elif trend_up and ret_24h > 1.0 and (rsi_value is None or rsi_value < 75):
        status = "pick"
    else:
        status = "neutral"

    why = ""
    if status == "pick":
        why = (f"Uptrend (above its 24h and 72h averages), {ret_24h:+.1f}% in 24h, "
               f"volatility {vol:.1f}% per hour")

    return {
        "symbol": row["symbol"],
        "base": row["base"],
        "price": price,
        "change_24h": change_24h,
        "volume_usd": row["volume_usd"],
        "spread": spread,
        "ret_6h": ret_6h,
        "ret_24h": ret_24h,
        "ret_72h": ret_72h,
        "vol": vol,
        "rsi": rsi_value,
        "trend_up": trend_up,
        "below_sma24": below_sma24,
        "score": score,
        "status": status,
        "reasons": reasons,
        "why": why,
    }


def _safe_analyze(row):
    try:
        return _analyze(row)
    except Exception as error:
        print(f"Scan error for {row['symbol']}: {error}")
        return None


def run_scan():
    """Scans the market and stores the result. Does nothing if a scan is already running."""
    global _scan
    if not _lock.acquire(blocking=False):
        return
    try:
        market = get_market()
        book = get_book()
        if not market:
            return

        rows = []
        universe = 0
        for symbol, t in market.items():
            base = symbol[:-4]
            if base in STABLE_BASES:
                continue
            if 0.97 < t["price"] < 1.03 and abs(t["change_24h"]) < 0.5:
                continue  # behaves like a stablecoin
            universe += 1
            if t["volume_usd"] < MIN_VOLUME_USD:
                continue
            quote = book.get(symbol)
            rows.append({
                **t,
                "symbol": symbol,
                "base": base,
                "bid": quote[0] if quote else 0.0,
                "ask": quote[1] if quote else 0.0,
            })

        rows.sort(key=lambda r: r["volume_usd"], reverse=True)
        rows = rows[:MAX_DEEP]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = [r for r in pool.map(_safe_analyze, rows) if r]

        tokens = sorted(results, key=lambda t: t["score"], reverse=True)
        picks = [t for t in tokens if t["status"] == "pick"]
        avoid = [t for t in tokens if t["status"] == "avoid"]
        avoid.sort(key=lambda t: (-len(t["reasons"]), t["ret_24h"]))

        _scan = {
            "ts": int(time.time()),
            "tokens": tokens,
            "picks": picks,
            "avoid": avoid,
            "universe": universe,
        }
        print(f"Scan done: {len(tokens)} analysed, {len(picks)} picks, {len(avoid)} to avoid.")
    finally:
        _lock.release()


def get_scan(block_if_empty=False):
    """Returns the latest scan. If none exists yet and block_if_empty is True, scans now."""
    if _scan["ts"] == 0 and block_if_empty:
        run_scan()
    return _scan


def scan_loop():
    while True:
        try:
            run_scan()
        except Exception as error:
            print(f"Scanner error: {error}")
        time.sleep(SCAN_INTERVAL)


def start_scanner():
    thread = threading.Thread(target=scan_loop, daemon=True)
    thread.start()
    print("Market scanner started.")