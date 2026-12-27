from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx
try:
    import asyncpg
except ImportError:  # pragma: no cover - allows tests to run without optional deps installed
    asyncpg = None
try:
    from redis.asyncio import Redis
except ImportError:  # pragma: no cover - allows tests to run without optional deps installed
    Redis = None

from core.schemas.market import MarketState
from worker.cache import InMemoryMarketCache, MarketCache, RedisMarketCache
from worker.config import WorkerSettings
from worker.kalshi import (
    KalshiCredentials,
    KalshiRestClient,
    KalshiWebSocketClient,
    SequenceGapError,
)
from worker.normalizer import apply_ticker_message, market_from_orderbook, normalize_market
from worker.orderbook import OrderBook
from worker.repository import InMemoryMarketRepository, MarketRepository, PostgresMarketRepository


class IngestionService:
    POLL_INTERVAL_SECONDS = 30
    STALENESS_CHECK_INTERVAL_SECONDS = 60
    STALENESS_THRESHOLD_SECONDS = 120

    def __init__(
        self,
        *,
        tickers: list[str],
        settings: WorkerSettings,
        kalshi_client: KalshiRestClient,
        repository: MarketRepository,
        cache: MarketCache,
        http_client: httpx.AsyncClient | None = None,
        websocket_client: KalshiWebSocketClient | None = None,
        on_market_update: Callable[[MarketState], Awaitable[None]] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._tickers = tickers
        self._settings = settings
        self._kalshi_client = kalshi_client
        self._repository = repository
        self._cache = cache
        self._http_client = http_client
        self._logger = logger or logging.getLogger(__name__)
        self._on_market_update = on_market_update
        self._running = False
        self._using_websocket = False
        self._last_update_at: dict[str, datetime] = {}
        self._stale_alerted_tickers: set[str] = set()
        self._orderbooks: dict[str, OrderBook] = {}
        self._catalog_markets: dict[str, MarketState] = {}
        self._latest_markets: dict[str, MarketState] = {}
        self._unsaved_tickers: set[str] = set()
        self._websocket_client = websocket_client or KalshiWebSocketClient(
            tickers=tickers,
            on_market_update=self._handle_websocket_message,
            on_disconnect=self._handle_websocket_disconnect,
            on_reconnect=self._handle_websocket_reconnect,
            credentials=KalshiCredentials.from_env(),
            logger_=self._logger,
        )

    async def run(self) -> None:
        if not self._tickers:
            self._logger.warning("No watched tickers configured; ingestion loops will not start")
            self._running = False
            return

        self._running = True
        self._logger.info("Starting watched ticker catalog sync")
        await self._sync_catalog()
        self._logger.info("Catalog sync completed; starting websocket and background loops")
        self._using_websocket = True
        await asyncio.gather(
            self._run_websocket_loop(),
            self._rest_fallback_loop(),
            self._staleness_loop(),
            self._snapshot_loop(),
        )

    def stop(self) -> None:
        self._running = False
        self._websocket_client.stop()

    async def close(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()
        await self._cache.close()
        await self._repository.close()

    async def update_tickers(self, tickers: list[str]) -> None:
        """
        Watch a new set of markets without restarting the service.
        """
        added = [ticker for ticker in tickers if ticker not in self._tickers]
        removed = [ticker for ticker in self._tickers if ticker not in tickers]
        if not added and not removed:
            return

        # Snapshots need a market_catalog row, so new markets are saved first.
        if added:
            await self._reconcile_via_rest(added)
        self._tickers = tickers
        for ticker in removed:
            self._last_update_at.pop(ticker, None)
            self._stale_alerted_tickers.discard(ticker)
            self._catalog_markets.pop(ticker, None)
            self._latest_markets.pop(ticker, None)
        # This reconnects, and the new connection sends every book again.
        self._orderbooks.clear()
        await self._websocket_client.update_tickers(tickers)
        self._logger.info("Watched tickers changed: added=%s removed=%s", added, removed)

    async def persist_market_catalog(self, raw_market: dict[str, Any]) -> MarketState:
        market = normalize_market(raw_market, source="rest_snapshot")
        await self._repository.upsert_catalog(raw_market, market)
        self._catalog_markets[market.ticker] = market
        self._last_update_at[market.ticker] = market.timestamp
        return market

    async def emit_alert(self, event_type: str, payload: dict[str, Any]) -> None:
        self._logger.warning("%s: %s", event_type, payload)
        await self._repository.insert_system_event(event_type, payload)

    async def _sync_catalog(self) -> None:
        if not self._tickers:
            return
        markets = await self._kalshi_client.get_markets(self._tickers)
        self._logger.info("Catalog sync fetched %d watched markets", len(markets))
        for raw_market in markets:
            await self.persist_market_catalog(raw_market)

    async def _run_websocket_loop(self) -> None:
        while self._running:
            try:
                await self._websocket_client.run()
                break
            except SequenceGapError as exc:
                await self._reconcile_via_rest([exc.ticker])
            except asyncio.CancelledError:
                raise
            except Exception:
                self._logger.exception("Kalshi websocket loop failed")
                self._using_websocket = False
                await self._sleep_while_running(1)

    async def _rest_fallback_loop(self) -> None:
        while self._running:
            if self._using_websocket:
                await self._sleep_while_running(1)
                continue
            try:
                await self._reconcile_via_rest(self._tickers)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._logger.exception("REST fallback reconcile failed")
            await self._sleep_while_running(self.POLL_INTERVAL_SECONDS)

    async def _staleness_loop(self) -> None:
        while self._running:
            now = datetime.now(timezone.utc)
            for ticker in self._tickers:
                last_updated = self._last_update_at.get(ticker)
                if last_updated is None:
                    continue
                age_seconds = (now - last_updated.astimezone(timezone.utc)).total_seconds()
                if (
                    age_seconds > self.STALENESS_THRESHOLD_SECONDS
                    and ticker not in self._stale_alerted_tickers
                ):
                    self._stale_alerted_tickers.add(ticker)
                    await self.emit_alert(
                        "stale_market",
                        {
                            "ticker": ticker,
                            "last_updated_at": last_updated.isoformat(),
                            "age_seconds": age_seconds,
                            "threshold_seconds": self.STALENESS_THRESHOLD_SECONDS,
                        },
                    )
            await self._sleep_while_running(self.STALENESS_CHECK_INTERVAL_SECONDS)

    async def _handle_websocket_message(self, message: dict[str, Any]) -> None:
        message_type = message.get("type")
        if message_type == "error":
            self._logger.warning("Kalshi websocket error: %s", message.get("msg"))
            return
        if message_type not in {"orderbook_snapshot", "orderbook_delta", "ticker"}:
            return

        payload = message["msg"]
        ticker = payload["market_ticker"]
        details = self._catalog_markets.get(ticker)
        if details is None:
            self._logger.debug("Ignoring %s for unknown market %s", message_type, ticker)
            return

        if message_type == "ticker":
            details = apply_ticker_message(details, payload)
            self._catalog_markets[ticker] = details
        elif message_type == "orderbook_snapshot":
            self._orderbooks[ticker] = OrderBook(payload)
            # Always pass on a new book. A newly added market was already polled, but
            # before any strategy was listening for it.
            self._latest_markets.pop(ticker, None)
            # Live books are arriving, so polling is no longer needed.
            self._using_websocket = True

        orderbook = self._orderbooks.get(ticker)
        if orderbook is None:
            # The snapshot of this market's book has not arrived yet.
            return
        if message_type == "orderbook_delta":
            orderbook.apply_delta(payload)
        await self._process_market_update(market_from_orderbook(orderbook, details, message))

    async def _handle_websocket_disconnect(self) -> None:
        self._using_websocket = False
        # Changes are missed from here on. Each new connection starts with full books.
        self._orderbooks.clear()
        self._logger.warning("Kalshi websocket disconnected; enabling REST fallback")
        await self.emit_alert(
            "ws_disconnect",
            {
                "tickers": self._tickers,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def _handle_websocket_reconnect(self) -> None:
        self._logger.info("Kalshi websocket reconnected; reconciling watched tickers via REST")
        await self._reconcile_via_rest(self._tickers)
        self._using_websocket = True
        await self.emit_alert(
            "ws_reconnect",
            {
                "tickers": self._tickers,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def _reconcile_via_rest(self, tickers: list[str]) -> None:
        self._logger.info("Reconciling %d tickers via REST", len(tickers))
        markets = await self._kalshi_client.get_markets(tickers)
        self._logger.info("REST reconcile fetched %d markets", len(markets))
        for raw_market in markets:
            market = normalize_market(raw_market, source="rest_snapshot")
            await self._repository.upsert_catalog(raw_market, market)
            self._catalog_markets[market.ticker] = market
            # A live book is newer than this response.
            if market.ticker not in self._orderbooks:
                await self._process_market_update(market)

    async def _sleep_while_running(self, seconds: float) -> None:
        remaining = seconds
        while self._running and remaining > 0:
            interval = min(1.0, remaining)
            await asyncio.sleep(interval)
            remaining -= interval

    async def _process_market_update(self, market: MarketState) -> None:
        if (
            market.yes_bid is not None
            and market.yes_ask is not None
            and market.yes_bid >= market.yes_ask
        ):
            # Kalshi matches such orders at once, so the book is only partly updated.
            self._logger.debug("Skipping crossed quotes for %s", market.ticker)
            return

        self._last_update_at[market.ticker] = market.timestamp
        self._stale_alerted_tickers.discard(market.ticker)
        previous = self._latest_markets.get(market.ticker)
        if previous is not None and _same_quotes(previous, market):
            return

        self._latest_markets[market.ticker] = market
        self._unsaved_tickers.add(market.ticker)
        await self._cache.set_market_state(market)
        await self._notify_market_update(market)

    async def _snapshot_loop(self) -> None:
        while self._running:
            await self._sleep_while_running(self._settings.snapshot_interval_seconds)
            await self._save_snapshots()

    async def _save_snapshots(self) -> None:
        """
        Save the latest quotes of every market that changed since the last save.
        """
        tickers = sorted(self._unsaved_tickers)
        self._unsaved_tickers.clear()
        for ticker in tickers:
            market = self._latest_markets.get(ticker)
            if market is None:
                continue
            try:
                await self._repository.insert_snapshot(market)
            except Exception as exc:
                self._logger.warning(
                    "Skipping market snapshot for %s after persistence error: %s",
                    ticker,
                    exc,
                    exc_info=True,
                )

    async def _notify_market_update(self, market: MarketState) -> None:
        if self._on_market_update is not None:
            await self._on_market_update(market)


IngestionRuntime = IngestionService


def _same_quotes(previous: MarketState, market: MarketState) -> bool:
    """Whether two states only differ in when and how they were received."""
    return previous == replace(
        market,
        timestamp=previous.timestamp,
        source=previous.source,
        raw_sequence=previous.raw_sequence,
    )


async def build_runtime(
    *,
    settings: WorkerSettings,
    watched_tickers: list[str],
    on_market_update: Callable[[MarketState], Awaitable[None]] | None = None,
) -> IngestionService:
    http_client = httpx.AsyncClient(timeout=10.0)
    kalshi_client = KalshiRestClient(http_client=http_client, base_url=settings.kalshi_base_url)

    repository: MarketRepository
    if settings.database_url:
        if asyncpg is None:
            raise RuntimeError("asyncpg is required when DATABASE_URL is configured")
        pool = await asyncpg.create_pool(settings.database_url)
        repository = PostgresMarketRepository(pool)
    else:
        repository = InMemoryMarketRepository()

    cache: MarketCache
    if settings.redis_url:
        if Redis is None:
            raise RuntimeError("redis is required when REDIS_URL is configured")
        cache = RedisMarketCache(Redis.from_url(settings.redis_url, decode_responses=True))
    else:
        cache = InMemoryMarketCache()

    return IngestionService(
        tickers=watched_tickers,
        settings=settings,
        kalshi_client=kalshi_client,
        repository=repository,
        cache=cache,
        http_client=http_client,
        on_market_update=on_market_update,
    )
