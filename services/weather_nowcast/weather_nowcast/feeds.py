"""Read-only calls to aviationweather.gov and Kalshi's public API. Nothing here can log in."""

from __future__ import annotations

import time
from collections import defaultdict

import httpx

from weather_nowcast.metar import Report, parse_report
from weather_nowcast.strategy import MARKETS_PER_EVENT, Quote, Range

METAR_URL = "https://aviationweather.gov/api/data/metar"
KALSHI_URL = "https://api.elections.kalshi.com/trade-api/v2"
# Decisions end 16 hours into the day.
REPORT_HOURS = 18
MAX_ATTEMPTS = 6

# [price, contracts], cheapest first.
Asks = list[tuple[float, float]]


class Feeds:
    def __init__(self, client: httpx.Client) -> None:
        self._client = client
        self._ranges: dict[str, list[Range]] = {}

    def reports(self, stations: tuple[str, ...]) -> dict[str, list[Report]]:
        rows = self._get(
            METAR_URL, {"ids": ",".join(stations), "hours": REPORT_HOURS, "format": "json"}
        )
        found: dict[str, dict[float, Report]] = defaultdict(dict)
        for row in rows:
            found[row["icaoId"]][row["obsTime"]] = parse_report(row["obsTime"], row["rawOb"])
        return {station: [r for _, r in sorted(found[station].items())] for station in stations}

    def ranges(self, event_ticker: str) -> list[Range]:
        """The event's markets. They never change once listed, so each event is read once."""
        if event_ticker not in self._ranges:
            markets = self._get(f"{KALSHI_URL}/markets", {"event_ticker": event_ticker})["markets"]
            ranges = [Range.from_market(market) for market in markets]
            if len(ranges) != MARKETS_PER_EVENT:
                return ranges
            self._ranges[event_ticker] = ranges
        return self._ranges[event_ticker]

    def markets_by_ticker(self, tickers: list[str]) -> list[dict]:
        return self._get(
            f"{KALSHI_URL}/markets", {"tickers": ",".join(tickers), "limit": len(tickers)}
        )["markets"]

    def order_books(self, tickers: list[str]) -> dict[str, OrderBook]:
        books = self._get(f"{KALSHI_URL}/markets/orderbooks", {"tickers": tickers})["orderbooks"]
        return {book["ticker"]: OrderBook(book["orderbook_fp"]) for book in books}

    def _get(self, url: str, params: dict):
        for attempt in range(MAX_ATTEMPTS):
            last_attempt = attempt == MAX_ATTEMPTS - 1
            try:
                response = self._client.get(url, params=params)
            except httpx.TransportError:
                if last_attempt:
                    raise
            else:
                retryable = response.status_code == 429 or response.status_code >= 500
                if last_attempt or not retryable:
                    response.raise_for_status()
                    return response.json()
            time.sleep(0.5 * 2**attempt)


class OrderBook:
    """Kalshi lists only bids. A bid for one side is an offer to sell the other."""

    def __init__(self, book: dict) -> None:
        self._bids = {
            side: sorted(
                ((float(price), float(size)) for price, size in book.get(f"{side}_dollars") or []),
                reverse=True,
            )
            for side in ("yes", "no")
        }

    def quote(self) -> Quote:
        yes, no = self._bids["yes"], self._bids["no"]
        return Quote(
            yes_bid=yes[0][0] if yes else 0.0,
            yes_ask=round(1 - no[0][0], 4) if no else 1.0,
        )

    def asks(self, side: str) -> Asks:
        other = "no" if side == "yes" else "yes"
        return [(round(1 - price, 4), size) for price, size in self._bids[other]]
