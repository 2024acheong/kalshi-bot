from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from services.models.shared.kalshi_markets import fetch_kalshi_markets
from services.models.shared.model_registry import get_supabase_client

LOGGER = logging.getLogger(__name__)
DEFAULT_STATUSES = ["closed", "settled"]


# Kalshi's naming is not regular, so these are listed instead of built from city codes.
WEATHER_SERIES_TICKERS = [
    "KXHIGHNY",
    "KXHIGHCHI",
    "KXHIGHMIA",
    "KXHIGHAUS",
    "KXHIGHPHIL",
    "KXHIGHTDAL",
    "KXHIGHTHOU",
    "KXHIGHLAX",
    "KXLOWTNYC",
    "KXLOWTCHI",
    "KXLOWTMIA",
    "KXLOWTAUS",
    "KXLOWTPHIL",
    "KXLOWTDAL",
    "KXLOWTHOU",
    "KXLOWTLAX",
]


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
    close_time = _parse_datetime(market.get("close_time"))
    return {
        "ticker": ticker,
        "title": market.get("title") or ticker,
        "category": market.get("category") or "weather",
        "close_time": close_time.isoformat() if close_time is not None else None,
        "status": _catalog_status(market.get("status"), market.get("result")),
        "synced_at": synced_at.isoformat(),
    }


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


def fetch_weather_markets(
    series_tickers: list[str] | None = None,
    statuses: list[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Fetch weather markets as Kalshi returns them.

    Kalshi's archive of older markets is left out: training also needs our own
    forecasts from before each market's date, and those do not go back that far.
    """
    series_tickers = series_tickers or WEATHER_SERIES_TICKERS
    statuses = statuses or DEFAULT_STATUSES

    markets_by_ticker: dict[str, dict[str, Any]] = {}
    for series_ticker in series_tickers:
        for status in statuses:
            try:
                markets = fetch_kalshi_markets(series_ticker, status)
            except Exception as exc:
                LOGGER.warning(
                    "Skipping %s status=%s after Kalshi API error: %s",
                    series_ticker,
                    status,
                    exc,
                )
                continue
            LOGGER.info(
                "Fetched %s Kalshi markets for %s status=%s",
                len(markets),
                series_ticker,
                status,
            )
            for market in markets:
                markets_by_ticker[str(market["ticker"])] = market
    return list(markets_by_ticker.values())


def store_weather_markets(markets: list[dict[str, Any]]) -> int:
    stored = upsert_market_catalog_rows(
        [catalog_row_from_kalshi_market(market) for market in markets]
    )
    LOGGER.info("Upserted %s weather market_catalog rows", stored)
    return stored


def backfill_weather_markets(
    series_tickers: list[str] | None = None,
    statuses: list[str] | None = None,
) -> int:
    return store_weather_markets(fetch_weather_markets(series_tickers, statuses))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill closed/settled Kalshi weather markets into market_catalog."
    )
    parser.add_argument(
        "--series",
        action="append",
        help="Series ticker to backfill, e.g. KXHIGHNY. Repeatable.",
    )
    parser.add_argument(
        "--status",
        action="append",
        help="Kalshi API status to request. Repeatable. Defaults to closed, settled.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    print(backfill_weather_markets(series_tickers=args.series, statuses=args.status))


if __name__ == "__main__":
    main()
