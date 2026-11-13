import json
import re
import time
import requests

# The popular coins shown on the Markets page (Binance-style symbol : display name)
SYMBOLS = {
    "BTCUSDT": "Bitcoin",
    "ETHUSDT": "Ethereum",
    "BNBUSDT": "BNB",
    "SOLUSDT": "Solana",
    "XRPUSDT": "XRP",
    "DOGEUSDT": "Dogecoin",
}

# Chart / bot timeframes
INTERVALS = ["15m", "1h", "4h", "1d"]

# Which exchanges to take market data from, in order of preference.
# The site tries them in this order and sticks with whichever one works.
# To prefer another one, reorder the list. To switch one off, delete its name.
PROVIDER_ORDER = ["binance", "okx", "bybit", "kucoin", "gate", "bitget"]

HOSTS = {
    "binance": [
        "https://api.binance.com",
        "https://api1.binance.com",
        "https://api2.binance.com",
        "https://api3.binance.com",
        "https://api4.binance.com",
        "https://data-api.binance.vision",
    ],
    "okx": ["https://www.okx.com", "https://aws.okx.com"],
    "bybit": ["https://api.bybit.com", "https://api.bytick.com"],
    "kucoin": ["https://api.kucoin.com"],
    "gate": ["https://api.gateio.ws"],
    "bitget": ["https://api.bitget.com"],
}

INTERVAL_SECONDS = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}

# Any token that trades against USDT
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9]{2,15}USDT$")

DOWN_SECONDS = 60   # after an exchange fails, skip it for this long

_cache = {"time": 0, "data": {}}
_full = {"time": 0, "data": {}}
_kline_cache = {}
_state = {"active": None}
_down_until = {}
_good_host = {}
_last_log = {}


class ProviderDown(Exception):
    """An exchange could not be reached at all."""


def _log_once(key, message):
    """Prints a message at most once every 30 seconds per key, so the Run panel stays readable."""
    now = time.time()
    if now - _last_log.get(key, 0) > 30:
        _last_log[key] = now
        print(message)


def _hosts_for(provider):
    hosts = HOSTS[provider]
    good = _good_host.get(provider)
    if good in hosts:
        return [good] + [h for h in hosts if h != good]
    return list(hosts)


def _get(provider, path, params=None, timeout=(3, 8)):
    """Returns the JSON answer, or None if the exchange says the request itself was wrong
    (for example an unknown token). Raises ProviderDown if the exchange can't be reached."""
    deadline = time.time() + 12
    last_error = None

    for host in _hosts_for(provider):
        if time.time() > deadline:
            break
        try:
            response = requests.get(host + path, params=params, timeout=timeout)
        except requests.RequestException as error:
            last_error = error
            continue

        if response.status_code in (400, 404):
            return None
        if response.status_code != 200:
            last_error = f"HTTP {response.status_code}"
            continue

        try:
            data = response.json()
        except ValueError as error:
            last_error = error
            continue

        _good_host[provider] = host
        return data

    raise ProviderDown(str(last_error))


def _candle(ts, o, h, l, c):
    return {"time": int(ts), "open": float(o), "high": float(h), "low": float(l), "close": float(c)}


# ================================================================ Binance
def _binance_tickers(symbols):
    params = {"symbols": json.dumps(symbols, separators=(",", ":"))} if symbols else None
    items = _get("binance", "/api/v3/ticker/24hr", params, timeout=(3, 20))
    if not items:
        return None

    out = {}
    for item in items:
        symbol = item["symbol"]
        if not SYMBOL_PATTERN.match(symbol):
            continue
        price = float(item["lastPrice"])
        if price <= 0:
            continue
        out[symbol] = {
            "price": price,
            "change_24h": float(item["priceChangePercent"]),
            "volume_usd": float(item["quoteVolume"]),
            "bid": float(item["bidPrice"]),
            "ask": float(item["askPrice"]),
        }
    return out


def _binance_quote(symbol):
    data = _get("binance", "/api/v3/ticker/bookTicker", {"symbol": symbol}, timeout=(3, 5))
    if not data:
        return None
    return {"bid": float(data["bidPrice"]), "ask": float(data["askPrice"])}


