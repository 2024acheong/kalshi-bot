"""Saves paper trades in the same tables as the worker, so the dashboard shows them."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from core.execution.adapters import FillResult
from core.risk.engine import OrderIntent
from core.schemas.market import OrderIntentStatus
from worker import execution_repository as repository
from worker.paper_holdings import PaperHoldings

from weather_nowcast.strategy import ORDER_CONTRACTS, Trade, order_fee

STRATEGY_NAME = "weather_nowcast"
DECISION_EVENT = "weather_nowcast_decision"


class PaperLedger:
    def __init__(self, model_version: int) -> None:
        # The config keeps its default "disabled" status. The worker runs every enabled
        # config, and it does not know this strategy.
        config_id = repository.ensure_strategy_config(STRATEGY_NAME, model_version)
        self._run_id = repository.get_or_create_strategy_run(config_id, mode="paper")
        self._account = repository.get_or_create_paper_account(config_id)
        self._holdings = PaperHoldings.from_ledger(
            repository.load_paper_ledger_since_reset(str(self._account["id"]))
        )

    @property
    def unsettled_tickers(self) -> set[str]:
        return self._holdings.unsettled_tickers

    def record_decision(self, details: dict) -> None:
        repository.persist_system_event(DECISION_EVENT, details)

    def record_fill(
        self,
        trade: Trade,
        *,
        contracts: int,
        price: float,
        delay_seconds: float,
        details: dict,
    ) -> None:
        signal_id = repository.persist_signal(
            run_id=self._run_id,
            ticker=trade.ticker,
            timestamp=datetime.now(timezone.utc),
            prob_estimate=trade.probability,
            edge=trade.edge,
            payload=details,
        )
        fill_price = Decimal(str(round(price, 4)))
        order_id = repository.persist_order(
            run_id=self._run_id,
            ticker=trade.ticker,
            intent="enter",
            side=trade.side,
            price=fill_price,
            qty=ORDER_CONTRACTS,
            risk_decision="allow",
            status="submitted",
            signal_id=signal_id,
            metadata={"decision_price": trade.price},
        )
        fill = FillResult(
            order_id=order_id,
            fill_price=fill_price,
            fill_qty=contracts,
            fee=Decimal(str(order_fee(price, contracts))),
            fill_latency_ms=round(delay_seconds * 1000),
            fill_type="paper",
            status=(
                OrderIntentStatus.FILLED
                if contracts == ORDER_CONTRACTS
                else OrderIntentStatus.PARTIALLY_FILLED
            ),
        )
        fill_id = repository.persist_fill(order_id, fill)
        repository.record_paper_fill_accounting(
            account=self._account,
            run_id=self._run_id,
            order_id=order_id,
            fill_id=fill_id,
            intent=OrderIntent(
                ticker=trade.ticker,
                side=trade.side,
                price=fill_price,
                qty=contracts,
                estimated_edge=trade.edge,
                model_prob=trade.probability,
                run_id=self._run_id,
                signal_id=signal_id,
            ),
            fill_result=fill,
        )
        self._holdings.record_fill(
            trade.ticker, trade.side, contracts, fill_price * contracts, fill.fee
        )

    def settle(self, ticker: str, yes_value: Decimal) -> None:
        repository.settle_paper_market(
            account=self._account,
            run_id=self._run_id,
            ticker=ticker,
            yes_value=yes_value,
            settlement=self._holdings.settle(ticker, yes_value),
        )
        self._holdings.remove(ticker)
