from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import math
import os
import re
import threading
from cachetools import TTLCache
from curl_cffi import requests as cffi_requests
from flask import Flask, jsonify, make_response, request
from flask_cors import CORS
import yfinance as yf
from yfinance.exceptions import YFRateLimitError

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

DEFAULT_ALLOWED_ORIGINS = (
    'http://localhost:5173,'
    'http://localhost:4173,'
    'https://tubular-seahorse-98b084.netlify.app,'
    'https://portfolio-prophet.netlify.app'
)
allowed_origins = [
    origin.strip()
    for origin in os.environ.get('ALLOWED_ORIGINS', DEFAULT_ALLOWED_ORIGINS).split(',')
    if origin.strip()
]
CORS(app, resources={r'/api/*': {'origins': allowed_origins}})

SYMBOL_RE = re.compile(r'^[A-Za-z0-9.^=-]{1,20}$')
ALLOWED_PERIODS = {'1d', '5d', '1mo', '3mo', '6mo', '1y', '2y', '5y', '10y', 'ytd', 'max'}
ALLOWED_INTERVALS = {'1m', '2m', '5m', '15m', '30m', '60m', '90m', '1h', '1d', '5d', '1wk', '1mo', '3mo'}
MAX_BATCH_SYMBOLS = 50

# Fresh caches + longer-lived stale fallback caches for rate-limit resilience
_cache_lock = threading.Lock()
_history_cache = TTLCache(maxsize=256, ttl=1800)        # 30 minutes
_stale_history_cache = TTLCache(maxsize=512, ttl=86400) # 24 hours
_latest_cache = TTLCache(maxsize=256, ttl=60)           # 1 minute
_stale_latest_cache = TTLCache(maxsize=512, ttl=3600)   # 1 hour

# Singleflight locks prevent duplicate concurrent Yahoo Finance fetches for the same key
_inflight_guard = threading.Lock()
_inflight_locks = {}

# Thread-local curl_cffi session for TLS/connection reuse without socket leaks
_thread_local = threading.local()


def get_session():
    """Return a thread-local Chrome-impersonated session for connection reuse."""
    session = getattr(_thread_local, 'session', None)
    if session is None:
        session = cffi_requests.Session(impersonate='chrome')
        _thread_local.session = session
    return session


def get_key_lock(key):
    with _inflight_guard:
        lock = _inflight_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _inflight_locks[key] = lock
        return lock


def get_currency_multiplier(metadata):
    """Return 0.01 if the currency is GBp (Pence) or ILA (Agorot), otherwise 1.0."""
    currency = (metadata or {}).get('currency', 'USD')
    if currency in ('GBp', 'ILA'):
        return 0.01
    return 1.0


def validate_symbol(symbol):
    if not symbol or not isinstance(symbol, str):
        return None
    cleaned = symbol.strip()
    if not SYMBOL_RE.match(cleaned):
        return None
    return cleaned


def fetch_symbol_history(symbol, period, interval):
    """
    Fetch historical prices and dates for a single symbol with TTL caching,
    singleflight deduplication, and stale-on-429 fallback.
    Returns (payload_dict, status_code).
    """
    cache_key = (symbol.upper(), period, interval)
    with _cache_lock:
        cached = _history_cache.get(cache_key)
    if cached is not None:
        return cached, 200

    key_lock = get_key_lock(('history', cache_key))
    with key_lock:
        # Re-check cache after acquiring singleflight lock
        with _cache_lock:
            cached = _history_cache.get(cache_key)
        if cached is not None:
            return cached, 200

        try:
            ticker = yf.Ticker(symbol, session=get_session())
            data = ticker.history(period=period, interval=interval)

            if data is None or data.empty or 'Close' not in data:
                return {'error': f'No data for symbol: {symbol}'}, 404

            close = data['Close'].dropna()
            if close.empty:
                return {'error': f'No valid close prices for symbol: {symbol}'}, 404

            multiplier = get_currency_multiplier(ticker.get_history_metadata())
            dates = close.index.strftime('%Y-%m-%d').tolist()
            prices = (close * multiplier).tolist()

            payload = {
                'symbol': symbol,
                'dates': dates,
                'prices': prices,
                'currency_adjusted': multiplier != 1.0,
            }
            with _cache_lock:
                _history_cache[cache_key] = payload
                _stale_history_cache[cache_key] = payload
            return payload, 200

        except YFRateLimitError:
            with _cache_lock:
                stale = _stale_history_cache.get(cache_key)
            if stale is not None:
                logger.warning('Rate limited for %s; serving stale cached history', symbol)
                return {**stale, 'stale': True}, 200
            return {'error': 'Upstream rate limit exceeded, please retry shortly'}, 429

        except Exception:
            logger.exception('Error fetching history for %s', symbol)
            return {'error': f'Failed to fetch price history for {symbol}'}, 500


@app.route('/health')
def health():
    return jsonify({'status': 'ok'})


