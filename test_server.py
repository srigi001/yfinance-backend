import unittest
from unittest.mock import MagicMock, patch
import pandas as pd

import server


class TestYFinanceBackend(unittest.TestCase):
    def setUp(self):
        server.app.config['TESTING'] = True
        self.client = server.app.test_client()
        with server._cache_lock:
            server._history_cache.clear()
            server._stale_history_cache.clear()
            server._latest_cache.clear()
            server._stale_latest_cache.clear()

    def test_health(self):
        resp = self.client.get('/health')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {'status': 'ok'})

    def test_validation_rejects_bad_inputs(self):
        self.assertEqual(self.client.get('/api/price-history').status_code, 400)
        self.assertEqual(self.client.get('/api/price-history?symbol=BAD$SYM!').status_code, 400)
        self.assertEqual(self.client.get('/api/price-history?symbol=AAPL&period=99y').status_code, 400)
        self.assertEqual(self.client.get('/api/price-history?symbol=AAPL&interval=99m').status_code, 400)

    @patch('server.yf.Ticker')
    @patch('server.get_session', return_value=MagicMock())
    def test_price_history_returns_dates_and_currency_adjustment(self, _mock_sess, mock_ticker_cls):
        idx = pd.to_datetime(['2025-01-02', '2025-01-03'])
        df = pd.DataFrame({'Close': [3800.0, 3900.0]}, index=idx)

        mock_ticker = MagicMock()
        mock_ticker.history.return_value = df
        mock_ticker.get_history_metadata.return_value = {'currency': 'GBp'}
        mock_ticker_cls.return_value = mock_ticker

        resp = self.client.get('/api/price-history?symbol=IUIT.L&period=10y&interval=1d')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data['dates'], ['2025-01-02', '2025-01-03'])
        self.assertEqual(data['prices'], [38.0, 39.0])
        self.assertTrue(data['currency_adjusted'])

        # Second call hits cache (no extra yf.Ticker call)
        resp2 = self.client.get('/api/price-history?symbol=IUIT.L&period=10y&interval=1d')
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(mock_ticker_cls.call_count, 1)

    @patch('server.yf.Ticker')
    @patch('server.get_session', return_value=MagicMock())
    def test_batch_endpoint_fetches_multiple_symbols(self, _mock_sess, mock_ticker_cls):
        idx = pd.to_datetime(['2025-01-02', '2025-01-03'])
        df = pd.DataFrame({'Close': [100.0, 105.0]}, index=idx)

        mock_ticker = MagicMock()
        mock_ticker.history.return_value = df
        mock_ticker.get_history_metadata.return_value = {'currency': 'USD'}
        mock_ticker_cls.return_value = mock_ticker

        resp = self.client.get('/api/price-history/batch?symbols=AAPL,SPY,AAPL&period=10y&interval=1d')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn('AAPL', data['results'])
        self.assertIn('SPY', data['results'])
        self.assertEqual(data['results']['AAPL']['dates'], ['2025-01-02', '2025-01-03'])
        self.assertEqual(data['errors'], {})

    @patch('server.yf.Ticker')
    @patch('server.get_session', return_value=MagicMock())
    def test_stale_fallback_on_rate_limit(self, _mock_sess, mock_ticker_cls):
        stale_payload = {
            'symbol': 'SPY',
            'dates': ['2025-01-02'],
            'prices': [500.0],
            'currency_adjusted': False,
        }
        with server._cache_lock:
            server._stale_history_cache[('SPY', '10y', '1d')] = stale_payload

        mock_ticker = MagicMock()
        mock_ticker.history.side_effect = server.YFRateLimitError()
        mock_ticker_cls.return_value = mock_ticker

        resp = self.client.get('/api/price-history?symbol=SPY&period=10y&interval=1d')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data['stale'])
        self.assertEqual(data['prices'], [500.0])


if __name__ == '__main__':
    unittest.main()
