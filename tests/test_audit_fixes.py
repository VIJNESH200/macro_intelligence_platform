from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from analytics.forecasting_engine import ForecastingEngine
from analytics.macro_intelligence_engine import MacroIntelligenceEngine
from analytics.scenario_engine import ScenarioEngine
from config import MACRO_SERIES, reload_for_market
from config.markets import get_market_config
from core_api import compute_features, forecast_cycle, load_macro_data
from data.data_engine import DataEngine
from data.providers.base import ProviderMeta, ProviderResult, create_provider_result
from data.providers.oecd import OECDProvider
from research.pdf import _clean, _clean_markup, build_pdf_report
from scripts.export_forecast import export_latest_forecast
from scripts.generate_site import generate_static_site
from web import server as web_server


class TestUSOfflineIsolation(unittest.TestCase):
    def tearDown(self):
        reload_for_market('INDIA')

    def test_us_offline_uses_us_macro_and_market_data(self):
        bundle = load_macro_data(market='US', offline=True)
        df = bundle.df

        # Primary indicator is US CLI
        self.assertIn('USALOLITOAASTSAM', df.columns)
        # India-only series must not leak into US offline runs
        for india_only in ('ICI', 'Sensex', 'Nifty 50', 'Nifty Bank', 'USD/INR', 'India VIX'):
            self.assertNotIn(india_only, df.columns)

        # US-only market series and US macro series must be present and non-empty
        for us_col in ('Dow Jones', 'Russell 2000', 'US 2Y Yield', 'Dollar Index', 'WTI Crude', 'VIX'):
            self.assertIn(us_col, df.columns)
            self.assertFalse(df[us_col].dropna().empty, f"Missing values for {us_col}")

        # US CPI (CPIAUCSL ~332) vs India CPI (~107) sanity check
        self.assertGreater(df['CPI'].dropna().iloc[-1], 250.0)
        # US offline provenance metadata is populated for macro & market series
        self.assertIn('CPI', bundle.data_health)
        self.assertIn('Offline Bundled', bundle.data_health['CPI']['source'])
        self.assertIn('Dow Jones', bundle.data_health)
        self.assertIn('Offline Bundled', bundle.data_health['Dow Jones']['source'])

    def test_custom_market_offline_does_not_borrow_india_fallback(self):
        custom_cfg = {
            'name': 'Custom CLI',
            'ticker': 'INDLOLITOAASTSAM',  # indicator CSV exists, but custom _market has no fallback
            'source': 'FRED',
            'frequency': 'Monthly',
            'window': 36,
            'center': 100,
            '_market': 'ATLANTIS',
        }
        india = get_market_config('INDIA')
        engine = DataEngine(custom_cfg, india['market_series'], india['macro_series'], offline=True)
        df = engine.load_all()
        self.assertTrue(df['ICI'].isna().all())
        self.assertEqual(engine.get_metadata['ICI']['source'], 'Unavailable (Offline)')
        self.assertTrue(engine.load_warnings)

    def test_export_fails_if_market_offline_data_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'us.json')
            with patch.object(DataEngine, '_resolve_fallback_path', return_value=os.path.join(tmpdir, 'missing.csv')):
                with self.assertRaises(ValueError):
                    export_latest_forecast(out_path=out_path, market='US', offline=True)

    def test_export_live_allow_fallback_labels_offline_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'us.json')
            call_flags = []

            real_load = load_macro_data

            def flaky_load(*args, **kwargs):
                call_flags.append(kwargs.get('offline'))
                if kwargs.get('offline') is False:
                    raise ConnectionError('simulated network outage')
                return real_load(*args, **kwargs)

            with patch('scripts.export_forecast.load_macro_data', side_effect=flaky_load):
                export_latest_forecast(out_path=out_path, market='US', offline=False, allow_fallback=True)

            self.assertEqual(call_flags, [False, True])
            with open(out_path, 'r', encoding='utf-8') as f:
                payload = json.load(f)
            self.assertEqual(payload['data_mode'], 'offline_fallback')

    def test_us_core_api_isolated_from_india_global_macro_series(self):
        # Pin global state to INDIA so 'ICI' remains in global config.MACRO_SERIES
        reload_for_market('INDIA')
        self.assertIn('ICI', MACRO_SERIES)

        us_bundle = load_macro_data(market='US', offline=True)
        # Global MACRO_SERIES must remain untouched
        self.assertIn('ICI', MACRO_SERIES)

        us_feat = compute_features(us_bundle)
        self.assertNotIn('ICI_Z', us_feat.df.columns)
        self.assertIsNotNone(us_feat.macro_series)
        self.assertNotIn('ICI', us_feat.macro_series)

        # Direct MacroIntelligenceEngine evaluation with bundle's macro_series has no ICI penalty
        contrib_isolated = MacroIntelligenceEngine.assign_contribution(
            us_feat.df, len(us_feat.df) - 1, macro_series=us_feat.macro_series
        )
        self.assertNotIn('ICI', contrib_isolated['evaluations'])
        self.assertNotIn('Available drivers: 4 of 5', contrib_isolated['confidence_rationale'])

        # Calling forecast_cycle directly on un-computed bundle also stays isolated
        fc_from_raw = forecast_cycle(us_bundle)
        fc_from_feat = forecast_cycle(us_feat)
        self.assertEqual(fc_from_raw.to_dict(), fc_from_feat.to_dict())

        # Compare against explicit global switch to US
        reload_for_market('US')
        us_global_feat = compute_features(load_macro_data(market='US', offline=True))
        contrib_global = MacroIntelligenceEngine.assign_contribution(
            us_global_feat.df, len(us_global_feat.df) - 1
        )
        fc_global = forecast_cycle(us_global_feat)
        self.assertAlmostEqual(
            contrib_isolated['confidence_score'], contrib_global['confidence_score'], places=6
        )
        self.assertEqual(fc_isolated_conv := fc_from_feat.conviction, fc_global.conviction)
        self.assertEqual(fc_from_feat.forecasts['6m'].to_dict(), fc_global.forecasts['6m'].to_dict())
        self.assertGreater(fc_isolated_conv, 0.0)

    def test_partial_live_failure_backfills_without_poisoning_cache(self):
        us = get_market_config('US')
        cfg = {**us['primary_indicator'], 'version': '2.5', '_market': 'US'}
        with tempfile.TemporaryDirectory() as cache_dir:
            engine = DataEngine(cfg, us['market_series'], us['macro_series'], cache_dir=cache_dir, offline=False)
            idx = pd.date_range('2020-01-01', periods=6, freq='MS')
            live_dgs2 = create_provider_result(pd.Series([4.0] * 6, index=idx), 'live', 'DGS2')
            empty_yf = {
                v['symbol']: create_provider_result(pd.Series(dtype=float), 'bundled_fallback', v['symbol'])
                for v in us['market_series'].values() if v['type'] == 'yfinance'
            }
            df = pd.DataFrame(index=idx)
            with patch.object(engine.fred, 'fetch_with_meta', return_value=live_dgs2), \
                 patch.object(engine.yfinance, 'fetch_bulk', return_value=empty_yf):
                out = engine.load_market_series(df)

            self.assertIn('S&P 500', out.columns)
            self.assertFalse(out['S&P 500'].dropna().empty)
            self.assertIn('Bundled Fallback', engine.get_metadata['S&P 500']['source'])
            cache_key = "market_series_" + "_".join(sorted(us['market_series'].keys()))
            self.assertFalse(engine.cache.is_fresh(cache_key))

    def test_provider_cache_source_is_not_unknown_data_mode(self):
        bundle = load_macro_data(market='INDIA', offline=True)
        for meta in bundle.data_health.values():
            if isinstance(meta, dict):
                meta['source'] = 'cache'
        feat = compute_features(bundle)
        res = forecast_cycle(feat)
        self.assertEqual(res.data_mode, 'live')


