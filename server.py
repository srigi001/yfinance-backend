import os
import threading
from cachetools import TTLCache
from curl_cffi import requests as cffi_requests
from flask import Flask, request, jsonify
from flask_cors import CORS
import yfinance as yf
from yfinance.exceptions import YFRateLimitError

app = Flask(__name__)
CORS(app)

_cache_lock = threading.Lock()
_history_cache = TTLCache(maxsize=256, ttl=300)
_latest_cache = TTLCache(maxsize=256, ttl=60)


def get_session():
    """Create a Chrome-impersonated session to reduce Yahoo Finance blocks."""
    return cffi_requests.Session(impersonate="chrome")


def get_currency_multiplier(metadata):
    """
    Return 0.01 if the currency is GBp (Pence) or ILA (Agorot), otherwise 1.0.
    """
    currency = (metadata or {}).get('currency', 'USD')
    if currency in ('GBp', 'ILA'):
        return 0.01
    return 1.0


@app.route('/api/price-history')
def price_history():
    symbol = request.args.get('symbol')
    period = request.args.get('period', '5y')
    interval = request.args.get('interval', '1d')

    if not symbol:
        return jsonify({'error': 'Missing symbol'}), 400

    cache_key = (symbol.upper(), period, interval)
    with _cache_lock:
        cached = _history_cache.get(cache_key)
    if cached is not None:
        return jsonify(cached)

    try:
        ticker = yf.Ticker(symbol, session=get_session())
        data = ticker.history(period=period, interval=interval)

        if data.empty:
            return jsonify({'error': f'No data for symbol: {symbol}'}), 404

        # Use chart metadata instead of ticker.info to avoid extra rate-limited requests
        multiplier = get_currency_multiplier(ticker.get_history_metadata())
        prices = (data['Close'].dropna() * multiplier).tolist()

        payload = {
            'symbol': symbol,
            'prices': prices,
            'currency_adjusted': multiplier != 1.0,
        }
        with _cache_lock:
            _history_cache[cache_key] = payload
        return jsonify(payload)

    except YFRateLimitError as e:
        return jsonify({'error': str(e)}), 429
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/latest-price')
def latest_price():
    symbol = request.args.get('symbol')

    if not symbol:
        return jsonify({'error': 'Missing symbol'}), 400

    cache_key = symbol.upper()
    with _cache_lock:
        cached = _latest_cache.get(cache_key)
    if cached is not None:
        return jsonify(cached)

    try:
        ticker = yf.Ticker(symbol, session=get_session())
        fast_info = ticker.fast_info
        multiplier = get_currency_multiplier(fast_info)

        price = fast_info.get('last_price')

        if price is None:
            hist = ticker.history(period="1d", interval="1m")
            if not hist.empty:
                price = hist['Close'].dropna().iloc[-1]
            else:
                return jsonify({'error': f'No recent price data for {symbol}'}), 404

        payload = {
            'symbol': symbol,
            'price': float(price * multiplier),
        }
        with _cache_lock:
            _latest_cache[cache_key] = payload
        return jsonify(payload)

    except YFRateLimitError as e:
        return jsonify({'error': str(e)}), 429
    except Exception as e:
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 3001))
    app.run(host='0.0.0.0', port=port)
