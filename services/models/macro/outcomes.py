from __future__ import annotations

import logging
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from services.models.macro.backfill_markets import fetch_macro_markets
from services.models.macro.estimator import MacroEstimator
from services.models.macro.features import (
    clean_observations,
    derive_metric_observations,
    find_metric_value_for_target,
    normalize_threshold_for_metric,
)
from services.models.shared.model_registry import get_supabase_client
from services.models.shared.pagination import fetch_all_rows

LOGGER = logging.getLogger(__name__)
# The estimator reads every "-T" ticker as "above the threshold".
SUPPORTED_STRIKE_TYPES = {"greater", "greater_or_equal"}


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


def parse_macro_market_ticker(ticker: str) -> dict[str, Any] | None:
    parser = MacroEstimator.__new__(MacroEstimator)
    return parser._parse_ticker(ticker)


def _fetch_indicator_rows(fred_series_id: str) -> list[dict[str, Any]]:
    client = get_supabase_client()
    return fetch_all_rows(
        lambda: client.table("macro_indicator_series")
        .select("observation_date,value")
        .eq("series_id", fred_series_id)
        .order("observation_date", desc=False)
    )


def _has_usable_result(market: dict[str, Any]) -> bool:
    """
    True once Kalshi has paid the market out as a plain yes or no.
    """
    return (
        market.get("status") == "finalized"
        and market.get("result") in {"yes", "no"}
        and (market.get("strike_type") or "greater") in SUPPORTED_STRIKE_TYPES
    )


def _observation_date_for_market(
    metric_id: str,
    ticker_date: date,
    closed_at: datetime | None,
) -> date:
    """
    Find the date of the FRED observation that settled the market.
    """
    if metric_id == "fed_upper_bound" and closed_at is not None:
        # FRED shows a new target range from the day after the Fed announces it.
        return closed_at.date() + timedelta(days=1)
    if metric_id == "gdp_annualized":
        # GDP tickers carry the release date, and the release covers the previous
        # quarter. FRED dates a quarter by its first day.
        quarter_start_month = (ticker_date.month - 1) // 3 * 3 + 1
        if quarter_start_month == 1:
            return date(ticker_date.year - 1, 10, 1)
        return date(ticker_date.year, quarter_start_month - 3, 1)
    return ticker_date


def build_outcome_row(
    market: dict[str, Any],
    indicator_rows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """
    Label a settled market with Kalshi's own result.

    FRED only supplies the actual value and its date. It is revised and unrounded,
    so comparing it with the threshold can disagree with how Kalshi settled.
    """
    if not _has_usable_result(market):
        return None
    ticker = str(market.get("ticker") or "")
    parsed = parse_macro_market_ticker(ticker)
    if parsed is None:
        return None

    raw_observations = clean_observations(indicator_rows)
    metric_observations = derive_metric_observations(raw_observations, str(parsed["metric_id"]))
    resolved_at = _parse_datetime(market.get("close_time")) or _parse_datetime(
        market.get("resolved_at")
    )
    target_date = _observation_date_for_market(
        str(parsed["metric_id"]),
        parsed["target_date"],
        resolved_at,
    )

    actual = find_metric_value_for_target(
        metric_observations,
        target_date,
        str(parsed["metric_id"]),
    )
    if actual is None:
        LOGGER.info("No macro actual value available yet for %s", ticker)
        return None

    actual_date, actual_value = actual
    threshold = normalize_threshold_for_metric(
        str(parsed["metric_id"]),
        float(parsed.get("raw_threshold", parsed["threshold"])),
    )
    return {
        "ticker": ticker,
        "series": str(parsed["series"]),
        "metric_id": str(parsed["metric_id"]),
        "fred_series_id": str(parsed["fred_series_id"]),
        "target_date": actual_date.isoformat(),
        "threshold": round(threshold, 4),
        "actual_value": round(float(actual_value), 4),
        "yes_resolved": market["result"] == "yes",
        "resolved_at": resolved_at.isoformat() if resolved_at is not None else None,
        "source": "kalshi_settlement",
    }


def store_macro_market_outcomes(outcomes: list[dict[str, Any]]) -> int:
    client = get_supabase_client()
    for start in range(0, len(outcomes), 500):
        client.table("macro_market_outcomes").upsert(
            outcomes[start : start + 500], on_conflict="ticker"
        ).execute()
    return len(outcomes)


def collect_macro_market_outcomes(markets: list[dict[str, Any]] | None = None) -> int:
    """
    Build and upsert real macro outcome labels from settled Kalshi markets.

    Pass the markets as Kalshi returns them: market_catalog does not keep the result.
    """
    if markets is None:
        markets = fetch_macro_markets(statuses=["settled"])
    rows_by_series: dict[str, list[dict[str, Any]]] = {}
    outcomes: list[dict[str, Any]] = []
    for market in markets:
        if not _has_usable_result(market):
            continue
        parsed = parse_macro_market_ticker(str(market.get("ticker") or ""))
        if parsed is None:
            continue
        fred_series_id = str(parsed["fred_series_id"])
        if fred_series_id not in rows_by_series:
            rows_by_series[fred_series_id] = _fetch_indicator_rows(fred_series_id)
        outcome = build_outcome_row(market, rows_by_series[fred_series_id])
        if outcome is not None:
            outcomes.append(outcome)
    stored = store_macro_market_outcomes(outcomes)
    LOGGER.info("Stored %s macro market outcomes", stored)
    return stored


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(collect_macro_market_outcomes())
