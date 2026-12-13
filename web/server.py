from __future__ import annotations
"""
FastAPI Service — HTTP surface over the compute layer.
======================================================
Run it:

    uvicorn web.server:app --reload --port 8000

Endpoints are read-only apart from cache invalidation and report generation.
All market-specific work happens inside a `MarketStore.session`, which pins the
compute layer's module globals to the requested market for the duration of the
call. See `web/store.py` for why that matters.
"""
from collections import defaultdict, deque
import datetime
import hmac
import os
import tempfile
import threading
import time
from typing import Any

import matplotlib
matplotlib.use('Agg', force=True)

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

try:
    from ..config import VERSION
    from ..config.markets import MARKET_PROFILES
    from . import compute
    from .serialization import to_jsonable
    from .store import STORE, UnknownMarketError, normalize_market
except ImportError:
    from config import VERSION
    from config.markets import MARKET_PROFILES
    from web import compute
    from web.serialization import to_jsonable
    from web.store import STORE, UnknownMarketError, normalize_market


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIST = os.path.join(BASE_DIR, 'web', 'frontend', 'dist')
EXPORT_DIR = os.path.join(tempfile.gettempdir(), 'macro_platform_exports')

app = FastAPI(
    title='Macro Intelligence Platform API',
    version=VERSION,
    description='Economic regime tracing, forecasting, and market context.',
)

DEFAULT_ALLOWED_ORIGINS = (
    'https://macro-intelligence-platform-three.vercel.app,'
    'http://localhost:5173,'
    'http://127.0.0.1:5173,'
    'http://127.0.0.1:8000'
)
raw_origins = os.getenv('ALLOWED_ORIGINS', DEFAULT_ALLOWED_ORIGINS)
if raw_origins.strip() == '*':
    allowed_origins = ['*']
