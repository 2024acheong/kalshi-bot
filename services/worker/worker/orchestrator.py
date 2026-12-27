from __future__ import annotations

import logging
from dataclasses import dataclass

from core.schemas.market import MarketState
from worker.runtime import TradingRuntime

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ManagedRuntime:
    config_id: str
    name: str
    run_id: str
    runtime: TradingRuntime


class MultiStrategyOrchestrator:
    def __init__(self, runtimes: list[ManagedRuntime]) -> None:
        self.runtimes = runtimes
        self._runtimes_by_ticker = self._index_by_ticker()

    def _index_by_ticker(self) -> dict[str, list[ManagedRuntime]]:
        index: dict[str, list[ManagedRuntime]] = {}
        for managed in self.runtimes:
            for ticker in managed.runtime.tickers:
                index.setdefault(ticker, []).append(managed)
        return index

    def set_tickers(self, tickers_by_run: dict[str, list[str]]) -> None:
        for managed in self.runtimes:
            managed.runtime.set_tickers(tickers_by_run[managed.run_id])
        self._runtimes_by_ticker = self._index_by_ticker()

    @property
    def watched_tickers(self) -> list[str]:
        return sorted(self._runtimes_by_ticker)

    async def on_market_update(self, market: MarketState) -> None:
        for managed in self._runtimes_by_ticker.get(market.ticker, []):
            LOGGER.debug(
                "Dispatching %s to strategy=%s run_id=%s",
                market.ticker,
                managed.name,
                managed.run_id,
            )
            await managed.runtime.on_market_update(market)

    def stop(self) -> None:
        for managed in self.runtimes:
            managed.runtime.stop()
