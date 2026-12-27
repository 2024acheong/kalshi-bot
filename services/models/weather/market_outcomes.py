from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from services.models.shared.model_registry import get_supabase_client
from services.models.weather.backfill_markets import fetch_weather_markets
from services.models.weather.estimator import WeatherEnsembleEstimator

LOGGER = logging.getLogger(__name__)
SUPPORTED_STRIKE_TYPES = {"greater", "less", "between"}
CITY_ALIASES = {
    "NYC": "NY",
    "LAX": "LA",
}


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


def _canonical_city_code(city_code: Any) -> str:
    normalized = str(city_code).upper()
    return CITY_ALIASES.get(normalized, normalized)


def parse_weather_market_ticker(ticker: str) -> dict[str, Any] | None:
    parser = WeatherEnsembleEstimator.__new__(WeatherEnsembleEstimator)
    return parser._parse_ticker(ticker)


def _settled_temperature(market: dict[str, Any]) -> float | None:
    """
    Return the temperature Kalshi settled on, once the market has paid out.
    """
    if market.get("status") != "finalized" or market.get("result") not in {"yes", "no"}:
        return None
    try:
        return float(market.get("expiration_value") or "")
    except ValueError:
        return None


def build_weather_market_outcome_row(market: dict[str, Any]) -> dict[str, Any] | None:
    """
    Label a settled market with Kalshi's own result and temperature.
    """
    ticker = str(market.get("ticker") or "")
    parsed = parse_weather_market_ticker(ticker)
    actual_value = _settled_temperature(market)
    if parsed is None or actual_value is None:
        return None

    strike_type = market.get("strike_type")
    if strike_type not in SUPPORTED_STRIKE_TYPES:
        LOGGER.info("Unsupported weather strike type %s for %s", strike_type, ticker)
        return None

    threshold_f = float(parsed["threshold_f"])
    lower_f = float(parsed["lower_f"]) if strike_type == "between" else None
    upper_f = float(parsed["upper_f"]) if strike_type == "between" else None
    resolved_at = _parse_datetime(market.get("settlement_ts")) or _parse_datetime(
        market.get("close_time")
    )
    return {
        "ticker": ticker,
        "series": str(parsed["series"]),
        "kind": str(parsed["kind"]),
        "city_code": _canonical_city_code(parsed["city_code"]),
        "target_date": parsed["target_date"].isoformat(),
        "strike_type": strike_type,
        "threshold_f": round(threshold_f, 2),
        "lower_f": lower_f,
        "upper_f": upper_f,
        "actual_value_f": round(actual_value, 2),
        "yes_resolved": market["result"] == "yes",
        "resolved_at": resolved_at.isoformat() if resolved_at is not None else None,
        "source": "kalshi_settlement",
    }


def store_weather_market_outcomes(outcomes: list[dict[str, Any]]) -> int:
    client = get_supabase_client()
    for start in range(0, len(outcomes), 500):
        client.table("weather_market_outcomes").upsert(
            outcomes[start : start + 500], on_conflict="ticker"
        ).execute()
    return len(outcomes)


def collect_weather_market_outcomes(markets: list[dict[str, Any]] | None = None) -> int:
    """
    Build and upsert weather market YES/NO labels from settled markets.

    Pass the markets as Kalshi returns them: market_catalog does not keep the result.
    """
    if markets is None:
        markets = fetch_weather_markets(statuses=["settled"])
    outcomes = [
        outcome
        for market in markets
        if (outcome := build_weather_market_outcome_row(market)) is not None
    ]
    stored = store_weather_market_outcomes(outcomes)
    LOGGER.info("Stored %s weather market outcomes", stored)
    return stored


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(collect_weather_market_outcomes())