else:
    allowed_origins = [o.strip() for o in raw_origins.split(',') if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=['GET', 'POST', 'OPTIONS'],
    allow_headers=['Content-Type', 'Authorization', 'X-Admin-Token'],
)


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()

    def check(self, bucket: str, key: str, limit: int, window_seconds: int) -> None:
        if limit <= 0 or window_seconds <= 0:
            return
        now = time.monotonic()
        cutoff = now - window_seconds
        entry_key = (bucket, key)
        with self._lock:
            q = self._hits[entry_key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                retry_after = max(1, int(window_seconds - (now - q[0])) + 1)
                raise HTTPException(
                    status_code=429,
                    detail=f'Rate limit exceeded for {bucket}. Retry in {retry_after}s.',
                    headers={'Retry-After': str(retry_after)},
                )
            q.append(now)
            # Prune stale keys periodically to keep in-memory map bounded
            if len(self._hits) > 1024:
                stale_keys = [
                    k for k, dq in self._hits.items()
                    if not dq or dq[-1] <= cutoff
                ]
                for k in stale_keys:
                    del self._hits[k]


RATE_LIMITER = SlidingWindowRateLimiter()


def _client_key(request: Request) -> str:
    """Resolve client identifier without trusting client-spoofable headers."""
    if os.getenv('TRUST_CF_HEADER', '').strip() == '1':
        cf_ip = request.headers.get('cf-connecting-ip')
        if cf_ip:
            return cf_ip.strip()
    xff = request.headers.get('x-forwarded-for')
    if xff:
        # Reverse proxies (e.g. Render) append the real TCP peer IP last.
        last_hop = xff.split(',')[-1].strip()
        if last_hop:
            return last_hop
    if request.client and request.client.host:
        return request.client.host
    return 'unknown'


def _enforce_rate_limit(request: Request, bucket: str, default_limit: int, env_var: str) -> None:
    window = int(os.getenv('RATE_LIMIT_WINDOW_SECONDS', '60'))
    limit = int(os.getenv(env_var, str(default_limit)))
    RATE_LIMITER.check(bucket, _client_key(request), limit, window)


def ok(payload: Any) -> JSONResponse:
    """Serialize a payload, scrubbing NaN/Inf that would produce invalid JSON."""
    return JSONResponse(content=to_jsonable(payload))


@app.exception_handler(UnknownMarketError)
async def _unknown_market_handler(_request, exc: UnknownMarketError):
    return JSONResponse(status_code=404, content={'detail': str(exc)})


def _parse_assets(assets: str | None) -> list[str] | None:
    """Split a comma-separated `assets` query parameter."""
    if not assets:
        return None
    return [a.strip() for a in assets.split(',') if a.strip()]


# ----------------------------------------------------------------------
# Metadata
# ----------------------------------------------------------------------
@app.get('/api/health')
def health() -> JSONResponse:
    """Liveness plus which markets are already warm in cache."""
    return ok({
        'status': 'ok',
        'version': VERSION,
        'markets': list(MARKET_PROFILES),
        'loaded': STORE.loaded_markets(),
    })


@app.get('/api/markets')
def markets() -> JSONResponse:
    """Available market profiles and the series each one tracks."""
    return ok([
        {
            'id': market,
            'label': profile['label'],
            'indicator': profile['primary_indicator']['name'],
            'ticker': profile['primary_indicator']['ticker'],
            'market_series': list(profile['market_series']),
            'macro_series': list(profile['macro_series']),
            'domestic_indices': profile.get('domestic_indices', []),
            'global_indices': profile.get('global_indices', []),
        }
        for market, profile in MARKET_PROFILES.items()
    ])


# ----------------------------------------------------------------------
# Cycle data
# ----------------------------------------------------------------------
@app.get('/api/cycle')
def cycle(market: str | None = Query(None)) -> JSONResponse:
    """Full cycle time series: frames, spline path, axis bounds, data health."""
    with STORE.session(market) as snapshot:
        return ok(compute.cycle_payload(snapshot))


@app.get('/api/frame/{idx}')
def frame(idx: int, market: str | None = Query(None),
          assets: str | None = Query(None)) -> JSONResponse:
    """Everything the panels display for a single point in time."""
    with STORE.session(market) as snapshot:
        return ok(compute.frame_payload(snapshot, idx, _parse_assets(assets)))


@app.get('/api/forecast')
def forecast(market: str | None = Query(None), idx: int | None = Query(None),
             assets: str | None = Query(None)) -> JSONResponse:
    """Forward projection, confidence bands, scenarios, transition matrix."""
    with STORE.session(market) as snapshot:
        return ok(compute.forecast_payload(snapshot, snapshot.clamp(idx), _parse_assets(assets)))


@app.get('/api/transitions')
def transitions(market: str | None = Query(None),
                idx: int | None = Query(None)) -> JSONResponse:
    """Historical quadrant-to-quadrant transition probabilities up to `idx`."""
    try:
        from ..analytics import transition_matrix as transition_mod
    except ImportError:
        from analytics import transition_matrix as transition_mod

    with STORE.session(market) as snapshot:
        frame_idx = snapshot.clamp(idx)
        return ok(transition_mod.compute_transition_matrix(snapshot.df.iloc[:frame_idx + 1]))


@app.get('/api/series')
def series(names: str = Query(..., description='Comma-separated column names'),
           market: str | None = Query(None)) -> JSONResponse:
    """Raw column values for sparklines and secondary charts."""
    requested = _parse_assets(names) or []
    if not requested:
        raise HTTPException(status_code=400, detail='At least one series name is required')

    with STORE.session(market) as snapshot:
        return ok(compute.series_payload(snapshot, requested))


# ----------------------------------------------------------------------
# Exports
# ----------------------------------------------------------------------
def _get_render_cycle_png():
    """Lazily import render_cycle_png to allow headless environments without matplotlib to serve core API endpoints."""
    try:
        try:
            from .chart import render_cycle_png
        except ImportError:
            from web.chart import render_cycle_png
        return render_cycle_png
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f'Chart rendering is unavailable on this server instance ({exc}).'
        )


