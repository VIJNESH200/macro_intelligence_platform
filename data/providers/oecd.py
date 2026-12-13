import pandas as pd
from .base import BaseProvider, ProviderMeta, ProviderResult, create_provider_result
from .fred import FREDProvider


class OECDProvider(BaseProvider):
    """Organization for Economic Co-operation and Development (OECD) provider."""

    def __init__(self):
        super().__init__()
        self.proxy = FREDProvider()

    @property
    def name(self) -> str:
        return 'OECD'

    @property
    def update_frequency(self) -> str:
        return 'monthly'

    def fetch(self, symbol: str, start_date: str = '2000-01-01', end_date: str | None = None, return_meta: bool = False) -> pd.Series | ProviderResult:
        res = self.proxy.fetch(symbol, start_date, end_date, return_meta=True)
        if not isinstance(res, ProviderResult):
            source_type = "live" if not res.empty else "bundled_fallback"
            res = create_provider_result(res, source_type, symbol, details=self.proxy.name)
        self.last_source_used = self.proxy.last_source_used or "OECD CLI via FRED"

        if return_meta:
            meta = ProviderMeta(
                source=res.meta.source,
                fetched_at=res.meta.fetched_at,
                series_id=res.meta.series_id,
                as_of=res.meta.as_of,
                schema_ok=res.meta.schema_ok,
                details=f"OECD CLI via FRED proxy ({res.meta.details})"
            )
            return ProviderResult(series=res.series, meta=meta)
        return res.series
