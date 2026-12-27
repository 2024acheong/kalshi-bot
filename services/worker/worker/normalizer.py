from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from core.schemas.market import MarketState, MarketStatus
from worker.orderbook import OrderBook


def _parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def _parse_price(value: Any) -> Decimal | None:
    decimal_value = _parse_decimal(value)
    if decimal_value is None:
        return None
    if abs(decimal_value) > 1:
        return decimal_value / Decimal("100")
    return decimal_value


def _parse_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    return int(Decimal(str(value)))


def _parse_status(value: Any) -> MarketStatus:
    normalized = str(value or "open").strip().lower()
    if normalized in {status.value for status in MarketStatus}:
        return MarketStatus(normalized)
    return MarketStatus.OPEN


def _first_present(*values: Any) -> Any:
    for value in values:
        if value is not None and value != "":
            return value
    return None


def _bid_side(price: Any, size: Any) -> tuple[Decimal | None, int | None]:
    """Kalshi reports a side without bids as a price of 0."""
    bid = _parse_price(price)
    if bid is None or bid <= 0:
        return None, None
    return bid, _parse_int(size)


def _ask_side(price: Any, size: Any) -> tuple[Decimal | None, int | None]:
    """Kalshi reports a side without asks as a price of 1, or 0 in a new market."""
    ask = _parse_price(price)
    if ask is None or not 0 < ask < 1:
        return None, None
    return ask, _parse_int(size)


def _opposite_price(price: Decimal | None) -> Decimal | None:
    return None if price is None else 1 - price


def normalize_market(raw_market: dict[str, Any], *, source: str) -> MarketState:
    """
    Convert a market from Kalshi's REST API, which returns the quotes of this moment.
    """
    yes_bid, yes_bid_size = _bid_side(
        _first_present(raw_market.get("yes_bid_dollars"), raw_market.get("yes_bid")),
        _first_present(raw_market.get("yes_bid_size_fp"), raw_market.get("yes_bid_size")),
    )
    yes_ask, yes_ask_size = _ask_side(
        _first_present(raw_market.get("yes_ask_dollars"), raw_market.get("yes_ask")),
        _first_present(raw_market.get("yes_ask_size_fp"), raw_market.get("yes_ask_size")),
    )
    return MarketState(
        ticker=str(raw_market["ticker"]),
        # Not updated_time: Kalshi leaves that unchanged when only the quotes move.
        timestamp=datetime.now(timezone.utc),
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        yes_bid_size=yes_bid_size,
        yes_ask_size=yes_ask_size,
        last_price=_parse_price(
            _first_present(raw_market.get("last_price_dollars"), raw_market.get("last_price"))
        ),
        # The total, not volume_24h_fp, because websocket updates only carry the total.
        volume_24h=_parse_int(_first_present(raw_market.get("volume_fp"), raw_market.get("volume"))),
        open_interest=_parse_int(
            _first_present(raw_market.get("open_interest_fp"), raw_market.get("open_interest"))
        ),
        close_time=_parse_datetime(raw_market.get("close_time")),
        status=_parse_status(raw_market.get("status")),
        source=source,
        no_bid=_opposite_price(yes_ask),
        no_ask=_opposite_price(yes_bid),
        no_bid_size=yes_ask_size,
        no_ask_size=yes_bid_size,
    )


def apply_ticker_message(market: MarketState, payload: dict[str, Any]) -> MarketState:
    """
    Update the trade statistics from a ticker message.

    Its quotes are left out: they arrive separately from the order book updates, so
    they can be older than the book.
    """
    last_price = _parse_price(payload.get("price_dollars"))
    volume = _parse_int(payload.get("volume_fp"))
    open_interest = _parse_int(payload.get("open_interest_fp"))
    return replace(
        market,
        last_price=market.last_price if last_price is None else last_price,
        volume_24h=market.volume_24h if volume is None else volume,
        open_interest=market.open_interest if open_interest is None else open_interest,
    )


def market_from_orderbook(
    orderbook: OrderBook,
    market: MarketState,
    message: dict[str, Any],
) -> MarketState:
    """
    Combine the quotes of a live order book with the other details known about a market.
    """
    yes_bid, yes_bid_size = orderbook.best_bid("yes")
    no_bid, no_bid_size = orderbook.best_bid("no")
    # Sizes can be fractional. Only whole contracts are traded here.
    yes_size = None if yes_bid_size is None else int(yes_bid_size)
    no_size = None if no_bid_size is None else int(no_bid_size)
    return replace(
        market,
        timestamp=_message_time(message),
        yes_bid=yes_bid,
        yes_ask=_opposite_price(no_bid),
        yes_bid_size=yes_size,
        yes_ask_size=no_size,
        no_bid=no_bid,
        no_ask=_opposite_price(yes_bid),
        no_bid_size=no_size,
        no_ask_size=yes_size,
        source="websocket",
        raw_sequence=_parse_int(message.get("seq")),
    )


def _message_time(message: dict[str, Any]) -> datetime:
    ts_ms = message["msg"].get("ts_ms")
    if ts_ms is None:
        return datetime.now(timezone.utc)
    return datetime.fromtimestamp(int(ts_ms) / 1000, timezone.utc)


def market_catalog_row(raw_market: dict[str, Any], market: MarketState) -> dict[str, Any]:
    return {
        "ticker": market.ticker,
        "title": raw_market.get("title"),
        "category": raw_market.get("category"),
        "close_time": market.close_time,
        "status": market.status.value,
        "synced_at": market.timestamp,
    }


def market_snapshot_row(market: MarketState) -> dict[str, Any]:
    return {
        "ticker": market.ticker,
        "timestamp": market.timestamp,
        "yes_bid": market.yes_bid,
        "yes_ask": market.yes_ask,
        "yes_bid_size": market.yes_bid_size,
        "yes_ask_size": market.yes_ask_size,
        "no_bid": market.no_bid,
        "no_ask": market.no_ask,
        "no_bid_size": market.no_bid_size,
        "no_ask_size": market.no_ask_size,
        "last_price": market.last_price,
        "volume_24h": market.volume_24h,
        "open_interest": market.open_interest,
        "source": market.source,
        "raw_sequence": market.raw_sequence,
    }
