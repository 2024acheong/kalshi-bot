from __future__ import annotations

import logging
import time
from typing import Any

import httpx

LOGGER = logging.getLogger(__name__)
KALSHI_MARKETS_URL = "https://api.elections.kalshi.com/trade-api/v2/markets"
KALSHI_HISTORICAL_MARKETS_URL = "https://api.elections.kalshi.com/trade-api/v2/historical/markets"
PAGE_LIMIT = 1000
# Kalshi often refuses several requests in a row, and giving up drops a whole series.
MAX_RATE_LIMIT_RETRIES = 8
MAX_RETRY_SECONDS = 10.0


def _fetch_market_pages(url: str, params: dict[str, Any], *, label: str) -> list[dict[str, Any]]:
    markets: list[dict[str, Any]] = []
    cursor: str | None = None
    with httpx.Client(timeout=30.0) as client:
        while True:
            page_params = {**params, "cursor": cursor} if cursor else params
            for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
                response = client.get(url, params=page_params)
                if response.status_code != 429 or attempt >= MAX_RATE_LIMIT_RETRIES:
                    break
                retry_after = response.headers.get("retry-after")
                sleep_seconds = (
                    float(retry_after)
                    if retry_after
                    else min(2.0 * (attempt + 1), MAX_RETRY_SECONDS)
                )
                LOGGER.info("Rate limited by Kalshi for %s; sleeping %.1fs", label, sleep_seconds)
                time.sleep(sleep_seconds)
            response.raise_for_status()
            payload = response.json()
            markets.extend(payload.get("markets") or [])
            cursor = payload.get("cursor") or None
            if not cursor:
                return markets


def fetch_kalshi_markets(series_ticker: str, status: str) -> list[dict[str, Any]]:
    return _fetch_market_pages(
        KALSHI_MARKETS_URL,
        {"series_ticker": series_ticker, "status": status, "limit": PAGE_LIMIT},
        label=f"{series_ticker} status={status}",
    )


def fetch_historical_kalshi_markets(series_ticker: str) -> list[dict[str, Any]]:
    """
    Fetch markets that settled before Kalshi's historical cutoff.

    Kalshi drops these from /markets, so status=settled there only returns
    recently settled markets.
    """
    return _fetch_market_pages(
        KALSHI_HISTORICAL_MARKETS_URL,
        {"series_ticker": series_ticker, "limit": PAGE_LIMIT},
        label=f"{series_ticker} historical",
    )
