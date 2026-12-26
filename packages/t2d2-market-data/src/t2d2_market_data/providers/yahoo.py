"""
Yahoo Finance market data provider via yfinance.

Handles ticker symbol mapping between Trading212 codes and Yahoo Finance codes
(e.g. LSE tickers need a `.L` suffix, Xetra tickers need `.DE`, etc.)
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, timedelta

import numpy as np
import pandas as pd
import yfinance as yf

from ..cache import OHLCV_COLUMNS, PriceCache

logger = logging.getLogger(__name__)

# Trading212 ticker → Yahoo Finance ticker suffix mapping by market
MARKET_SUFFIX: dict[str, str] = {
    "uk": ".L",
    "europe": ".DE",  # Default European to Xetra; override per-ticker as needed
    "us": "",
}

# Per-ticker Yahoo Finance symbol overrides (Trading212 code → Yahoo code)
TICKER_OVERRIDES: dict[str, str] = {
    "BRK_B": "BRK-B",
    "SHEL": "SHEL.L",
    "BATS": "BATS.L",
    "LLOY": "LLOY.L",
    "AZN": "AZN.L",
    "HSBA": "HSBA.L",
    "VOD": "VOD.L",
    "NG.": "NG.L",     # National Grid — avoid double-dot from suffix append
    "MC": "MC.PA",     # LVMH is on Euronext Paris
    "SIE": "SIE.DE",
    "SAP": "SAP.DE",
    "ASML": "ASML.AS",  # Euronext Amsterdam
    "ADYEN": "ADYEN.AS",  # Euronext Amsterdam
    "ALV": "ALV.DE",
    "VWRP": "VWRP.L",
}

# Incremental fetches re-download this many of the latest cached bars and compare them
CACHE_OVERLAP_BARS = 5
# A cached close may differ from Yahoo's by this much before the cache is treated as stale.
# Yahoo re-adjusts past prices after splits and dividends (auto_adjust=True)
CACHE_CLOSE_RTOL = 1e-3
# A cache counts as covering the window if its first bar is this close to the window start
# (the start can fall on a weekend or holiday run)
CACHE_START_SLACK_DAYS = 7

# Tickers that fail are fetched once more after a pause. No new second try starts once these
# have taken this long, so that an outage can't hold a session up for long
RETRY_PAUSE_SECONDS = 5.0
RETRY_BUDGET_SECONDS = 60.0


# Yahoo quotes some markets in a minor unit (e.g. LSE in pence as "GBp").
# Maps the minor-unit code to (major currency, minor units per major unit).
MINOR_CURRENCY_UNITS: dict[str, tuple[str, int]] = {
    "GBp": ("GBP", 100),
    "GBX": ("GBP", 100),
}


def split_minor_unit(currency: str) -> tuple[str, int]:
    """Return (major currency, minor units per major) for a quote currency.

    Args:
        currency: Quote currency code as reported by Yahoo, e.g. ``"GBp"`` or ``"USD"``.

    Returns:
        ``("GBP", 100)`` for pence, ``(currency, 1)`` for a major currency.
    """
    return MINOR_CURRENCY_UNITS.get(currency, (currency, 1))


def to_yahoo_ticker(t212_ticker: str, market: str = "us") -> str:
    if t212_ticker in TICKER_OVERRIDES:
        return TICKER_OVERRIDES[t212_ticker]
    suffix = MARKET_SUFFIX.get(market, "")
    return f"{t212_ticker}{suffix}"


class OHLCVData:
    def __init__(self, df: pd.DataFrame, ticker: str, currency: str | None = None) -> None:
        self.ticker = ticker
        self.df = df  # DatetimeIndex, columns: Open High Low Close Volume
        self.currency = currency  # Quote currency of the prices, e.g. "GBp", "USD"

    @property
    def latest_close(self) -> float:
        return float(self.df["Close"].iloc[-1])

    @property
    def previous_close(self) -> float:
        return float(self.df["Close"].iloc[-2]) if len(self.df) >= 2 else self.latest_close

    def daily_change_pct(self) -> float:
        """% change from previous close to latest close."""
        prev = self.previous_close
        if prev == 0:
            return 0.0
        return ((self.latest_close - prev) / prev) * 100

    def period_change_pct(self, days: int) -> float:
        """% change over last N trading days."""
        if len(self.df) < days + 1:
            days = len(self.df) - 1
        start_price = float(self.df["Close"].iloc[-(days + 1)])
        if start_price == 0:
            return 0.0
        return ((self.latest_close - start_price) / start_price) * 100


class YahooFinanceProvider:
    """Fetches OHLCV data from Yahoo Finance.

    Args:
        cache_ttl_seconds: How long a fetch is reused in memory within one process.
        price_cache: Optional on-disk cache of completed daily bars. When set, a ticker
            whose cache covers the requested window only downloads its latest few days.
    """

    def __init__(
        self, cache_ttl_seconds: int = 300, price_cache: PriceCache | None = None
    ) -> None:
        self._cache: dict[str, tuple[float, OHLCVData]] = {}
        self._cache_ttl = cache_ttl_seconds
        self._price_cache = price_cache

    def _cache_key(self, ticker: str, period_days: int) -> str:
        return f"{ticker}:{period_days}"

    def _is_cached(self, key: str) -> bool:
        if key not in self._cache:
            return False
        ts, _ = self._cache[key]
        return (time.time() - ts) < self._cache_ttl

    @staticmethod
    def _download(yahoo_ticker: str, start: date, end: date) -> pd.DataFrame:
        """Download daily bars dated ``start`` ≤ date < ``end`` (yfinance's end is exclusive)."""
        try:
            df = yf.download(
                yahoo_ticker,
                start=start.isoformat(),
                end=end.isoformat(),
                progress=False,
                auto_adjust=True,
            )
        except Exception as e:
            logger.error("Yahoo Finance fetch failed for %s: %s", yahoo_ticker, e)
            raise

        if df.empty:
            raise ValueError(f"No data returned for {yahoo_ticker}")

        # yfinance may return MultiIndex columns when fetching single ticker
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.droplevel(1)
        return df

    @staticmethod
    def _overlap_matches(cached: pd.DataFrame, fresh: pd.DataFrame) -> bool:
        """True if every date in both frames has (nearly) the same close."""
        common = cached.index.intersection(fresh.index)
        if common.empty:
            return False
        return bool(
            np.allclose(
                cached.loc[common, "Close"].astype(float),
                fresh.loc[common, "Close"].astype(float),
                rtol=CACHE_CLOSE_RTOL,
            )
        )

    def _download_with_cache(
        self, yahoo_ticker: str, start: date, today: date
    ) -> pd.DataFrame:
        """Download bars from ``start`` to today, reusing completed bars from the disk cache.

        Today's bar may still be moving, so it is always downloaded and never cached.
        """
        end = today + timedelta(days=1)
        cache = self._price_cache
        if cache is None:
            return self._download(yahoo_ticker, start, end)

        cached = cache.load(yahoo_ticker, start, today)
        covers_window = (
            len(cached) > 0
            and cached.index[0].date() <= start + timedelta(days=CACHE_START_SLACK_DAYS)
        )
        df: pd.DataFrame | None = None
        if covers_window:
            overlap_start = cached.index[-min(CACHE_OVERLAP_BARS, len(cached))].date()
            fresh = self._download(yahoo_ticker, overlap_start, end)
            if self._overlap_matches(cached, fresh):
                older = cached[cached.index < fresh.index[0]]
                df = pd.concat([older, fresh[OHLCV_COLUMNS]])
                logger.debug(
                    "Price cache hit for %s: %d cached + %d downloaded bars",
                    yahoo_ticker, len(older), len(fresh),
                )
            else:
                # Prices were re-adjusted (split or dividend): cached bars no longer line up
                logger.info("Price cache stale for %s; downloading full history", yahoo_ticker)
                cache.delete_ticker(yahoo_ticker)
        if df is None:
            df = self._download(yahoo_ticker, start, end)

        completed = df[df.index.normalize() < pd.Timestamp(today)]
        cache.save(yahoo_ticker, completed)
        return df

    def fetch(self, yahoo_ticker: str, period_days: int = 30) -> OHLCVData:
        """Synchronous fetch — wraps yfinance download."""
        key = self._cache_key(yahoo_ticker, period_days)
        if self._is_cached(key):
            return self._cache[key][1]

        today = date.today()
        start = today - timedelta(days=period_days + 10)  # Buffer for weekends/holidays
        df = self._download_with_cache(yahoo_ticker, start, today)

        data = OHLCVData(df.tail(period_days), yahoo_ticker, self._quote_currency(yahoo_ticker))
        self._cache[key] = (time.time(), data)
        logger.debug("Fetched %d rows for %s", len(df), yahoo_ticker)
        return data

    def _quote_currency(self, yahoo_ticker: str) -> str | None:
        """Look up the currency a ticker is quoted in; None if Yahoo doesn't say."""
        try:
            currency = yf.Ticker(yahoo_ticker).fast_info["currency"]
        except Exception as e:
            logger.warning(
                "Quote currency lookup failed for %s (%s)", yahoo_ticker, type(e).__name__
            )
            return None
        return str(currency) if currency else None

    def fetch_fx_rates(self, quote_currencies: set[str], account_currency: str) -> dict[str, float]:
        """Fetch how many quote-currency units buy one unit of the account currency.

        Args:
            quote_currencies: Quote currencies to convert, e.g. ``{"GBp", "USD"}``.
            account_currency: Account currency, e.g. ``"GBP"``.

        Returns:
            Mapping of quote currency to rate, e.g. ``{"GBp": 100.0, "USD": 1.34}``.
            Currencies whose rate can't be fetched are omitted (and logged).
        """
        rates: dict[str, float] = {}
        for currency in quote_currencies:
            major, minor_units = split_minor_unit(currency)
            if major == account_currency:
                rates[currency] = float(minor_units)
                continue
            pair = f"{account_currency}{major}=X"
            try:
                rate = float(yf.Ticker(pair).fast_info["lastPrice"])
            except Exception as e:
                logger.warning("FX rate fetch failed for %s (%s)", pair, type(e).__name__)
                continue
            if rate <= 0:
                logger.warning("Ignoring non-positive FX rate %s for %s", rate, pair)
                continue
            rates[currency] = rate * minor_units
        return rates

    async def fetch_fx_rates_async(
        self, quote_currencies: set[str], account_currency: str
    ) -> dict[str, float]:
        """Async wrapper for :meth:`fetch_fx_rates`."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, self.fetch_fx_rates, quote_currencies, account_currency
        )

    async def fetch_async(self, yahoo_ticker: str, period_days: int = 30) -> OHLCVData:
        """Async wrapper — runs synchronous yfinance in a thread pool."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self.fetch, yahoo_ticker, period_days)

    async def fetch_multiple(
        self,
        tickers: list[tuple[str, str]],  # [(t212_ticker, market), ...]
        period_days: int = 30,
    ) -> dict[str, OHLCVData]:
        """Fetch several tickers, trying those that fail once more.

        Returns:
            Prices by ticker. One that failed twice, or once with no time left, is missing.
        """
        results: dict[str, OHLCVData] = {}

        async def fetch(t212: str, market: str) -> bool:
            try:
                results[t212] = await self.fetch_async(to_yahoo_ticker(t212, market), period_days)
            except Exception as e:
                logger.warning("Failed to fetch data for %s: %s", t212, e)
                return False
            return True

        failed = [ticker for ticker in tickers if not await fetch(*ticker)]
        if failed:
            deadline = time.monotonic() + RETRY_BUDGET_SECONDS
            await asyncio.sleep(RETRY_PAUSE_SECONDS)
            for ticker in failed:
                if time.monotonic() >= deadline:
                    logger.warning("No time left to fetch %s again", ticker[0])
                    continue
                await fetch(*ticker)
        return results
