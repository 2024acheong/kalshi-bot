from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from worker.cache import InMemoryMarketCache
from worker.config import WorkerSettings
from worker.kalshi import KalshiRestClient
from worker.repository import InMemoryMarketRepository
from worker.service import IngestionService


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class StubKalshiClient:
    def __init__(self, markets: list[dict]) -> None:
        self._markets = markets
        self.get_markets_calls: list[list[str]] = []
        self.list_markets_calls = 0

    async def get_markets(self, tickers: list[str]) -> list[dict]:
        self.get_markets_calls.append(tickers)
        return [market for market in self._markets if market["ticker"] in tickers]

    async def list_markets(
        self,
        *,
        cursor: str | None = None,
        status: str = "open",
        limit: int = 200,
    ) -> tuple[list[dict], str | None]:
        del cursor, status, limit
        self.list_markets_calls += 1
        return self._markets, None


class StubWebSocketClient:
    def __init__(self, message: dict | None = None) -> None:
        self._message = message
        self.stopped = False
        self.updated_tickers: list[list[str]] = []

    async def update_tickers(self, tickers: list[str]) -> None:
        self.updated_tickers.append(tickers)

    async def run(self) -> None:
        return None

    def stop(self) -> None:
        self.stopped = True


class FailingSnapshotRepository(InMemoryMarketRepository):
    async def insert_snapshot(self, market):
        raise RuntimeError(f"foreign key violation for {market.ticker}")


@pytest.mark.anyio
async def test_run_syncs_catalog_before_websocket_loop() -> None:
    now = datetime.now(timezone.utc)
    repository = InMemoryMarketRepository()
    cache = InMemoryMarketCache()
    service = IngestionService(
        tickers=["KXBTC-26APR-B90000"],
        settings=WorkerSettings(),
        kalshi_client=StubKalshiClient(
            [
                {
                    "ticker": "KXBTC-26APR-B90000",
                    "title": "BTC above 90k by Apr 26?",
                    "status": "open",
                    "last_price_ts": now.isoformat(),
                    "yes_bid": "44",
                    "yes_ask": "46",
                }
            ]
        ),
        repository=repository,
        cache=cache,
        websocket_client=StubWebSocketClient(),
    )

    await service._sync_catalog()

    assert len(repository.catalog_rows) == 1
    assert repository.catalog_rows[0]["ticker"] == "KXBTC-26APR-B90000"


@pytest.mark.anyio
async def test_run_with_no_tickers_skips_ingestion_loops(caplog) -> None:
    service = IngestionService(
        tickers=[],
        settings=WorkerSettings(),
        kalshi_client=StubKalshiClient([]),
        repository=InMemoryMarketRepository(),
        cache=InMemoryMarketCache(),
        websocket_client=StubWebSocketClient(),
    )

    await service.run()

    assert service._running is False
    assert "No watched tickers configured" in caplog.text


TICKER = "KXHIGHNY-26DEC27-B45.5"


def catalog_market(**changes) -> dict:
    return {
        "ticker": TICKER,
        "title": "Will the maximum temperature be 45-46° on Dec 27, 2026?",
        "status": "active",
        "close_time": "2026-12-28T04:59:00Z",
        "yes_bid_dollars": "0.2000",
        "yes_ask_dollars": "0.2200",
        "yes_bid_size_fp": "10.00",
        "yes_ask_size_fp": "10.00",
        "last_price_dollars": "0.2100",
        "volume_fp": "100.00",
        "open_interest_fp": "50.00",
        **changes,
    }


def book_snapshot(*, seq: int = 1, **sides) -> dict:
    """An orderbook_snapshot message in the format Kalshi documents."""
    return {
        "type": "orderbook_snapshot",
        "sid": 1,
        "seq": seq,
        "msg": {"market_ticker": TICKER, "market_id": "9b0f6b43", "clock": 1, **sides},
    }


def book_delta(side: str, price: str, delta: str, *, seq: int = 2, ts_ms=None) -> dict:
    payload = {
        "market_ticker": TICKER,
        "market_id": "9b0f6b43",
        "clock": seq,
        "price_dollars": price,
        "delta_fp": delta,
        "side": side,
    }
    if ts_ms is not None:
        payload["ts_ms"] = ts_ms
    return {"type": "orderbook_delta", "sid": 1, "seq": seq, "msg": payload}


def ticker_message(**changes) -> dict:
    return {
        "type": "ticker",
        "sid": 2,
        "msg": {
            "market_ticker": TICKER,
            "price_dollars": "0.4500",
            "yes_bid_dollars": "0.3000",
            "yes_ask_dollars": "0.3100",
            "volume_fp": "250.00",
            "open_interest_fp": "90.00",
            "ts_ms": 1798333200000,
            **changes,
        },
    }


TWO_SIDED = {
    "yes_dollars_fp": [["0.4400", "120.00"], ["0.4500", "100.00"]],
    "no_dollars_fp": [["0.5300", "60.00"], ["0.5400", "80.50"]],
}


