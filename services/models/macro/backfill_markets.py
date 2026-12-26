from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from services.models.shared.model_registry import get_supabase_client

LOGGER = logging.getLogger(__name__)
KALSHI_MARKETS_URL = "https://api.elections.kalshi.com/trade-api/v2/markets"
KALSHI_HISTORICAL_MARKETS_URL = "https://api.elections.kalshi.com/trade-api/v2/historical/markets"
MACRO_SERIES_TICKERS = ["KXCPI", "KXCPIYOY", "KXGDP", "KXPAYROLLS", "KXU3", "KXFED"]
DEFAULT_STATUSES = ["open", "closed", "settled"]


def _parse_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _catalog_status(raw_status: Any, result: Any = None) -> str:
    normalized = str(raw_status or "").strip().lower()
    if normalized in {"active", "open", "initialized"}:
        return "open"
    if normalized in {"closed", "close"}:
        return "closed"
    if normalized in {"settled", "resolved", "finalized", "final"}:
        return "resolved"
    if result not in (None, ""):
        return "resolved"
    return normalized or "open"


def catalog_row_from_kalshi_market(market: dict[str, Any]) -> dict[str, Any]:
    ticker = str(market["ticker"])
    synced_at = _parse_datetime(market.get("updated_time")) or datetime.now(timezone.utc)
    return {
        "ticker": ticker,
        "title": market.get("title") or ticker,
        "category": market.get("category") or "economics",
        "close_time": (
            _parse_datetime(market.get("close_time")).isoformat()
            if _parse_datetime(market.get("close_time")) is not None
            else None
        ),
        "status": _catalog_status(market.get("status"), market.get("result")),
        "synced_at": synced_at.isoformat(),
    }


def _fetch_market_pages(
    url: str,
    params: dict[str, Any],
    *,
    label: str,
    max_retries: int = 3,
) -> list[dict[str, Any]]:
    markets: list[dict[str, Any]] = []
    cursor: str | None = None
    with httpx.Client(timeout=30.0) as client:
        while True:
            page_params = {**params, "cursor": cursor} if cursor else params
            for attempt in range(max_retries + 1):
                response = client.get(url, params=page_params)
                if response.status_code != 429 or attempt >= max_retries:
                    break
                retry_after = response.headers.get("retry-after")
                sleep_seconds = float(retry_after) if retry_after else 2.0 * (attempt + 1)
                LOGGER.info("Rate limited by Kalshi for %s; sleeping %.1fs", label, sleep_seconds)
                time.sleep(sleep_seconds)
            response.raise_for_status()
            payload = response.json()
            markets.extend(payload.get("markets") or [])
            cursor = payload.get("cursor") or None
            if not cursor:
                break
    return markets


def fetch_kalshi_markets(
    series_ticker: str,
    status: str,
    *,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    return _fetch_market_pages(
        KALSHI_MARKETS_URL,
        {"series_ticker": series_ticker, "status": status, "limit": limit},
        label=f"{series_ticker} status={status}",
    )


def fetch_historical_kalshi_markets(
    series_ticker: str,
    *,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    """
    Fetch markets that settled before Kalshi's historical cutoff.

    Kalshi drops these from /markets, so status=settled there only returns
    recently settled markets.
    """
    return _fetch_market_pages(
        KALSHI_HISTORICAL_MARKETS_URL,
        {"series_ticker": series_ticker, "limit": limit},
        label=f"{series_ticker} historical",
    )


def upsert_market_catalog_rows(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0

    client = get_supabase_client()
    upserted = 0
    for start in range(0, len(rows), 500):
        batch = rows[start : start + 500]
        response = client.table("market_catalog").upsert(batch, on_conflict="ticker").execute()
        upserted += len(getattr(response, "data", None) or batch)
    return upserted


def fetch_macro_markets(
    series_tickers: list[str] | None = None,
    statuses: list[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Fetch macro markets from Kalshi, including archived ones when "settled" is requested.
    """
    series_tickers = series_tickers or MACRO_SERIES_TICKERS
    statuses = statuses or DEFAULT_STATUSES

    markets_by_ticker: dict[str, dict[str, Any]] = {}
    for series_ticker in series_tickers:
        # Archived markets go first so that a live copy of the same ticker wins.
        sources = ["historical"] if "settled" in statuses else []
        for source in [*sources, *statuses]:
            try:
                if source == "historical":
                    markets = fetch_historical_kalshi_markets(series_ticker)
                else:
                    markets = fetch_kalshi_markets(series_ticker, source)
            except Exception as exc:
                LOGGER.warning(
                    "Skipping %s %s markets after Kalshi API error: %s",
                    series_ticker,
                    source,
                    exc,
                )
                continue
            LOGGER.info("Fetched %s %s Kalshi markets for %s", len(markets), source, series_ticker)
            for market in markets:
                markets_by_ticker[str(market["ticker"])] = market
    return list(markets_by_ticker.values())


def store_macro_markets(markets: list[dict[str, Any]]) -> int:
    stored = upsert_market_catalog_rows(
        [catalog_row_from_kalshi_market(market) for market in markets]
    )
    LOGGER.info("Upserted %s macro market_catalog rows", stored)
    return stored


def backfill_macro_markets(
    series_tickers: list[str] | None = None,
    statuses: list[str] | None = None,
) -> int:
    return store_macro_markets(fetch_macro_markets(series_tickers, statuses))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill Kalshi macro markets into market_catalog."
    )
    parser.add_argument(
        "--series",
        action="append",
        choices=MACRO_SERIES_TICKERS,
        help="Series ticker to backfill. Repeatable. Defaults to all supported macro series.",
    )
    parser.add_argument(
        "--status",
        action="append",
        help="Kalshi API status to request. Repeatable. Defaults to open, closed, settled.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    print(backfill_macro_markets(series_tickers=args.series, statuses=args.status))


if __name__ == "__main__":
    main()
