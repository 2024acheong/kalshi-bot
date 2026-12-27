from datetime import datetime, timezone
from decimal import Decimal

from core.schemas.market import MarketStatus
from worker.cache import serialize_market_state
from worker.normalization import (
    market_catalog_row,
    market_snapshot_row,
    normalize_market,
)


def test_normalize_market_maps_kalshi_payload() -> None:
    raw_market = {
        "ticker": "KXHIGHNY-26DEC27-B45.5",
        "title": "Will the maximum temperature be 45-46° on Dec 27, 2026?",
        "category": "Climate and Weather",
        "close_time": "2026-12-28T04:59:00Z",
        "updated_time": "2026-12-26T15:00:00.910418Z",
        "status": "active",
        "yes_bid_dollars": "0.4400",
        "yes_ask_dollars": "0.4600",
        "yes_bid_size_fp": "120.50",
        "yes_ask_size_fp": "80.00",
        "no_bid_dollars": "0.5400",
        "no_ask_dollars": "0.5600",
        "last_price_dollars": "0.4500",
        "volume_fp": "5000.25",
        "volume_24h_fp": "700.00",
        "open_interest_fp": "1500.00",
    }

    before = datetime.now(timezone.utc)
    market = normalize_market(raw_market, source="rest_poll")

    assert market.ticker == "KXHIGHNY-26DEC27-B45.5"
    # updated_time does not move with the quotes, so it cannot date them.
    assert before <= market.timestamp <= datetime.now(timezone.utc)
    assert (market.yes_bid, market.yes_ask) == (Decimal("0.44"), Decimal("0.46"))
    assert (market.no_bid, market.no_ask) == (Decimal("0.54"), Decimal("0.56"))
    assert (market.yes_bid_size, market.yes_ask_size) == (120, 80)
    assert (market.no_bid_size, market.no_ask_size) == (80, 120)
    assert (market.volume_24h, market.open_interest) == (5000, 1500)
    assert market.status == MarketStatus.OPEN

    catalog_row = market_catalog_row(raw_market, market)
    snapshot_row = market_snapshot_row(market)

    assert catalog_row["ticker"] == market.ticker
    assert catalog_row["status"] == "open"
    assert snapshot_row["last_price"] == Decimal("0.45")
    assert snapshot_row["no_ask"] == Decimal("0.56")
    assert snapshot_row["source"] == "rest_poll"


def test_normalize_market_leaves_out_quotes_nobody_is_offering() -> None:
    market = normalize_market(
        {
            "ticker": "KXHIGHNY-26DEC27-T53",
            "status": "active",
            "yes_bid_dollars": "0.0000",
            "yes_bid_size_fp": "0.00",
            "yes_ask_dollars": "0.0100",
            "yes_ask_size_fp": "2529.70",
            "no_bid_dollars": "0.9900",
            "no_ask_dollars": "1.0000",
        },
        source="rest_poll",
    )

    assert (market.yes_bid, market.yes_bid_size) == (None, None)
    assert (market.no_ask, market.no_ask_size) == (None, None)
    assert (market.yes_ask, market.yes_ask_size) == (Decimal("0.01"), 2529)
    assert (market.no_bid, market.no_bid_size) == (Decimal("0.99"), 2529)


def test_normalize_market_accepts_decimal_price_inputs() -> None:
    market = normalize_market(
        {
            "ticker": "KXBTC-26APR-B95000",
            "status": "open",
            "yes_bid": "0.45",
            "yes_ask": "0.47",
            "last_price": "0.46",
            "last_price_ts": "2026-04-05T13:30:00Z",
        },
        source="rest_poll",
    )

    assert market.yes_bid == Decimal("0.45")
    assert market.yes_ask == Decimal("0.47")
    assert market.last_price == Decimal("0.46")


def test_serialize_market_state_for_redis() -> None:
    market = normalize_market(
        {
            "ticker": "KXETH-26APR-B2000",
            "status": "open",
            "yes_bid": "51",
            "yes_ask": "52",
            "last_price_ts": "2026-04-05T14:00:00Z",
        },
        source="rest_poll",
    )

    serialized = serialize_market_state(market)

    assert '"ticker": "KXETH-26APR-B2000"' in serialized
    assert '"yes_bid": "0.51"' in serialized
    assert '"source": "rest_poll"' in serialized
