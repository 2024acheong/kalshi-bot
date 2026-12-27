from __future__ import annotations

import pytest
import httpx

from core.weather_markets import WEATHER_SERIES_TICKERS
from worker.ticker_discovery import (
    MICROSTRUCTURE_SERIES_TICKERS,
    TickerDiscoveryConfig,
    discover_live_tickers,
    refresh_live_tickers,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class StubClient:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def list_markets(
        self,
        *,
        cursor: str | None = None,
        status: str = "open",
        limit: int = 200,
        series_ticker: str | None = None,
    ):
        self.calls.append(
            {
                "cursor": cursor,
                "status": status,
                "limit": limit,
                "series_ticker": series_ticker,
            }
        )
        if series_ticker:
            return (
                [
                    {
                        "ticker": f"{series_ticker}-26JAN-T1",
                        "status": "open",
                        "volume": 50,
                        "open_interest": 100,
                        "yes_bid": 45,
                        "yes_ask": 47,
                        "yes_bid_size": 10,
                        "yes_ask_size": 10,
                    }
                ],
                None,
            )
        if cursor is None:
            return (
                [
                    {
                        "ticker": "NO_ASK",
                        "status": "open",
                        "volume": 999,
                        "yes_bid": 45,
                        "yes_bid_size": 10,
                    },
                    {
                        "ticker": "CLOSED",
                        "status": "closed",
                        "volume": 999,
                        "yes_bid": 45,
                        "yes_ask": 47,
                        "yes_bid_size": 10,
                        "yes_ask_size": 10,
                    },
                    {
                        "ticker": "LOWVOL",
                        "status": "open",
                        "volume": 0,
                        "yes_bid": 45,
                        "yes_ask": 47,
                        "yes_bid_size": 10,
                        "yes_ask_size": 10,
                    },
                    {
                        "ticker": "SECOND",
                        "status": "open",
                        "volume": 100,
                        "open_interest": 50,
                        "yes_bid": 45,
                        "yes_ask": 47,
                        "yes_bid_size": 10,
                        "yes_ask_size": 10,
                    },
                ],
                "next",
            )
        return (
            [
                {
                    "ticker": "FIRST",
                    "status": "open",
                    "volume": 200,
                    "open_interest": 100,
                    "yes_bid": 48,
                    "yes_ask": 49,
                    "yes_bid_size": 10,
                    "yes_ask_size": 10,
                },
                {
                    "ticker": "THIRD",
                    "status": "open",
                    "volume": 50,
                    "open_interest": 0,
                    "yes_bid_dollars": "0.40",
                    "yes_ask_dollars": "0.42",
                    "yes_bid_size_fp": "5",
                    "yes_ask_size_fp": "5",
                },
            ],
            None,
        )


class RateLimitedSeriesClient:
    async def list_markets(
        self,
        *,
        cursor: str | None = None,
        status: str = "open",
        limit: int = 200,
        series_ticker: str | None = None,
    ):
        del cursor, status, limit
        if series_ticker == "RATE_LIMITED":
            request = httpx.Request("GET", "https://example.test/markets")
            response = httpx.Response(429, request=request)
            raise httpx.HTTPStatusError(
                "rate limited",
                request=request,
                response=response,
            )
        return (
            [
                {
                    "ticker": f"{series_ticker}-26JAN-T1",
                    "status": "open",
                    "volume": 50,
                    "yes_bid": 45,
                    "yes_ask": 47,
                    "yes_bid_size": 10,
                    "yes_ask_size": 10,
                }
            ],
            None,
        )


@pytest.mark.anyio
async def test_discover_live_tickers_filters_and_ranks_microstructure_markets() -> None:
    client = StubClient()

    tickers = await discover_live_tickers(
        client,
        TickerDiscoveryConfig(
            strategy_name="custom_strategy",
            limit=3,
            min_volume=1,
            max_pages=3,
            series_tickers=(),
        ),
    )

    assert tickers == ["FIRST", "SECOND", "THIRD"]
    assert [call["cursor"] for call in client.calls] == [None, "next"]
    assert {call["series_ticker"] for call in client.calls} == {None}


@pytest.mark.anyio
async def test_spread_capture_discovery_uses_preferred_liquid_series() -> None:
    client = StubClient()

    tickers = await discover_live_tickers(
        client,
        TickerDiscoveryConfig(
            strategy_name="spread_capture",
            limit=2,
            min_volume=0,
            series_tickers=("KXBTCD", "KXNASDAQ100"),
        ),
    )

    assert tickers == ["KXBTCD-26JAN-T1", "KXNASDAQ100-26JAN-T1"]
    assert [call["series_ticker"] for call in client.calls] == ["KXBTCD", "KXNASDAQ100"]


@pytest.mark.anyio
async def test_discover_live_tickers_uses_macro_series_for_macro_strategy() -> None:
    client = StubClient()

    tickers = await discover_live_tickers(
        client,
        TickerDiscoveryConfig(
            strategy_name="calibration_mispricing_macro",
            limit=2,
            series_tickers=("KXCPI", "KXGDP"),
        ),
    )

    assert tickers == ["KXCPI-26JAN-T1", "KXGDP-26JAN-T1"]
    assert [call["series_ticker"] for call in client.calls] == ["KXCPI", "KXGDP"]


@pytest.mark.anyio
async def test_discover_live_tickers_skips_rate_limited_series() -> None:
    tickers = await discover_live_tickers(
        RateLimitedSeriesClient(),
        TickerDiscoveryConfig(
            strategy_name="calibration_mispricing_weather",
            limit=3,
            series_tickers=("RATE_LIMITED", "KXHIGHNY"),
        ),
    )

    assert tickers == ["KXHIGHNY-26JAN-T1"]


@pytest.mark.anyio
async def test_weather_strategy_searches_every_weather_series() -> None:
    client = StubClient()

    await discover_live_tickers(
        client,
        TickerDiscoveryConfig(strategy_name="calibration_mispricing_weather"),
    )

    assert [call["series_ticker"] for call in client.calls] == list(WEATHER_SERIES_TICKERS)


def test_microstructure_weather_series_exist() -> None:
    weather = {ticker for ticker in MICROSTRUCTURE_SERIES_TICKERS if ticker.startswith("KXHIGH")}

    assert weather and weather <= set(WEATHER_SERIES_TICKERS)


class RefreshClient:
    def __init__(self, open_markets: list[dict]) -> None:
        self.open_markets = {market["ticker"]: market for market in open_markets}
        self.list_calls = 0

    async def get_markets(self, tickers: list[str]) -> list[dict]:
        return [self.open_markets[ticker] for ticker in tickers if ticker in self.open_markets]

    async def list_markets(self, **_kwargs):
        self.list_calls += 1
        return list(self.open_markets.values()), None


def quoted(ticker: str, volume: int, **overrides) -> dict:
    return {
        "ticker": ticker,
        "status": "active",
        "volume": volume,
        "yes_bid": 45,
        "yes_ask": 47,
        **overrides,
    }


REFRESH_CONFIG = TickerDiscoveryConfig(limit=2, series_tickers=("SERIES",))


@pytest.mark.anyio
async def test_refresh_replaces_only_closed_markets() -> None:
    client = RefreshClient([quoted("KEPT", 1), quoted("BEST", 90), quoted("SECOND", 50)])

    tickers = await refresh_live_tickers(
        client, REFRESH_CONFIG, watched=["CLOSED", "KEPT"], held=set()
    )

    assert tickers == ["KEPT", "BEST"]


@pytest.mark.anyio
async def test_refresh_skips_discovery_while_every_market_is_tradable() -> None:
    client = RefreshClient([quoted("A", 1), quoted("B", 1), quoted("BEST", 90)])

    tickers = await refresh_live_tickers(client, REFRESH_CONFIG, watched=["A", "B"], held=set())

    assert tickers == ["A", "B"]
    assert client.list_calls == 0


@pytest.mark.anyio
async def test_refresh_keeps_held_markets_until_they_close() -> None:
    client = RefreshClient([quoted("A", 1), quoted("B", 1), quoted("HELD", 1, yes_bid=0)])

    tickers = await refresh_live_tickers(
        client, REFRESH_CONFIG, watched=["A", "HELD"], held={"HELD", "HELD_CLOSED"}
    )

    assert tickers == ["A", "B", "HELD"]