async def make_feed(repository=None, **market_changes):
    """A service that knows one market, and the list of updates it sends to strategies."""
    dispatched = []

    async def on_market_update(market):
        dispatched.append(market)

    service = IngestionService(
        tickers=[TICKER],
        settings=WorkerSettings(),
        kalshi_client=StubKalshiClient([catalog_market(**market_changes)]),
        repository=repository or InMemoryMarketRepository(),
        cache=InMemoryMarketCache(),
        websocket_client=StubWebSocketClient(),
        on_market_update=on_market_update,
    )
    await service._sync_catalog()
    return service, dispatched


@pytest.mark.anyio
async def test_order_book_snapshot_sets_both_sides() -> None:
    service, dispatched = await make_feed()

    await service._handle_websocket_message(book_snapshot(seq=7, **TWO_SIDED))

    [market] = dispatched
    assert (market.yes_bid, market.yes_ask) == (Decimal("0.45"), Decimal("0.46"))
    assert (market.no_bid, market.no_ask) == (Decimal("0.54"), Decimal("0.55"))
    assert (market.yes_bid_size, market.yes_ask_size) == (100, 80)
    assert (market.no_bid_size, market.no_ask_size) == (80, 100)
    assert market.source == "websocket"
    assert market.raw_sequence == 7
    assert market.close_time == datetime(2026, 12, 28, 4, 59, tzinfo=timezone.utc)
    assert f"market:{TICKER}:state" in service._cache.data


@pytest.mark.anyio
async def test_missing_side_is_not_filled_from_the_catalog() -> None:
    service, dispatched = await make_feed()

    await service._handle_websocket_message(
        book_snapshot(no_dollars_fp=[["0.9900", "2529.70"]])
    )

    [market] = dispatched
    assert (market.yes_bid, market.yes_ask) == (None, Decimal("0.01"))
    assert (market.no_bid, market.no_ask) == (Decimal("0.99"), None)
    assert market.no_ask_size is None


@pytest.mark.anyio
async def test_order_book_deltas_move_the_best_quotes() -> None:
    service, dispatched = await make_feed()
    await service._handle_websocket_message(book_snapshot(**TWO_SIDED))

    await service._handle_websocket_message(book_delta("no", "0.5400", "-80.50"))
    assert (dispatched[-1].yes_ask, dispatched[-1].yes_ask_size) == (Decimal("0.47"), 60)

    # Prices can be finer than one cent.
    await service._handle_websocket_message(
        book_delta("yes", "0.4550", "25.00", seq=3, ts_ms=1798333200000)
    )
    assert (dispatched[-1].yes_bid, dispatched[-1].yes_bid_size) == (Decimal("0.455"), 25)
    assert dispatched[-1].no_ask == Decimal("0.545")
    assert dispatched[-1].timestamp == datetime.fromtimestamp(1798333200, timezone.utc)


@pytest.mark.anyio
async def test_new_book_is_dispatched_even_if_polling_saw_the_same_quotes() -> None:
    service, dispatched = await make_feed()
    await service._reconcile_via_rest([TICKER])

    await service._handle_websocket_message(
        book_snapshot(yes_dollars_fp=[["0.2000", "10.00"]], no_dollars_fp=[["0.7800", "10.00"]])
    )

    assert [market.source for market in dispatched] == ["rest_snapshot", "websocket"]


@pytest.mark.anyio
async def test_changes_below_the_best_quotes_are_not_dispatched() -> None:
    service, dispatched = await make_feed()
    await service._handle_websocket_message(book_snapshot(**TWO_SIDED))

    await service._handle_websocket_message(book_delta("yes", "0.4400", "5.00"))

    assert len(dispatched) == 1


@pytest.mark.anyio
async def test_crossed_quotes_are_not_dispatched() -> None:
    service, dispatched = await make_feed()
    await service._handle_websocket_message(book_snapshot(**TWO_SIDED))

    await service._handle_websocket_message(book_delta("yes", "0.4700", "10.00", seq=2))
    assert len(dispatched) == 1

    await service._handle_websocket_message(book_delta("no", "0.5400", "-80.50", seq=3))
    await service._handle_websocket_message(book_delta("no", "0.5300", "-60.00", seq=4))
    assert dispatched[-1].yes_bid == Decimal("0.47")


@pytest.mark.anyio
async def test_ticker_message_updates_statistics_but_not_quotes() -> None:
    service, dispatched = await make_feed()

    await service._handle_websocket_message(ticker_message())
    assert dispatched == []  # There is no book to quote from yet.

    await service._handle_websocket_message(book_snapshot(**TWO_SIDED))
    await service._handle_websocket_message(ticker_message(volume_fp="300.00"))

    market = dispatched[-1]
    assert (market.yes_bid, market.no_ask) == (Decimal("0.45"), Decimal("0.55"))
    assert market.last_price == Decimal("0.45")
    assert (market.volume_24h, market.open_interest) == (300, 90)