def _binance_klines(symbol, interval, limit):
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    rows = _get("binance", "/api/v3/klines", params, timeout=(3, 10))
    if not rows:
        return None
    return [_candle(int(r[0]) // 1000, r[1], r[2], r[3], r[4]) for r in rows]


# ================================================================ OKX
OKX_BARS = {"15m": "15m", "1h": "1H", "4h": "4H", "1d": "1D"}


def _okx_id(symbol):
    return symbol[:-4] + "-USDT"


def _okx_tickers(symbols):
    data = _get("okx", "/api/v5/market/tickers", {"instType": "SPOT"}, timeout=(3, 15))
    if not data or data.get("code") != "0":
        return None

    out = {}
    for item in data["data"]:
        inst = item["instId"]
        if not inst.endswith("-USDT"):
            continue
        symbol = inst.replace("-", "")
        if not SYMBOL_PATTERN.match(symbol):
            continue
        price = float(item["last"] or 0)
        if price <= 0:
            continue
        open_24h = float(item["open24h"] or 0)
        out[symbol] = {
            "price": price,
            "change_24h": (price / open_24h - 1) * 100 if open_24h > 0 else 0.0,
            "volume_usd": float(item["volCcy24h"] or 0),
            "bid": float(item["bidPx"] or 0),
            "ask": float(item["askPx"] or 0),
        }
    return out


def _okx_quote(symbol):
    data = _get("okx", "/api/v5/market/ticker", {"instId": _okx_id(symbol)}, timeout=(3, 5))
    if not data or data.get("code") != "0" or not data.get("data"):
        return None
    item = data["data"][0]
    bid, ask = float(item["bidPx"] or 0), float(item["askPx"] or 0)
    if bid <= 0 or ask <= 0:
        return None
    return {"bid": bid, "ask": ask}


def _okx_klines(symbol, interval, limit):
    bar = OKX_BARS[interval]
    inst = _okx_id(symbol)

    params = {"instId": inst, "bar": bar, "limit": min(limit, 300)}
    data = _get("okx", "/api/v5/market/candles", params, timeout=(3, 10))
    if not data or data.get("code") != "0" or not data.get("data"):
        return None
    rows = list(data["data"])  # newest first

    # Longer history (used by backtests) comes in pages of 100, going back in time
    pages = 0
    while len(rows) < limit and pages < 15:
        pages += 1
        params = {"instId": inst, "bar": bar, "after": rows[-1][0], "limit": min(100, limit - len(rows))}
        more = _get("okx", "/api/v5/market/history-candles", params, timeout=(3, 10))
        if not more or more.get("code") != "0" or not more.get("data"):
            break
        rows.extend(more["data"])

    candles = [_candle(int(r[0]) // 1000, r[1], r[2], r[3], r[4]) for r in rows]
    candles.sort(key=lambda c: c["time"])
    return candles[-limit:]


# ================================================================ Bybit
BYBIT_INTERVALS = {"15m": "15", "1h": "60", "4h": "240", "1d": "D"}


def _bybit_ok(data):
    return bool(data) and data.get("retCode") == 0 and bool(data.get("result"))


def _bybit_tickers(symbols):
    data = _get("bybit", "/v5/market/tickers", {"category": "spot"}, timeout=(3, 15))
    if not _bybit_ok(data):
        return None

    out = {}
    for item in data["result"]["list"]:
        symbol = item["symbol"]
        if not SYMBOL_PATTERN.match(symbol):
            continue
        price = float(item["lastPrice"] or 0)
        if price <= 0:
            continue
        out[symbol] = {
            "price": price,
            "change_24h": float(item["price24hPcnt"] or 0) * 100,
            "volume_usd": float(item["turnover24h"] or 0),
            "bid": float(item["bid1Price"] or 0),
            "ask": float(item["ask1Price"] or 0),
        }
    return out


def _bybit_quote(symbol):
    params = {"category": "spot", "symbol": symbol}
    data = _get("bybit", "/v5/market/tickers", params, timeout=(3, 5))
    if not _bybit_ok(data) or not data["result"]["list"]:
        return None
    item = data["result"]["list"][0]
    bid, ask = float(item["bid1Price"] or 0), float(item["ask1Price"] or 0)
    if bid <= 0 or ask <= 0:
        return None
    return {"bid": bid, "ask": ask}


def _bybit_klines(symbol, interval, limit):
    params = {
        "category": "spot", "symbol": symbol,
        "interval": BYBIT_INTERVALS[interval], "limit": min(limit, 1000),
    }
    data = _get("bybit", "/v5/market/kline", params, timeout=(3, 10))
    if not _bybit_ok(data) or not data["result"]["list"]:
        return None
    rows = data["result"]["list"]  # newest first
    return [_candle(int(r[0]) // 1000, r[1], r[2], r[3], r[4]) for r in reversed(rows)]


# ================================================================ KuCoin
KUCOIN_TYPES = {"15m": "15min", "1h": "1hour", "4h": "4hour", "1d": "1day"}


def _kucoin_id(symbol):
    return symbol[:-4] + "-USDT"


def _kucoin_ok(data):
    return bool(data) and data.get("code") == "200000" and bool(data.get("data"))


def _kucoin_tickers(symbols):
    data = _get("kucoin", "/api/v1/market/allTickers", timeout=(3, 15))
    if not _kucoin_ok(data):
        return None

    out = {}
    for item in data["data"]["ticker"]:
        name = item.get("symbol") or ""
        if not name.endswith("-USDT"):
            continue
        symbol = name.replace("-", "")
        if not SYMBOL_PATTERN.match(symbol):
            continue
        price = float(item.get("last") or 0)
        if price <= 0:
            continue
        out[symbol] = {
            "price": price,
            "change_24h": float(item.get("changeRate") or 0) * 100,
            "volume_usd": float(item.get("volValue") or 0),
            "bid": float(item.get("buy") or 0),    # KuCoin's "buy" is the best bid
            "ask": float(item.get("sell") or 0),   # and "sell" is the best ask
        }
    return out


def _kucoin_quote(symbol):
    params = {"symbol": _kucoin_id(symbol)}
    data = _get("kucoin", "/api/v1/market/orderbook/level1", params, timeout=(3, 5))
    if not _kucoin_ok(data):
        return None
    item = data["data"]
    bid, ask = float(item.get("bestBid") or 0), float(item.get("bestAsk") or 0)
    if bid <= 0 or ask <= 0:
        return None
    return {"bid": bid, "ask": ask}


def _kucoin_klines(symbol, interval, limit):
    end = int(time.time())
    start = end - limit * INTERVAL_SECONDS[interval]
    params = {
        "symbol": _kucoin_id(symbol), "type": KUCOIN_TYPES[interval],
        "startAt": start, "endAt": end,
    }
    data = _get("kucoin", "/api/v1/market/candles", params, timeout=(3, 10))
    if not _kucoin_ok(data):
        return None
    # KuCoin rows are [time, open, close, high, low, volume, turnover]
    candles = [_candle(r[0], r[1], r[3], r[4], r[2]) for r in data["data"]]
    candles.sort(key=lambda c: c["time"])
    return candles[-limit:]


# ================================================================ Gate.io
def _gate_id(symbol):
    return symbol[:-4] + "_USDT"


def _gate_tickers(symbols):
    items = _get("gate", "/api/v4/spot/tickers", timeout=(3, 15))
    if not isinstance(items, list) or not items:
        return None

    out = {}
    for item in items:
        pair = item.get("currency_pair") or ""
        if not pair.endswith("_USDT"):
            continue
        symbol = pair.replace("_", "")
        if not SYMBOL_PATTERN.match(symbol):
            continue
        price = float(item.get("last") or 0)
        if price <= 0:
            continue
        out[symbol] = {
            "price": price,
            "change_24h": float(item.get("change_percentage") or 0),
            "volume_usd": float(item.get("quote_volume") or 0),
            "bid": float(item.get("highest_bid") or 0),
            "ask": float(item.get("lowest_ask") or 0),
        }
    return out


def _gate_quote(symbol):
    items = _get("gate", "/api/v4/spot/tickers", {"currency_pair": _gate_id(symbol)}, timeout=(3, 5))
    if not isinstance(items, list) or not items:
        return None
    item = items[0]
    bid, ask = float(item.get("highest_bid") or 0), float(item.get("lowest_ask") or 0)
    if bid <= 0 or ask <= 0:
        return None
    return {"bid": bid, "ask": ask}


def _gate_klines(symbol, interval, limit):
    params = {"currency_pair": _gate_id(symbol), "interval": interval, "limit": min(limit, 1000)}
    rows = _get("gate", "/api/v4/spot/candlesticks", params, timeout=(3, 10))
    if not isinstance(rows, list) or not rows:
        return None
    # Gate rows are [time, quote volume, close, high, low, open, base volume, closed]
    candles = [_candle(r[0], r[5], r[3], r[4], r[2]) for r in rows]
    candles.sort(key=lambda c: c["time"])
    return candles


# ================================================================ Bitget
BITGET_GRANULARITY = {"15m": "15min", "1h": "1h", "4h": "4h", "1d": "1day"}


def _bitget_ok(data):
    return bool(data) and data.get("code") == "00000" and bool(data.get("data"))


def _bitget_tickers(symbols):
    data = _get("bitget", "/api/v2/spot/market/tickers", timeout=(3, 15))
    if not _bitget_ok(data):
        return None

    out = {}
    for item in data["data"]:
        symbol = item.get("symbol") or item.get("instId") or ""
        if not SYMBOL_PATTERN.match(symbol):
            continue
        price = float(item.get("lastPr") or 0)
        if price <= 0:
            continue
        out[symbol] = {
            "price": price,
            "change_24h": float(item.get("change24h") or 0) * 100,
            "volume_usd": float(item.get("quoteVolume") or item.get("usdtVolume") or 0),
            "bid": float(item.get("bidPr") or 0),
            "ask": float(item.get("askPr") or 0),
        }
    return out


def _bitget_quote(symbol):
    data = _get("bitget", "/api/v2/spot/market/tickers", {"symbol": symbol}, timeout=(3, 5))
    if not _bitget_ok(data):
        return None
    item = data["data"][0]
    bid, ask = float(item.get("bidPr") or 0), float(item.get("askPr") or 0)
    if bid <= 0 or ask <= 0:
        return None
    return {"bid": bid, "ask": ask}


def _bitget_klines(symbol, interval, limit):
    params = {"symbol": symbol, "granularity": BITGET_GRANULARITY[interval], "limit": min(limit, 1000)}
    data = _get("bitget", "/api/v2/spot/market/candles", params, timeout=(3, 10))
    if not _bitget_ok(data):
        return None
    # Bitget rows are [time in ms, open, high, low, close, ...]
    candles = [_candle(int(r[0]) // 1000, r[1], r[2], r[3], r[4]) for r in data["data"]]
    candles.sort(key=lambda c: c["time"])
    return candles


ACTIONS = {
    "binance": {"tickers": _binance_tickers, "quote": _binance_quote, "klines": _binance_klines},
    "okx": {"tickers": _okx_tickers, "quote": _okx_quote, "klines": _okx_klines},
    "bybit": {"tickers": _bybit_tickers, "quote": _bybit_quote, "klines": _bybit_klines},
    "kucoin": {"tickers": _kucoin_tickers, "quote": _kucoin_quote, "klines": _kucoin_klines},
    "gate": {"tickers": _gate_tickers, "quote": _gate_quote, "klines": _gate_klines},
    "bitget": {"tickers": _bitget_tickers, "quote": _bitget_quote, "klines": _bitget_klines},
}


# ================================================================ Choosing an exchange
def _provider_order():
    order = [p for p in PROVIDER_ORDER if p in ACTIONS]
    active = _state["active"]
    if active in order:
        order.remove(active)
        order.insert(0, active)
    return order


def _try_providers(action, *args):
    """Asks the exchanges one by one until one answers. Returns None if none could."""
    for name in _provider_order():
        if time.time() < _down_until.get(name, 0):
            continue

        try:
            result = ACTIONS[name][action](*args)
        except ProviderDown as error:
            _down_until[name] = time.time() + DOWN_SECONDS
            _log_once(("down", name), f"Cannot reach {name} right now ({error}). Trying another exchange.")
            continue
        except (KeyError, ValueError, TypeError, IndexError) as error:
            _log_once(("parse", name, action), f"Unexpected data from {name} for {action}: {error}")
            continue

        if result:
            if action == "tickers" and _state["active"] != name:
                print(f"Using {name} for market data.")
                _state["active"] = name
            return result

    return None


def active_provider():
    """Name of the exchange the site is currently using for prices (or None)."""
    return _state["active"]


# ================================================================ What the rest of the site uses
def _full_tickers():
    """Every USDT pair on the active exchange. Cached for 10 seconds."""
    if time.time() - _full["time"] < 10 and _full["data"]:
        return _full["data"]

    result = _try_providers("tickers", None)
    if result:
        _full["time"] = time.time()
        _full["data"] = result
    return _full["data"]


def get_prices():
    """Returns {symbol: {name, price, change_24h}} for the popular coins. Cached for 5 seconds."""
    if time.time() - _cache["time"] < 5 and _cache["data"]:
        return _cache["data"]

    result = _try_providers("tickers", list(SYMBOLS))
    if result:
        data = {}
        for symbol, name in SYMBOLS.items():
            t = result.get(symbol)
            if t:
                data[symbol] = {"name": name, "price": t["price"], "change_24h": t["change_24h"]}
        if data:
            _cache["time"] = time.time()
            _cache["data"] = data
            return data

    return _cache["data"]


def get_market():
    """Every USDT pair: {symbol: {price, change_24h, volume_usd, trades}}."""
    out = {}
    for symbol, t in _full_tickers().items():
        out[symbol] = {
            "price": t["price"],
            "change_24h": t["change_24h"],
            "volume_usd": t["volume_usd"],
            "trades": 0,
        }
    return out


def get_book():
    """Best bid and ask for every USDT pair: {symbol: (bid, ask)}."""
    out = {}
    for symbol, t in _full_tickers().items():
        if t["bid"] > 0 and t["ask"] > 0:
            out[symbol] = (t["bid"], t["ask"])
    return out


def get_live_quote(symbol, side):
    """A FRESH quote straight from an exchange (never cached), for any USDT token.
    Buys use the best ask price, sells use the best bid price."""
    if not SYMBOL_PATTERN.match(symbol):
        return None

    quote = _try_providers("quote", symbol)
    if not quote:
        return None
    return quote["ask"] if side == "buy" else quote["bid"]


def get_price(symbol, side=None):
    """Price of a coin.
    - side=None: the last traded price (cached for 5 seconds), for display and checks.
    - side='buy' or 'sell': the real-time price to execute a trade at. If no live price can
      be fetched and the cached price is older than 30 seconds, returns None (no trade)."""
    if side in ("buy", "sell"):
        live = get_live_quote(symbol, side)
        if live is not None:
            return live

        prices = get_prices()  # tries to refresh the cache
        if time.time() - _cache["time"] > 30:
            return None
        coin = prices.get(symbol)
        return coin["price"] if coin else None

    coin = get_prices().get(symbol)
    return coin["price"] if coin else None


def get_price_any(symbol):
    """Last price of ANY USDT token (popular coins first, then the full market list)."""
    coin = get_prices().get(symbol)
    if coin:
        return coin["price"]
    item = _full_tickers().get(symbol)
    return item["price"] if item else None


def get_klines(symbol, interval="1h", limit=200):
    """Returns candles for any USDT token: [{time, open, high, low, close}, ...]. Cached 5 seconds."""
    if not SYMBOL_PATTERN.match(symbol) or interval not in INTERVALS:
        return []

    key = (symbol, interval, limit)
    cached = _kline_cache.get(key)
    if cached and time.time() - cached[0] < 5:
        return cached[1]

    candles = _try_providers("klines", symbol, interval, limit)
    if candles:
        _kline_cache[key] = (time.time(), candles)
        return candles

    return cached[1] if cached else []