class TestOECDProvider(unittest.TestCase):
    def test_fetch_return_meta_returns_valid_provider_result(self):
        idx = pd.date_range('2024-01-01', periods=6, freq='MS')
        series = pd.Series([100.1, 100.3, 100.5, 100.4, 100.6, 100.8], index=idx)
        fred_res = create_provider_result(series, 'live', 'INDLOLITOAASTSAM', details='FRED')

        provider = OECDProvider()
        with patch.object(provider.proxy, 'fetch', return_value=fred_res) as mock_fetch:
            res = provider.fetch('INDLOLITOAASTSAM', return_meta=True)

        mock_fetch.assert_called_once_with('INDLOLITOAASTSAM', '2000-01-01', None, return_meta=True)
        self.assertIsInstance(res, ProviderResult)
        self.assertIsInstance(res.meta, ProviderMeta)
        self.assertEqual(res.meta.series_id, 'INDLOLITOAASTSAM')
        self.assertEqual(res.meta.source, 'live')
        self.assertIn('OECD CLI via FRED proxy', res.meta.details)
        self.assertEqual(len(res.series), 6)

    def test_fetch_without_meta_returns_series(self):
        idx = pd.date_range('2024-01-01', periods=3, freq='MS')
        series = pd.Series([99.5, 100.0, 100.5], index=idx)
        fred_res = create_provider_result(series, 'live', 'USALOLITOAASTSAM', details='FRED')

        provider = OECDProvider()
        with patch.object(provider.proxy, 'fetch', return_value=fred_res):
            res = provider.fetch('USALOLITOAASTSAM', return_meta=False)

        self.assertIsInstance(res, pd.Series)
        self.assertEqual(len(res), 3)


