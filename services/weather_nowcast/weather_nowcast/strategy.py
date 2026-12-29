"""Turns a predicted price move into paper trades."""

from __future__ import annotations

import math
from dataclasses import dataclass

FEE_RATE = 0.07
ORDER_CONTRACTS = 10
MIN_EDGE = 0.02
MAX_SPREAD = 0.10
MARKETS_PER_EVENT = 6
# Keeps the shift finite when the market is certain of one range.
VARIANCE_FLOOR = 0.4


@dataclass(frozen=True)
class Range:
    ticker: str
    low: float
    high: float
    middle: float

    @classmethod
    def from_market(cls, market: dict) -> Range:
        floor, cap = market.get("floor_strike"), market.get("cap_strike")
        kind = market["strike_type"]
        if kind == "greater":
            return cls(market["ticker"], floor + 1, math.inf, floor + 2)
        if kind == "less":
            return cls(market["ticker"], -math.inf, cap - 1, cap - 2)
        if kind == "between":
            return cls(market["ticker"], floor, cap, (floor + cap) / 2)
        raise ValueError(f"Unknown strike type {kind!r} for {market['ticker']}")


@dataclass(frozen=True)
class Quote:
    yes_bid: float
    yes_ask: float


@dataclass(frozen=True)
class Trade:
    ticker: str
    side: str
    price: float
    probability: float
    edge: float


def order_fee(price: float, contracts: int) -> float:
    """Kalshi's taker fee, rounded up to a cent per order."""
    return math.ceil(FEE_RATE * price * (1 - price) * contracts * 100 - 1e-9) / 100


def fee_per_contract(price: float) -> float:
    return order_fee(price, ORDER_CONTRACTS) / ORDER_CONTRACTS


def fill_from_asks(asks: list[tuple[float, float]], contracts: int) -> tuple[int, float]:
    """Contracts bought and their average price, using only what the order book offers."""
    bought, cost = 0, 0.0
    for price, size in asks:
        taken = min(int(size), contracts - bought)
        bought += taken
        cost += taken * price
    return bought, cost / bought if bought else 0.0


def range_probabilities(ranges: list[Range], highs: dict[int, float]) -> dict[str, float]:
    return {
        r.ticker: sum(chance for high, chance in highs.items() if r.low <= high <= r.high)
        for r in ranges
    }


def market_probabilities(quotes: dict[str, Quote]) -> dict[str, float]:
    middles = {ticker: (q.yes_bid + q.yes_ask) / 2 for ticker, q in quotes.items()}
    total = sum(middles.values())
    return {ticker: middle / total for ticker, middle in middles.items()}


def mean_high(ranges: list[Range], probabilities: dict[str, float]) -> float:
    return sum(r.middle * probabilities[r.ticker] for r in ranges)


def shift_probabilities(
    ranges: list[Range],
    probabilities: dict[str, float],
    move: float,
) -> dict[str, float]:
    """Move the market's own probabilities so that its average high changes by about `move`."""
    mean = mean_high(ranges, probabilities)
    variance = VARIANCE_FLOOR + sum(
        probabilities[r.ticker] * (r.middle - mean) ** 2 for r in ranges
    )
    weights = {
        r.ticker: probabilities[r.ticker]
        * math.exp(min(max(move * (r.middle - mean) / variance, -3), 3))
        for r in ranges
    }
    total = sum(weights.values())
    return {ticker: weight / total for ticker, weight in weights.items()}


def pick_trades(quotes: dict[str, Quote], probabilities: dict[str, float]) -> list[Trade]:
    trades = []
    for ticker, quote in quotes.items():
        if quote.yes_ask <= 0 or quote.yes_ask - quote.yes_bid > MAX_SPREAD + 1e-9:
            continue
        sides = [
            ("yes", quote.yes_ask, probabilities[ticker]),
            ("no", 1 - quote.yes_bid, 1 - probabilities[ticker]),
        ]
        side, price, probability = max(sides, key=lambda s: s[2] - s[1] - fee_per_contract(s[1]))
        edge = probability - price - fee_per_contract(price)
        if edge > MIN_EDGE and 0 < price < 1:
            trades.append(Trade(ticker, side, round(price, 4), probability, edge))
    return trades