@app.route('/api/price-history')
def price_history():
    symbol = validate_symbol(request.args.get('symbol'))
    period = request.args.get('period', '5y')
    interval = request.args.get('interval', '1d')

    if not symbol:
        return jsonify({'error': 'Valid symbol is required'}), 400
    if period not in ALLOWED_PERIODS:
        return jsonify({'error': f'Invalid period: {period}'}), 400
    if interval not in ALLOWED_INTERVALS:
        return jsonify({'error': f'Invalid interval: {interval}'}), 400

    payload, status = fetch_symbol_history(symbol, period, interval)
    resp = make_response(jsonify(payload), status)
    if status == 200 and not payload.get('stale'):
        resp.headers['Cache-Control'] = 'public, max-age=300'
    return resp


@app.route('/api/price-history/batch')
def price_history_batch():
    raw_symbols = request.args.get('symbols', '')
    period = request.args.get('period', '10y')
    interval = request.args.get('interval', '1d')

    if period not in ALLOWED_PERIODS:
        return jsonify({'error': f'Invalid period: {period}'}), 400
    if interval not in ALLOWED_INTERVALS:
        return jsonify({'error': f'Invalid interval: {interval}'}), 400

    seen = set()
    symbols = []
    invalid = []
    for part in raw_symbols.split(','):
        part = part.strip()
        if not part:
            continue
        valid = validate_symbol(part)
        if not valid:
            invalid.append(part)
            continue
        key = valid.upper()
        if key not in seen:
            seen.add(key)
            symbols.append(valid)

    if not symbols:
        return jsonify({'error': 'At least one valid symbol is required'}), 400
    if len(symbols) > MAX_BATCH_SYMBOLS:
        return jsonify({'error': f'Maximum {MAX_BATCH_SYMBOLS} symbols per batch'}), 400

    results = {}
    errors = {sym: 'Invalid symbol format' for sym in invalid}

    with ThreadPoolExecutor(max_workers=min(4, len(symbols))) as executor:
        future_map = {
            executor.submit(fetch_symbol_history, sym, period, interval): sym
            for sym in symbols
        }
        for future in as_completed(future_map):
            sym = future_map[future]
            try:
                payload, status = future.result()
                if status == 200:
                    results[sym] = payload
                else:
                    errors[sym] = payload.get('error', f'HTTP {status}')
            except Exception:
                logger.exception('Unexpected batch error for %s', sym)
                errors[sym] = 'Failed to fetch price history'

    resp = make_response(jsonify({'results': results, 'errors': errors}), 200)
    resp.headers['Cache-Control'] = 'public, max-age=300'
    return resp


@app.route('/api/latest-price')
def latest_price():
    symbol = validate_symbol(request.args.get('symbol'))
    if not symbol:
        return jsonify({'error': 'Valid symbol is required'}), 400

    cache_key = symbol.upper()
    with _cache_lock:
        cached = _latest_cache.get(cache_key)
    if cached is not None:
        return jsonify(cached)

    key_lock = get_key_lock(('latest', cache_key))
    with key_lock:
        with _cache_lock:
            cached = _latest_cache.get(cache_key)
        if cached is not None:
            return jsonify(cached)

        try:
            ticker = yf.Ticker(symbol, session=get_session())
            price = None
            multiplier = 1.0

            try:
                fast_info = ticker.fast_info
                multiplier = get_currency_multiplier(fast_info)
                raw_price = fast_info.get('last_price')
                if raw_price is not None and math.isfinite(float(raw_price)):
                    price = float(raw_price)
            except Exception:
                logger.debug('fast_info unavailable for %s, falling back to 1d history', symbol)

            if price is None:
                hist = ticker.history(period='1d', interval='1m')
                close = hist['Close'].dropna() if (hist is not None and not hist.empty and 'Close' in hist) else None
                if close is not None and not close.empty:
                    multiplier = get_currency_multiplier(ticker.get_history_metadata())
                    price = float(close.iloc[-1])
                else:
                    return jsonify({'error': f'No recent price data for {symbol}'}), 404

            payload = {
                'symbol': symbol,
                'price': float(price * multiplier),
            }
            with _cache_lock:
                _latest_cache[cache_key] = payload
                _stale_latest_cache[cache_key] = payload

            resp = make_response(jsonify(payload), 200)
            resp.headers['Cache-Control'] = 'public, max-age=60'
            return resp

        except YFRateLimitError:
            with _cache_lock:
                stale = _stale_latest_cache.get(cache_key)
            if stale is not None:
                return jsonify({**stale, 'stale': True}), 200
            return jsonify({'error': 'Upstream rate limit exceeded, please retry shortly'}), 429

        except Exception:
            logger.exception('Error fetching latest price for %s', symbol)
            return jsonify({'error': f'Failed to fetch latest price for {symbol}'}), 500


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 3001))
    app.run(host='0.0.0.0', port=port)