class TestScenarioMacroSkew(unittest.TestCase):
    def setUp(self):
        dates = pd.date_range('2018-01-01', periods=60, freq='MS')
        self.df = pd.DataFrame({
            'X': np.linspace(99.0, 101.0, 60),
            'Y': np.linspace(99.5, 100.5, 60),
            'Quadrant': ['Expansion'] * 60,
        }, index=dates)
        self.config = {'center': 100, 'window': 36}
        self.transition = {
            'labels': ['Expansion', 'Slowdown', 'Contraction', 'Recovery'],
            'matrix': np.array([
                [0.25, 0.25, 0.25, 0.25],
                [0.25, 0.25, 0.25, 0.25],
                [0.25, 0.25, 0.25, 0.25],
                [0.25, 0.25, 0.25, 0.25],
            ]),
        }

    def test_positive_and_negative_macro_score_skew_bull_bear(self):
        forecast = ForecastingEngine.project(
            self.df, len(self.df) - 1, self.config, {}, {'macro_score': 3.0}
        )
        self.assertIn('macro_contrib', forecast)

        bull_skew = ScenarioEngine.generate_scenarios(
            forecast, self.transition, {}, 'Expansion', self.config,
            macro_contrib={'macro_score': 3.0},
        )
        bear_skew = ScenarioEngine.generate_scenarios(
            forecast, self.transition, {}, 'Expansion', self.config,
            macro_contrib={'macro_score': -3.0},
        )

        bull_probs = {s['name']: s['probability'] for s in bull_skew}
        bear_probs = {s['name']: s['probability'] for s in bear_skew}

        self.assertGreater(bull_probs['Bull'], bull_probs['Bear'])
        self.assertAlmostEqual(bull_probs['Bull'], 30.0, places=4)
        self.assertAlmostEqual(bull_probs['Bear'], 20.0, places=4)
        self.assertGreater(bear_probs['Bear'], bear_probs['Bull'])
        self.assertAlmostEqual(bear_probs['Bear'], 30.0, places=4)

    def test_none_and_nan_macro_score_do_not_crash(self):
        forecast = {'projected_path': [(100.0, 100.0)] * 10, 'residual_std': {'x': 1.0, 'y': 1.0}}
        for bad_score in (None, float('nan')):
            scenarios = ScenarioEngine.generate_scenarios(
                forecast, self.transition, {}, 'Expansion', self.config,
                macro_contrib={'macro_score': bad_score},
            )
            probs = {s['name']: s['probability'] for s in scenarios}
            self.assertAlmostEqual(probs['Bull'], 25.0, places=4)
            self.assertAlmostEqual(probs['Bear'], 25.0, places=4)