@pytest.mark.anyio
async def test_polling_takes_over_from_a_lost_connection_until_books_return() -> None:
    service, dispatched = await make_feed()
    await service._handle_websocket_message(book_snapshot(**TWO_SIDED))

    # A poll that was already running must not replace the newer live book.
    await service._reconcile_via_rest([TICKER])
    assert len(dispatched) == 1

    await service._handle_websocket_disconnect()
    assert service._using_websocket is False
    await service._reconcile_via_rest([TICKER])
    assert dispatched[-1].yes_bid == Decimal("0.20")
    assert dispatched[-1].source == "rest_snapshot"

    # Changes before the new snapshot have no book to apply to.
    await service._handle_websocket_message(book_delta("yes", "0.4600", "5.00"))
    assert len(dispatched) == 2

    await service._handle_websocket_message(book_snapshot(**TWO_SIDED))
    assert dispatched[-1].yes_bid == Decimal("0.45")
    assert service._using_websocket is True


@pytest.mark.anyio
async def test_snapshots_save_only_the_latest_change() -> None:
    repository = InMemoryMarketRepository()
    service, dispatched = await make_feed(repository)
    await service._handle_websocket_message(book_snapshot(**TWO_SIDED))
    await service._handle_websocket_message(book_delta("yes", "0.4550", "25.00"))
    assert len(dispatched) == 2
    assert repository.snapshot_rows == []

    await service._save_snapshots()
    await service._save_snapshots()

    [row] = repository.snapshot_rows
    assert (row["yes_bid"], row["no_ask"]) == (Decimal("0.455"), Decimal("0.545"))


@pytest.mark.anyio
async def test_snapshot_persistence_error_does_not_raise(caplog) -> None:
    service, dispatched = await make_feed(FailingSnapshotRepository())
    await service._handle_websocket_message(book_snapshot(**TWO_SIDED))

    await service._save_snapshots()

    assert len(dispatched) == 1
    assert f"Skipping market snapshot for {TICKER}" in caplog.text


@pytest.mark.anyio
async def test_staleness_loop_emits_alert_for_old_market() -> None:
    repository = InMemoryMarketRepository()
    cache = InMemoryMarketCache()
    service = IngestionService(
        tickers=["KXBTC-26APR-B90000"],
        settings=WorkerSettings(),
        kalshi_client=StubKalshiClient([]),
        repository=repository,
        cache=cache,
        websocket_client=StubWebSocketClient(),
    )
    service._last_update_at["KXBTC-26APR-B90000"] = datetime.now(timezone.utc) - timedelta(
        seconds=IngestionService.STALENESS_THRESHOLD_SECONDS + 1
    )
    service._running = True

    async def stop_after_first_sleep(seconds: float) -> None:
        del seconds
        service._running = False

    service._sleep_while_running = stop_after_first_sleep  # type: ignore[method-assign]
    await service._staleness_loop()

    assert repository.system_events
    assert repository.system_events[0]["event_type"] == "stale_market"


@pytest.mark.anyio
async def test_kalshi_client_returns_empty_on_404() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, request=request)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = KalshiRestClient(http_client=http_client, base_url="https://example.test")
        markets = await client.get_markets(["DOES-NOT-EXIST"])

    assert markets == []


def make_refresh_service(markets: list[dict], tickers: list[str]):
    repository = InMemoryMarketRepository()
    websocket_client = StubWebSocketClient()
    client = StubKalshiClient(markets)
    service = IngestionService(
        tickers=tickers,
        settings=WorkerSettings(),
        kalshi_client=client,
        repository=repository,
        cache=InMemoryMarketCache(),
        websocket_client=websocket_client,
    )
    return service, repository, websocket_client, client


@pytest.mark.anyio
async def test_update_tickers_saves_new_markets_before_subscribing() -> None:
    service, repository, websocket_client, client = make_refresh_service(
        [{"ticker": "NEW", "title": "New", "status": "active", "yes_bid": "44", "yes_ask": "46"}],
        ["KEPT", "CLOSED"],
    )
    service._last_update_at["CLOSED"] = datetime.now(timezone.utc)

    await service.update_tickers(["KEPT", "NEW"])

    assert client.get_markets_calls == [["NEW"]]
    assert [row["ticker"] for row in repository.catalog_rows] == ["NEW"]
    assert websocket_client.updated_tickers == [["KEPT", "NEW"]]
    assert "CLOSED" not in service._last_update_at


@pytest.mark.anyio
async def test_update_tickers_does_nothing_when_markets_are_unchanged() -> None:
    service, _repository, websocket_client, client = make_refresh_service([], ["A", "B"])

    await service.update_tickers(["B", "A"])

    assert client.get_markets_calls == []
    assert websocket_client.updated_tickers == []
