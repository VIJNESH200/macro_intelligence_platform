from __future__ import annotations
"""
Data Engine — Orchestrates data loading across all providers.
=============================================================
Replaces the monolithic load_data() function with a modular,
cached, provider-based pipeline. Produces the exact same
DataFrame output as the original.
"""
from typing import Any
import pandas as pd
import numpy as np
from .providers.fred import FREDProvider
from .providers.yfinance_provider import YFinanceProvider
from .providers.imf import IMFProvider
from .providers.ici import ICIProvider
from .providers.rbi import RBIProvider
from .providers.oecd import OECDProvider
from .providers.yield_provider import YieldProvider
from .providers.credit_provider import CreditProvider
from .cache import CacheManager


class DataEngine:
    """Central data orchestrator for the Macro Intelligence Platform.

    Usage:
        engine = DataEngine(config, market_series, macro_series)
        df = engine.load_all()
    """

    @staticmethod
    def classify_freshness(release_date: pd.Timestamp | None, frequency: str) -> tuple[str, str]:
        """Classify data freshness relative to current system date.

        Returns:
            tuple (status_label, color_indicator)
            e.g. ('Fresh', '[OK]') or ('Stale', '[STALE]')
        """
        if release_date is None or pd.isna(release_date):
            return 'Unknown', '[UNKNOWN]'

        delta_days = (pd.Timestamp.now() - release_date).days

        if frequency.lower() == 'daily':
            if delta_days <= 3:
                return 'Fresh', '[OK]'
            elif delta_days <= 10:
                return 'Delayed', '[DELAYED]'
            else:
                return 'Stale', '[STALE]'
        elif frequency.lower() == 'manual':
            # Manual inputs are updated whenever the user provides them
            return 'Manual Input', '[MANUAL]'
        else: # Monthly data
            if delta_days <= 45:
                return 'Fresh', '[OK]'
            elif delta_days <= 90:
                return 'Delayed', '[DELAYED]'
            else:
                return 'Stale', '[STALE]'

    def __init__(self, config: dict, market_series: dict,
                 macro_series: dict = None, cache_dir: str | None = None,
                 offline: bool | None = None):
        import os
        self.config = config
        self.market_series = market_series
        self.macro_series = macro_series or {}
        if offline is not None:
            self.offline = offline
        else:
            self.offline = bool(os.environ.get("CI")) or bool(os.environ.get("OFFLINE")) or bool(os.environ.get("VERCEL"))

        self.providers = {
            'fred': FREDProvider(),
            'yfinance': YFinanceProvider(),
            'imf': IMFProvider(),
            'ici': ICIProvider(),
            'rbi': RBIProvider(),
            'oecd': OECDProvider(),
            'yield': YieldProvider(),
            'credit': CreditProvider()
        }
        self.fred = self.providers['fred']
        self.yfinance = self.providers['yfinance']
        self.cache = CacheManager(cache_dir)
        self.data_metadata = {}
        self.load_warnings = []  # Track partial market-data failures for the UI banner

    def _resolve_market_key(self) -> str | None:
        """Infer canonical market key ('INDIA', 'US', etc.) from config."""
        market = self.config.get('_market')
        if market:
            return str(market).strip().upper()
        ticker = self.config.get('ticker', '')
        if ticker == 'INDLOLITOAASTSAM':
            return 'INDIA'
        if ticker == 'USALOLITOAASTSAM':
            return 'US'
        return None

    def _resolve_fallback_path(self, kind: str) -> str | None:
        """Return market-specific bundled fallback CSV path for 'macro' or 'market'."""
        import os
        market_key = self._resolve_market_key()
        if market_key == 'INDIA':
            filename = f'{kind}_series_fallback.csv'
        elif market_key == 'US':
            filename = f'us_{kind}_series_fallback.csv'
        elif market_key:
            filename = f'{market_key.lower()}_{kind}_series_fallback.csv'
        else:
            return None
        return os.path.join(os.path.dirname(__file__), 'local_data', filename)

    def _load_local_fallback_df(
        self, kind: str, expected_cols: list[str]
    ) -> tuple[pd.DataFrame | None, list[str]]:
        """Load market-specific fallback CSV filtered strictly to expected columns."""
        import os
        path = self._resolve_fallback_path(kind)
        if not path or not os.path.exists(path):
            return None, list(expected_cols)
        try:
            local_df = pd.read_csv(path, index_col=0, parse_dates=True)
        except Exception:
            return None, list(expected_cols)

        present = [c for c in expected_cols if c in local_df.columns]
        missing = [c for c in expected_cols if c not in local_df.columns]
        if not present:
            return None, list(expected_cols)
        return local_df[present], missing

    def _populate_macro_metadata(
        self,
        col: str,
        series: pd.Series,
        df: pd.DataFrame,
        source_label: str,
        cache_status: str,
        last_updated: str = 'N/A',
        schema_ok: bool = True,
    ) -> None:
        """Record standardized metadata for a macro driver series."""
        info = self.macro_series.get(col)
        valid_raw = series.dropna()
        if info and info.transformation == 'yoy':
            display_series = valid_raw.pct_change(12) * 100
        elif info and info.transformation == 'real_rate' and 'CPI' in df.columns:
            cpi_yoy = df['CPI'].dropna().pct_change(12) * 100
            combined_index = valid_raw.index.union(cpi_yoy.index)
            display_series = (
                valid_raw.reindex(combined_index).ffill()
                - cpi_yoy.reindex(combined_index).ffill()
            ).dropna()
        else:
            display_series = valid_raw

        rel_date = valid_raw.index[-1] if not valid_raw.empty else None
        valid_disp = display_series.dropna()
        self.data_metadata[col] = {
            'value': round(float(valid_disp.iloc[-1]), 2) if not valid_disp.empty else 'N/A',
            'release_date': rel_date.strftime('%b %Y') if rel_date is not None else 'N/A',
            'source': source_label,
            'last_updated': last_updated,
            'cache_status': cache_status,
            'schema_ok': schema_ok,
        }

    def load_indicator(self) -> pd.DataFrame:
        """Load the primary macro indicator series."""
        ticker = self.config['ticker']
        source = self.config['source'].lower()
        cache_key = f"indicator_{ticker}"

        print(f"Fetching {self.config['name']} ({ticker}) from {source}...")

        import os
        local_path = os.path.join(os.path.dirname(__file__), 'local_data', f"{ticker}.csv")

        if self.offline:
            if os.path.exists(local_path):
                print("  (using offline bundled indicator data)")
                local_df = pd.read_csv(local_path, index_col=0, parse_dates=True)
                valid_local = local_df.dropna()
                rel_date = valid_local.index[-1] if not valid_local.empty else None
                self.data_metadata[self.config['name']] = {
                    'value': round(float(valid_local.iloc[-1, 0]), 2) if not valid_local.empty else 'N/A',
                    'release_date': rel_date.strftime('%b %Y') if rel_date is not None else 'N/A',
                    'source': f"{self.config['source']} (Offline Bundled)",
                    'last_updated': 'N/A',
                    'cache_status': 'Offline [OK]'
                }
                return local_df
            if self.cache.has_any(cache_key):
                cached = self.cache.get(cache_key)
                if cached is not None:
                    valid_cached = cached.dropna()
                    rel_date = valid_cached.index[-1] if not valid_cached.empty else None
                    self.data_metadata[self.config['name']] = {
                        'value': round(float(valid_cached.iloc[-1, 0]), 2) if not valid_cached.empty else 'N/A',
                        'release_date': rel_date.strftime('%b %Y') if rel_date is not None else 'N/A',
                        'source': f"{self.config['source']} (Offline Cache)",
                        'last_updated': 'N/A',
                        'cache_status': 'Offline [OK]'
                    }
                    return cached
            raise ValueError(f"Offline bundled data unavailable for ticker {ticker}.")

        if self.cache.is_fresh(cache_key):
            cached = self.cache.get(cache_key)
            if cached is not None:
                print("  (using cached data)")
                rel_date = cached.dropna().index[-1] if not cached.dropna().empty else None
                status, indicator = self.classify_freshness(rel_date, self.config['frequency'])
                self.data_metadata[self.config['name']] = {
                    'value': round(cached.iloc[-1, 0], 2) if not cached.empty else 'N/A',
                    'release_date': rel_date.strftime('%b %Y') if rel_date else 'N/A',
                    'source': f"{self.config['source']} (Cached)",
                    'last_updated': 'N/A',
                    'cache_status': f"{indicator} {status}"
                }
                return cached

        # Fetch from provider
        provider = self.providers.get(source, self.providers['fred'])
        series = provider.fetch(ticker)

        if series.empty:
            # Fall back to stale cache
            if self.cache.has_any(cache_key):
                print("  [!] Network failed, using stale cache")
                cached = self.cache.get(cache_key)
                if cached is not None:
                    rel_date = cached.dropna().index[-1] if not cached.dropna().empty else None
                    self.load_warnings.append(f"{self.config['name']} ({ticker}) live fetch failed; using stale cache")
                    self.data_metadata[self.config['name']] = {
                        'value': round(cached.iloc[-1, 0], 2) if not cached.empty else 'N/A',
                        'release_date': rel_date.strftime('%b %Y') if rel_date is not None else 'N/A',
                        'source': f"{self.config['source']} (Stale Cache Fallback)",
                        'last_updated': 'N/A',
                        'cache_status': 'Stale Cache Fallback',
                        'schema_ok': True,
                    }
                    return cached
            # Fall back to bundled local fallback CSV
            if os.path.exists(local_path):
                print("  [!] Network and cache failed, using bundled local fallback data")
                try:
                    local_df = pd.read_csv(local_path, index_col=0, parse_dates=True)
                    rel_date = local_df.dropna().index[-1] if not local_df.dropna().empty else None
                    self.load_warnings.append(f"{self.config['name']} ({ticker}) live fetch failed; using bundled_fallback")
                    self.data_metadata[self.config['name']] = {
                        'value': round(local_df.iloc[-1, 0], 2) if not local_df.empty else 'N/A',
                        'release_date': rel_date.strftime('%b %Y') if rel_date is not None else 'N/A',
                        'source': f"{self.config['source']} (Bundled Fallback)",
                        'last_updated': 'N/A',
                        'cache_status': 'Bundled Fallback',
                        'schema_ok': not local_df.empty,
                    }
                    return local_df
                except Exception:
                    pass
            raise ValueError(f"No data returned for ticker {ticker} and no cache available.")

        df = series.to_frame(name=ticker)
        df = df.resample('MS').first().ffill()
        self.cache.put(cache_key, df)

        rel_date = series.dropna().index[-1] if not series.dropna().empty else None
        status, indicator = self.classify_freshness(rel_date, self.config['frequency'])
        self.data_metadata[self.config['name']] = {
            'value': round(series.dropna().iloc[-1], 2) if not series.dropna().empty else 'N/A',
            'release_date': rel_date.strftime('%b %Y') if rel_date else 'N/A',
            'source': provider.last_source_used or provider.name,
            'last_updated': 'Live',
            'cache_status': f"{indicator} {status}"
        }
        return df

    def load_macro_series(self, df: pd.DataFrame) -> pd.DataFrame:
        """Load all macro driver series and merge into the indicator DataFrame."""
        if not self.macro_series:
            return df

        print("Fetching Macro Driver series...")
        # Keyed by the actual series set so switching markets can't serve
        # another market's cached columns (their series names largely differ).
        cache_key = "macro_series_" + "_".join(sorted(self.macro_series.keys()))
        expected_cols = list(self.macro_series.keys())

        if self.offline:
            print("  (using offline bundled macro data)")
            local_df, missing = self._load_local_fallback_df('macro', expected_cols)
            if local_df is not None:
                df = df.join(local_df, how='outer')
                for col in local_df.columns:
                    info = self.macro_series.get(col)
                    src = f"{info.source} (Offline Bundled)" if info else "Offline Bundled"
                    self._populate_macro_metadata(col, local_df[col], df, src, 'Offline [OK]')
            for col in missing:
                df[col] = np.nan
                self.load_warnings.append(f"Offline bundled macro data missing for {col}")
                self.data_metadata[col] = {
                    'value': 'N/A',
                    'release_date': 'N/A',
                    'source': 'Unavailable (Offline)',
                    'last_updated': 'N/A',
                    'cache_status': 'Missing',
                    'schema_ok': False,
                }
            return df

        if self.cache.is_fresh(cache_key):
            cached = self.cache.get(cache_key)
            if cached is not None and all(c in cached.columns for c in expected_cols):
                print("  (using cached macro data)")
                # Outer join the cached macro data to ensure newer dates are kept
                df = df.join(cached, how='outer')

                for col in cached.columns:
                    info = self.macro_series.get(col)
                    rel_date = cached[col].dropna().index[-1] if not cached[col].dropna().empty else None
                    status, indicator = self.classify_freshness(rel_date, 'monthly')
                    src = f"{info.source} (Cached)" if info else "Unknown (Cached)"
                    self._populate_macro_metadata(col, cached[col], df, src, f"{indicator} {status}")
                return df

        for name, info in self.macro_series.items():
            sym = info.ticker
            source = info.source.lower()
            provider = self.providers.get(source, self.providers['fred'])

            res = provider.fetch_with_meta(sym)
            series = res.series
            if not series.empty:
                df = df.join(series.rename(name), how='outer')
                rel_date = series.dropna().index[-1] if not series.dropna().empty else None
                status, indicator = self.classify_freshness(rel_date, 'monthly')
                self._populate_macro_metadata(
                    name, series, df, res.meta.source, f"{indicator} {status}",
                    last_updated=res.meta.fetched_at, schema_ok=res.meta.schema_ok,
                )
            else:
                df[name] = np.nan
                self.data_metadata[name] = {
                    'value': 'N/A',
                    'release_date': 'N/A',
                    'source': 'Unavailable',
                    'last_updated': 'N/A',
                    'cache_status': 'Failed'
                }

        # Cache the macro columns only if all expected live series succeeded;
        # otherwise backfill missing columns from local fallback without poisoning cache.
        missing_cols = [c for c in expected_cols if c not in df.columns or df[c].isna().all()]
        if missing_cols:
            local_df, _ = self._load_local_fallback_df('macro', missing_cols)
            recovered = []
            if local_df is not None:
                for col in local_df.columns:
                    df[col] = local_df[col]
                    info = self.macro_series.get(col)
                    src = f"{info.source} (Bundled Fallback)" if info else "bundled_fallback"
                    self._populate_macro_metadata(col, local_df[col], df, src, 'Bundled Fallback')
                    recovered.append(col)
            if recovered:
                self.load_warnings.append(
                    f"Macro driver live fetch failed for {recovered}; using bundled_fallback"
                )
        else:
            self.cache.put(cache_key, df[expected_cols])

        return df

    def load_market_series(self, df: pd.DataFrame) -> pd.DataFrame:
        """Load all market context series and merge into the indicator DataFrame."""
        print("Fetching Market Context series...")
        # Keyed by the actual series set so switching markets can't serve
        # another market's cached columns (e.g. India's 'Sensex' vs US's 'Dow Jones').
        cache_key = "market_series_" + "_".join(sorted(self.market_series.keys()))
        expected_cols = list(self.market_series.keys())

        if self.offline:
            print("  (using offline bundled market data)")
            local_df, missing = self._load_local_fallback_df('market', expected_cols)
            if local_df is not None:
                for col in local_df.columns:
                    df[col] = local_df[col]
                    series = local_df[col].dropna()
                    rel_date = series.index[-1] if not series.empty else None
                    info = self.market_series.get(col, {})
                    src_type = str(info.get('type', 'local')).upper()
                    self.data_metadata[col] = {
                        'value': round(float(series.iloc[-1]), 2) if not series.empty else 'N/A',
                        'release_date': rel_date.strftime('%b %Y') if rel_date is not None else 'N/A',
                        'source': f"{src_type} (Offline Bundled)",
                        'last_updated': 'N/A',
                        'cache_status': 'Offline [OK]',
                        'schema_ok': not series.empty,
                    }
            for col in missing:
                df[col] = np.nan
                self.load_warnings.append(f"Offline bundled market data missing for {col}")
                self.data_metadata[col] = {
                    'value': 'N/A',
                    'release_date': 'N/A',
                    'source': 'Unavailable (Offline)',
                    'last_updated': 'N/A',
                    'cache_status': 'Missing',
                    'schema_ok': False,
                }
            return df

        if self.cache.is_fresh(cache_key):
            cached = self.cache.get(cache_key)
            if cached is not None and all(c in cached.columns for c in expected_cols):
                print("  (using cached market data)")
                for col in cached.columns:
                    df[col] = cached[col]
                    series = cached[col].dropna()
                    rel_date = series.index[-1] if not series.empty else None
                    info = self.market_series.get(col, {})
                    freq = 'monthly' if info.get('type') == 'fred' else 'daily'
                    status, indicator = self.classify_freshness(rel_date, freq)
                    self.data_metadata[col] = {
                        'value': round(float(series.iloc[-1]), 2) if not series.empty else 'N/A',
                        'release_date': rel_date.strftime('%b %Y') if rel_date is not None else 'N/A',
                        'source': f"{str(info.get('type', 'market')).upper()} (Cached)",
                        'last_updated': 'N/A',
                        'cache_status': f"{indicator} {status}",
                        'schema_ok': not series.empty,
                    }
                return df

        # ---- FRED market series ----
        fred_series = {k: v['symbol'] for k, v in self.market_series.items()
                       if v['type'] == 'fred'}
        for name, sym in fred_series.items():
            res = self.fred.fetch_with_meta(sym)
            series = res.series
            if not series.empty:
                df[name] = series
                rel_date = series.dropna().index[-1] if not series.dropna().empty else None
                status, indicator = self.classify_freshness(rel_date, 'monthly')
                self.data_metadata[name] = {
                    'value': round(series.dropna().iloc[-1], 2) if not series.dropna().empty else 'N/A',
                    'release_date': rel_date.strftime('%b %Y') if rel_date else 'N/A',
                    'source': res.meta.source,
                    'last_updated': res.meta.fetched_at,
                    'cache_status': f"{indicator} {status}",
                    'schema_ok': res.meta.schema_ok
                }
            else:
                df[name] = np.nan
                self.load_warnings.append(f"{name} ({sym}) unavailable")
                self.data_metadata[name] = {
                    'value': 'N/A',
                    'release_date': 'N/A',
                    'source': 'bundled_fallback',
                    'last_updated': 'N/A',
                    'cache_status': 'Failed',
                    'schema_ok': False
                }

        # ---- yfinance market series (bulk fetch) ----
        yf_series = {k: v['symbol'] for k, v in self.market_series.items()
                     if v['type'] == 'yfinance'}
        if yf_series:
            tickers = list(yf_series.values())
            res_dict = self.yfinance.fetch_bulk(tickers, return_meta=True)
            close_df = pd.DataFrame({sym: res_dict[sym].series for sym in tickers if not res_dict[sym].series.empty})

            if not close_df.empty:
                for name, sym in yf_series.items():
                    if sym in close_df.columns:
                        series = close_df[sym]
                        df[name] = series
                        rel_date = series.dropna().index[-1] if not series.dropna().empty else None
                        status, indicator = self.classify_freshness(rel_date, 'daily')
                        meta = res_dict.get(sym)
                        self.data_metadata[name] = {
                            'value': round(series.dropna().iloc[-1], 2) if not series.dropna().empty else 'N/A',
                            'release_date': rel_date.strftime('%b %Y') if rel_date else 'N/A',
                            'source': meta.meta.source if meta else 'live',
                            'last_updated': meta.meta.fetched_at if meta else 'N/A',
                            'cache_status': f"{indicator} {status}",
                            'schema_ok': meta.meta.schema_ok if meta else True
                        }
                    else:
                        df[name] = np.nan
                        self.load_warnings.append(f"{name} ({sym}) not found")
                        self.data_metadata[name] = {
                            'value': 'N/A',
                            'release_date': 'N/A',
                            'source': 'bundled_fallback',
                            'last_updated': 'N/A',
                            'cache_status': 'Failed',
                            'schema_ok': False
                        }
            else:
                self.load_warnings.append("Market data fetch completely failed (using fallback)")
                for name in yf_series.keys():
                    df[name] = np.nan
                    self.data_metadata[name] = {
                        'value': 'N/A',
                        'release_date': 'N/A',
                        'source': 'bundled_fallback',
                        'last_updated': 'N/A',
                        'cache_status': 'Failed',
                        'schema_ok': False
                    }

        # Cache the market columns only if all expected live series succeeded;
        # otherwise backfill missing columns from local fallback without poisoning cache.
        missing_cols = [c for c in expected_cols if c not in df.columns or df[c].isna().all()]
        if missing_cols:
            local_df, _ = self._load_local_fallback_df('market', missing_cols)
            if local_df is not None:
                for col in local_df.columns:
                    df[col] = local_df[col]
                    series = local_df[col].dropna()
                    rel_date = series.index[-1] if not series.empty else None
                    info = self.market_series.get(col, {})
                    src_type = str(info.get('type', 'local')).upper()
                    self.data_metadata[col] = {
                        'value': round(float(series.iloc[-1]), 2) if not series.empty else 'N/A',
                        'release_date': rel_date.strftime('%b %Y') if rel_date is not None else 'N/A',
                        'source': f"{src_type} (Bundled Fallback)",
                        'last_updated': 'N/A',
                        'cache_status': 'Bundled Fallback',
                        'schema_ok': not series.empty,
                    }
        else:
            self.cache.put(cache_key, df[expected_cols])

        return df

    @property
    def get_metadata(self) -> dict:
        return self.data_metadata

    def load_all(self) -> pd.DataFrame:
        """Load indicator + macro + market series into a single DataFrame.

        This is the main entry point, producing the exact combined dataset.
        """
        self.load_warnings = []
        df = self.load_indicator()
        df = self.load_macro_series(df)
        df = self.load_market_series(df)
        return df

    def load_all_bundle(self) -> Any:
        """Load data and return a structured DataBundle payload."""
        try:
            from ..models import DataBundle
        except ImportError:
            from models import DataBundle

        df = self.load_all()
        last_date = df.dropna(how='all').index[-1] if not df.empty else pd.Timestamp.now()
        as_of_str = last_date.strftime('%Y-%m-%d')
        return DataBundle(
            df=df,
            data_health=self.data_metadata,
            as_of=as_of_str,
            config=self.config,
            market_series=dict(self.market_series),
            macro_series=dict(self.macro_series),
        )