class TestPDFEscaping(unittest.TestCase):
    def test_clean_escapes_angle_brackets_and_ampersands(self):
        cleaned = _clean('GDP < 2% & CPI > 5% → Risk &amp; Return')
        self.assertEqual(cleaned, 'GDP &lt; 2% &amp; CPI &gt; 5% -&gt; Risk &amp; Return')

    def test_clean_markup_preserves_allowlisted_tags_and_escapes_prose(self):
        cleaned = _clean_markup('<b>Thesis:</b> GDP < 2% & CPI > 5%<br/><i>Note</i>')
        self.assertEqual(cleaned, '<b>Thesis:</b> GDP &lt; 2% &amp; CPI &gt; 5%<br/><i>Note</i>')

    def test_build_pdf_with_angle_brackets_in_text_fields(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            chart_path = os.path.join(tmpdir, 'chart.png')
            pdf_path = os.path.join(tmpdir, 'report.pdf')
            fig, ax = plt.subplots()
            ax.plot([0, 1], [0, 1])
            fig.savefig(chart_path)
            plt.close(fig)

            data = {
                'indicator': 'US CLI <Test> & > Benchmark',
                'country': 'US <1>',
                'date': 'Jul 2026',
                'source': 'FRED & <Live>',
                'timestamp': '2026-07-01 00:00',
                'window': '36 Months',
                'quadrant': 'Slowdown',
                'health_val': 100.5,
                'momentum_val': 99.5,
                'macro_contrib': {
                    'macro_score': float('nan'),
                    'confidence_score': 70.0,
                    'macro_interpretation': 'Negative (<0)',
                    'all_drivers': [
                        {'indicator': 'CPI <YoY>', 'score': -0.8, 'state': 'Negative', 'symbol': '▼'},
                    ],
                    'evaluations': {
                        'CPI <YoY>': {'raw_value': 3.5, 'yoy_value': 3.5, 'percentile': '80th', 'level': 'Negative', 'trend': 'Weakening'},
                    },
                },
                'macro_shifts': ['CPI > 3% & GDP < 2%'],
                'research_narrative': [{'title': 'Risk <1>', 'narrative': 'Spread < 0 & Rate > 4%'}],
                'market_data': [],
                'transition_matrix': None,
                'forecast': None,
                'scenarios': [
                    {
                        'name': 'Bear <Case>',
                        'probability': 30.0,
                        'projected_quadrant_3m': 'Slowdown',
                        'projected_quadrant_6m': 'Contraction',
                        'expected_market_return_6m': -5.0,
                        'key_assumption': 'Growth < 1% & inflation > 4%',
                    }
                ],
            }
            narrative = {
                'executive_summary': '<b>Research Thesis:</b><br/>Growth < 2% & CPI > 4%',
                'takeaways': ['CPI > 3% & spread < 0'],
                'interpretation': '<b>View:</b> Yields > 4% & growth < trend',
                'risks': ['Credit spread > 500 bps & PMI < 45'],
                'methodology': '<b>Engine</b><br/><font size=8>&bull; Score < 0</font>',
            }
            build_pdf_report(
                data=data,
                analysis={'current_duration': '3m', 'completion_pct': 50.0, 'transition_probs': {'Slowdown': 60.0}},
                insights={'highest_transition_prob': 60.0},
                market_insights={'market_score': 45},
                narrative=narrative,
                analogues={},
                deltas=None,
                chart_path=chart_path,
                output_path=pdf_path,
                data_metadata={'CPI <YoY>': {'value': 3.5, 'release_date': 'Jul 2026', 'source': 'FRED & <Test>', 'cache_status': 'OK'}},
            )
            self.assertTrue(os.path.exists(pdf_path))
            with open(pdf_path, 'rb') as f:
                self.assertTrue(f.read(5) == b'%PDF-')


def test_cors_is_not_wildcard_by_default():
    assert '*' not in web_server.allowed_origins
    assert 'https://macro-intelligence-platform-three.vercel.app' in web_server.allowed_origins


def test_cache_clear_rate_limit_and_optional_token(monkeypatch):
    web_server.RATE_LIMITER.reset()
    monkeypatch.setenv('OFFLINE', '1')
    monkeypatch.setenv('CACHE_CLEAR_RATE_LIMIT', '2')
    monkeypatch.setenv('RATE_LIMIT_WINDOW_SECONDS', '60')
    monkeypatch.delenv('CACHE_CLEAR_TOKEN', raising=False)

    with TestClient(web_server.app) as client:
        assert client.post('/api/cache/clear?market=INDIA').status_code == 200
        assert client.post('/api/cache/clear?market=INDIA').status_code == 200
        limited = client.post('/api/cache/clear?market=INDIA')
        assert limited.status_code == 429
        assert 'Retry-After' in limited.headers

        web_server.RATE_LIMITER.reset()
        monkeypatch.setenv('CACHE_CLEAR_TOKEN', 'test-admin-secret')
        assert client.post('/api/cache/clear?market=INDIA').status_code == 403
        ok_res = client.post(
            '/api/cache/clear?market=INDIA',
            headers={'X-Admin-Token': 'test-admin-secret'},
        )
        assert ok_res.status_code == 200

    web_server.RATE_LIMITER.reset()


def test_report_and_chart_rate_limit(monkeypatch):
    web_server.RATE_LIMITER.reset()
    monkeypatch.setenv('OFFLINE', '1')
    monkeypatch.setenv('REPORT_RATE_LIMIT', '2')
    monkeypatch.setenv('RATE_LIMIT_WINDOW_SECONDS', '60')

    with TestClient(web_server.app) as client:
        r1 = client.get('/api/chart.png?market=INDIA')
        r2 = client.get('/api/report?market=INDIA')
        r3 = client.get('/api/report?market=INDIA')
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 429

    web_server.RATE_LIMITER.reset()


def test_rate_limit_cannot_be_bypassed_with_cf_connecting_ip(monkeypatch):
    web_server.RATE_LIMITER.reset()
    monkeypatch.setenv('OFFLINE', '1')
    monkeypatch.setenv('CACHE_CLEAR_RATE_LIMIT', '1')
    monkeypatch.setenv('RATE_LIMIT_WINDOW_SECONDS', '60')
    monkeypatch.delenv('CACHE_CLEAR_TOKEN', raising=False)
    monkeypatch.delenv('TRUST_CF_HEADER', raising=False)

    with TestClient(web_server.app) as client:
        r1 = client.post('/api/cache/clear?market=INDIA', headers={'CF-Connecting-IP': '1.1.1.1'})
        r2 = client.post('/api/cache/clear?market=INDIA', headers={'CF-Connecting-IP': '2.2.2.2'})
        assert r1.status_code == 200
        assert r2.status_code == 429

    web_server.RATE_LIMITER.reset()


def test_generate_site_escapes_html_and_links_live_ledger():
    with tempfile.TemporaryDirectory() as tmpdir:
        india_path = os.path.join(tmpdir, 'india.json')
        us_path = os.path.join(tmpdir, 'us.json')
        out_html = os.path.join(tmpdir, 'index.html')

        payload = {
            'as_of': '<script>asof</script>',
            'current_regime': '<img src=x onerror=alert(1)>',
            'conviction': '<svg onload=alert(2)>',
            'model_version': '2.5<script>v</script>',
            'data_mode': 'offline_bundled',
            'forecasts': {
                '3m': {'x': 100.0, 'y': 100.0, 'quadrant': '<b onmouseover=1>3m</b>', 'conviction': 70.0},
                '6m': {'x': '<x>', 'y': '<y>', 'quadrant': '<script>6m</script>', 'conviction': 65.0},
                '9m': {'x': 101.0, 'y': 101.0, 'quadrant': '<i>9m</i>', 'conviction': 60.0},
            },
            'data_health': {
                '<series>': {'source': '<src>', 'release_date': '<rel>', 'cache_status': '<ok>'},
            },
        }
        with open(india_path, 'w', encoding='utf-8') as f:
            json.dump(payload, f)
        with open(us_path, 'w', encoding='utf-8') as f:
            json.dump(payload, f)

        generate_static_site(india_json=india_path, us_json=us_path, out_html=out_html)
        with open(out_html, 'r', encoding='utf-8') as f:
            rendered = f.read()

        assert '<script>asof</script>' not in rendered
        assert '<img src=x onerror=alert(1)>' not in rendered
        assert '<svg onload=alert(2)>' not in rendered
        assert '2.5<script>v</script>' not in rendered
        assert '<b onmouseover=1>3m</b>' not in rendered
        assert '<script>6m</script>' not in rendered
        assert '<i>9m</i>' not in rendered
        assert '&lt;script&gt;asof&lt;/script&gt;' in rendered
        assert 'href="live_track_record.csv"' in rendered


def test_forecast_schema_json_includes_data_mode():
    schema_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), '..', 'docs', 'forecast_schema.json')
    )
    with open(schema_path, 'r', encoding='utf-8') as f:
        schema = json.load(f)
    assert 'data_mode' in schema['properties']
    assert 'offline_fallback' in schema['properties']['data_mode']['enum']


def test_market_store_respects_offline_env_without_disk_cache(monkeypatch):
    from web.store import MarketStore

    monkeypatch.setenv('OFFLINE', '1')
    store = MarketStore()
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_expanduser = os.path.expanduser
            with patch('os.path.expanduser', side_effect=lambda p: tmpdir if p == '~' else orig_expanduser(p)), \
                 patch('data.providers.fred.FREDProvider.fetch', side_effect=RuntimeError('unexpected network call')):
                with store.session('US') as snapshot:
                    assert snapshot.market == 'US'
                    assert 'Offline Bundled' in snapshot.data_health['US CLI (OECD)']['source']
    finally:
        reload_for_market('INDIA')


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
