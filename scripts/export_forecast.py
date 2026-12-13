from __future__ import annotations
"""
CLI Script: Export Latest Forecast to Documented JSON Contract.
=============================================================
Usage:
    python scripts/export_forecast.py [--offline] [--out docs/latest_forecast.json]
"""
import os
import sys
import argparse

sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(__file__))))

from config import reload_for_market
from config.markets import get_market_config
from core_api import load_macro_data, compute_features, forecast_cycle


def _validate_market_bundle(bundle, market: str) -> None:
    """Verify the loaded bundle actually contains the requested market's series."""
    profile = get_market_config(market)
    ticker = profile['primary_indicator']['ticker']
    if ticker not in bundle.df.columns or bundle.df[ticker].dropna().empty:
        raise ValueError(f"Export [{market}] failed: primary indicator {ticker} has no data.")

    expected_macro = list(profile['macro_series'].keys())
    missing_macro = [
        col for col in expected_macro
        if col not in bundle.df.columns or bundle.df[col].dropna().empty
    ]
    if missing_macro:
        raise ValueError(
            f"Export [{market}] failed: missing market-specific macro series {missing_macro}."
        )

    expected_market = list(profile['market_series'].keys())
    missing_market = [
        col for col in expected_market
        if col not in bundle.df.columns or bundle.df[col].dropna().empty
    ]
    if missing_market:
        raise ValueError(
            f"Export [{market}] failed: missing market-specific context series {missing_market}."
        )


def export_latest_forecast(
    out_path: str = 'docs/latest_forecast.json',
    market: str = 'INDIA',
    offline: bool = True,
    allow_fallback: bool = False,
) -> str:
    """Run pipeline for specified market and write serialized ForecastResult JSON to out_path."""
    market = market.upper()
    print(f"Running Macro Intelligence Platform forecast export [{market}] (offline={offline})...")
    reload_for_market(market)

    used_offline_fallback = False
    try:
        bundle = load_macro_data(market=market, offline=offline)
        _validate_market_bundle(bundle, market)
    except Exception as exc:
        if offline or not allow_fallback:
            raise
        print(f"[!] Live export for [{market}] failed ({exc}); falling back to offline bundled data.")
        bundle = load_macro_data(market=market, offline=True)
        _validate_market_bundle(bundle, market)
        used_offline_fallback = True

    feat_bundle = compute_features(bundle)
    forecast = forecast_cycle(feat_bundle)
    if used_offline_fallback:
        forecast.data_mode = 'offline_fallback'

    if not forecast.validate_schema():
        raise ValueError(f"Generated forecast payload for {market} failed schema validation!")

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    json_payload = forecast.to_json()

    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(json_payload)

    print(f"[+] Successfully exported [{market}] latest forecast JSON -> {out_path}")
    print(
        f"    As-Of: {forecast.as_of} | Regime: {forecast.current_regime} | "
        f"Conviction: {forecast.conviction}% | Mode: {forecast.data_mode}"
    )
    return out_path


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Export latest forecast JSON.")
    parser.add_argument('--out', default='docs/latest_forecast.json', help="Output path for JSON forecast.")
    parser.add_argument('--market', default='INDIA', choices=['INDIA', 'US'], help="Market profile (INDIA or US).")
    parser.add_argument('--live', action='store_true', help="Run in live fetch mode (default: offline).")
    parser.add_argument(
        '--allow-fallback',
        action='store_true',
        help="When --live fails, fall back safely to market-specific offline bundled data and label output."
    )
    args = parser.parse_args()

    export_latest_forecast(
        out_path=args.out,
        market=args.market,
        offline=not args.live,
        allow_fallback=args.allow_fallback,
    )