@app.get('/api/report')
def report(
    request: Request,
    market: str | None = Query(None),
    idx: int | None = Query(None),
) -> FileResponse:
    """Generate and return a PDF report for `idx` (or latest)."""
    _enforce_rate_limit(request, 'report', default_limit=10, env_var='REPORT_RATE_LIMIT')
    try:
        from ..research import pdf as pdf_mod
    except ImportError:
        from research import pdf as pdf_mod

    render_cycle_png_func = _get_render_cycle_png()

    os.makedirs(EXPORT_DIR, exist_ok=True)

    # Retrieve snapshot & compute analytics bundle under session lock
    with STORE.session(market) as snapshot:
        frame_idx = snapshot.clamp(idx)
        # Reuse the same cached analytics bundle used by the frame and forecast
        # endpoints so the report and dashboard cannot diverge.
        bundle = compute.analysis_bundle(snapshot, frame_idx)
        market_name = snapshot.market
        data_health = snapshot.data_health

    # Lock is now RELEASED. Chart rendering & PDF compilation run un-locked.
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f'BusinessCycle_Report_{market_name}_{stamp}.pdf'
    pdf_fd, output_path = tempfile.mkstemp(
        suffix='.pdf',
        prefix=f'BusinessCycle_Report_{market_name}_',
        dir=EXPORT_DIR,
    )
    os.close(pdf_fd)

    chart_fd, chart_path = tempfile.mkstemp(suffix='.png', prefix='cycle_chart_')
    os.close(chart_fd)
    try:
        render_cycle_png_func(snapshot, frame_idx, chart_path, bundle['forecast'])
        pdf_mod.build_pdf_report(
            bundle['data'], bundle['analysis'], bundle['insights'],
            bundle['market_insights'], bundle['narrative'], bundle['analogues'],
            bundle['deltas'], chart_path, output_path, data_health,
        )
    except Exception:
        if os.path.exists(output_path):
            os.unlink(output_path)
        raise
    finally:
        if os.path.exists(chart_path):
            os.unlink(chart_path)

    return FileResponse(output_path, media_type='application/pdf', filename=filename, background=BackgroundTask(os.unlink, output_path))


@app.get('/api/chart.png')
def chart_png(
    request: Request,
    market: str | None = Query(None),
    idx: int | None = Query(None),
) -> FileResponse:
    """Server-rendered PNG of the cycle chart, for sharing or embedding."""
    _enforce_rate_limit(request, 'report', default_limit=10, env_var='REPORT_RATE_LIMIT')
    render_cycle_png_func = _get_render_cycle_png()
    with STORE.session(market) as snapshot:
        frame_idx = snapshot.clamp(idx)
        projection = compute.forecast_payload(snapshot, frame_idx)

    # Lock is now RELEASED. Render PNG un-locked.
    fd, path = tempfile.mkstemp(suffix='.png', prefix='cycle_')
    os.close(fd)
    try:
        render_cycle_png_func(snapshot, frame_idx, path, projection)
    except Exception:
        if os.path.exists(path):
            os.unlink(path)
        raise
    filename = f'cycle_{snapshot.market}_{frame_idx}.png'

    return FileResponse(path, media_type='image/png', filename=filename, background=BackgroundTask(os.unlink, path))


@app.post('/api/cache/clear')
def clear_cache(request: Request, market: str | None = Query(None)) -> JSONResponse:
    """Drop cached market snapshots so the next request refetches upstream data."""
    _enforce_rate_limit(request, 'cache_clear', default_limit=5, env_var='CACHE_CLEAR_RATE_LIMIT')
    expected_token = os.getenv('CACHE_CLEAR_TOKEN', '').strip()
    if expected_token:
        supplied = request.headers.get('x-admin-token', '').strip()
        if not supplied:
            auth = request.headers.get('authorization', '')
            if auth.lower().startswith('bearer '):
                supplied = auth[7:].strip()
        if not supplied or not hmac.compare_digest(supplied, expected_token):
            raise HTTPException(status_code=403, detail='Forbidden: valid cache-clear token required.')
    resolved = normalize_market(market) if market else None
    return ok({'cleared': STORE.invalidate(resolved)})


# ----------------------------------------------------------------------
# Static frontend (mounted last so /api/* always wins)
# ----------------------------------------------------------------------
if 'VERCEL' not in os.environ and os.path.isdir(FRONTEND_DIST):
    from fastapi.staticfiles import StaticFiles
    app.mount('/', StaticFiles(directory=FRONTEND_DIST, html=True), name='frontend')
