from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.execution.adapters import FillResult
from core.risk.engine import OrderIntent
from core.schemas.market import OrderIntentStatus
from worker import execution_repository, main
from worker.paper_holdings import SETTLEMENT_REASON, PaperHoldings
from worker.runtime import TradingRuntime

TICKER = "KXHIGHNY-26DEC24-T62"


class Ledger:
    """Stands in for the paper account tables and keeps entries like the database would."""

    def __init__(self, monkeypatch) -> None:
        self.rows: list[dict] = []
        monkeypatch.setattr(
            execution_repository, "insert_paper_ledger_entry", lambda **row: self.rows.append(row)
        )
        monkeypatch.setattr(
            execution_repository, "update_paper_account_balances", lambda *args, **kwargs: None
        )
        monkeypatch.setattr("worker.runtime.load_paper_ledger_since_reset", self.load)

    def load(self, account_id: str) -> list[dict]:
        return [
            {**row, "side": row.get("side"), "metadata_json": row["metadata"]}
            for row in self.rows
            if row["entry_type"] in {"fill_debit", "fill_fee", "realized_credit"}
        ]


@pytest.fixture
def ledger(monkeypatch) -> Ledger:
    return Ledger(monkeypatch)


def make_runtime(cash: str = "100") -> TradingRuntime:
    return TradingRuntime(
        run_id="run-1",
        config_id=None,
        tickers=[TICKER],
        strategy=MagicMock(),
        risk_engine=MagicMock(),
        paper_adapter=MagicMock(),
        paper_account={"id": "account-1", "cash_balance": cash, "reserved_cash": "0"},
    )


def buy(runtime: TradingRuntime, side: str, qty: int, price: str, fee: str = "0") -> None:
    intent = OrderIntent(
        ticker=TICKER,
        side=side,
        price=Decimal(price),
        qty=qty,
        estimated_edge=0.1,
        model_prob=0.5,
        run_id="run-1",
        signal_id="signal-1",
    )
    fill = FillResult(
        order_id="order-1",
        fill_price=Decimal(price),
        fill_qty=qty,
        fee=Decimal(fee),
        fill_latency_ms=0,
        fill_type="paper",
        status=OrderIntentStatus.FILLED,
    )
    execution_repository.record_paper_fill_accounting(
        account=runtime._paper_account,
        run_id="run-1",
        order_id="order-1",
        fill_id="fill-1",
        intent=intent,
        fill_result=fill,
    )
    runtime._record_paper_holding(intent, fill)


def redeem(runtime: TradingRuntime, qty: int) -> None:
    execution_repository.credit_paper_realized_value(
        account=runtime._paper_account,
        run_id="run-1",
        order_id="order-1",
        fill_id="fill-1",
        ticker=TICKER,
        side="no",
        qty=qty,
        reason="closing_order",
    )
    runtime._paper_holdings.record_redeemed_pairs(TICKER, qty)


def cash(runtime: TradingRuntime) -> Decimal:
    return Decimal(str(runtime._paper_account["cash_balance"]))


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    ("side", "yes_value", "expected_cash"),
    [
        ("yes", "1.0000", "105.80"),
        ("yes", "0.0000", "95.80"),
        ("no", "0.0000", "105.80"),
        ("no", "1.0000", "95.80"),
        ("yes", "0.2500", "98.30"),
    ],
)
def test_settlement_pays_the_winning_side(
    ledger, restart, side, yes_value, expected_cash
) -> None:
    runtime = make_runtime()
    buy(runtime, side, 10, "0.40", fee="0.20")
    if restart:
        runtime = make_runtime(cash=str(cash(runtime)))
        runtime.restore_paper_holdings()

    runtime.settle_market(TICKER, Decimal(yes_value))

    assert cash(runtime) == Decimal(expected_cash)
    assert Decimal(ledger.rows[-1]["metadata"]["pnl"]) == Decimal(expected_cash) - 100
    assert Decimal(ledger.rows[-1]["metadata"]["fees"]) == Decimal("0.20")


def test_settlement_pays_only_contracts_not_already_closed(ledger) -> None:
    runtime = make_runtime()
    buy(runtime, "yes", 10, "0.40")
    buy(runtime, "no", 4, "0.50")
    redeem(runtime, 4)

    runtime.settle_market(TICKER, Decimal("1"))

    # Cost 4 + 2, then 4 redeemed when closing and 6 paid at settlement.
    assert cash(runtime) == Decimal("104.00")
    assert Decimal(ledger.rows[-1]["metadata"]["pnl"]) == Decimal("3.60")


def test_fully_closed_market_has_nothing_to_settle(ledger) -> None:
    runtime = make_runtime()
    buy(runtime, "yes", 4, "0.40")
    buy(runtime, "no", 4, "0.50")
    redeem(runtime, 4)

    assert runtime.unsettled_tickers == set()


@pytest.mark.parametrize("yes_value", ["1", "0"])
def test_restart_does_not_settle_a_market_twice(ledger, yes_value) -> None:
    runtime = make_runtime()
    buy(runtime, "yes", 10, "0.40")
    runtime.settle_market(TICKER, Decimal(yes_value))
    assert runtime.unsettled_tickers == set()

    restarted = make_runtime(cash=str(cash(runtime)))
    restarted.restore_paper_holdings()

    assert restarted.unsettled_tickers == set()


@pytest.mark.parametrize(("filled_qty", "expected_cash"), [(10, "106.00"), (0, "100")])
def test_settlement_releases_cash_held_by_resting_orders(
    ledger, monkeypatch, filled_qty, expected_cash
) -> None:
    monkeypatch.setattr("worker.runtime.update_resting_order_state", MagicMock())
    runtime = make_runtime()
    if filled_qty:
        buy(runtime, "yes", filled_qty, "0.40")
    intent = OrderIntent(
        ticker=TICKER,
        side="yes",
        price=Decimal("0.40"),
        qty=5,
        estimated_edge=0.1,
        model_prob=0.5,
        run_id="run-1",
        signal_id="signal-1",
    )
    order = SimpleNamespace(order_id="order-2", intent=intent, remaining_qty=5)
    runtime._resting_orders = MagicMock()
    runtime._resting_orders.get_open_orders.return_value = [order]
    runtime._resting_orders.cancel_order.return_value = order
    execution_repository.reserve_paper_order_cash(
        account=runtime._paper_account, run_id="run-1", order_id="order-2", intent=intent
    )
    assert Decimal(runtime._paper_account["reserved_cash"]) > 0

    runtime.settle_market(TICKER, Decimal("1"))

    assert Decimal(runtime._paper_account["reserved_cash"]) == 0
    assert cash(runtime) == Decimal(expected_cash)


def test_ledger_loader_pages_and_starts_after_the_last_reset(monkeypatch) -> None:
    calls: list[tuple] = []
    pages = [[{"created_at": "2026-12-20T00:00:00+00:00"}], [{"n": 1}, {"n": 2}], [{"n": 3}]]

    class Query:
        def __getattr__(self, name):
            def call(*args, **kwargs):
                calls.append((name, *args))
                return self

            return call

        def execute(self):
            return SimpleNamespace(data=pages.pop(0))

    monkeypatch.setattr(execution_repository, "_get_supabase", Query)
    monkeypatch.setattr(execution_repository, "LEDGER_PAGE_SIZE", 2)

    rows = execution_repository.load_paper_ledger_since_reset("account-1")

    assert rows == [{"n": 1}, {"n": 2}, {"n": 3}]
    assert [call for call in calls if call[0] == "range"] == [("range", 0, 1), ("range", 2, 3)]
    assert calls.count(("gt", "created_at", "2026-12-20T00:00:00+00:00")) == 2


@pytest.mark.anyio
async def test_only_finalized_markets_are_settled_and_failures_are_isolated() -> None:
    def managed(name, tickers):
        return SimpleNamespace(
            name=name, runtime=MagicMock(unsettled_tickers=set(tickers))
        )

    broken = managed("broken", ["DONE"])
    broken.runtime.settle_market.side_effect = RuntimeError("database unavailable")
    working = managed("working", ["DONE", "DISPUTED", "OPEN"])
    client = MagicMock()
    client.get_markets = AsyncMock(
        return_value=[
            {"ticker": "DONE", "status": "finalized", "settlement_value_dollars": "1.0000"},
            {"ticker": "DISPUTED", "status": "disputed", "settlement_value_dollars": "1.0000"},
            {"ticker": "OPEN", "status": "active", "settlement_value_dollars": None},
        ]
    )

    await main.settle_closed_markets(client, SimpleNamespace(runtimes=[broken, working]))

    client.get_markets.assert_awaited_once_with(["DISPUTED", "DONE", "OPEN"], status=None)
    working.runtime.settle_market.assert_called_once_with("DONE", Decimal("1.0000"))


def test_settlement_reason_removes_holdings_when_rebuilding() -> None:
    holdings = PaperHoldings.from_ledger(
        [
            {
                "ticker": TICKER,
                "side": "yes",
                "entry_type": "fill_debit",
                "amount": "-4",
                "metadata_json": {"fill_qty": 10},
            },
            {
                "ticker": TICKER,
                "side": None,
                "entry_type": "realized_credit",
                "amount": "0",
                "metadata_json": {"reason": SETTLEMENT_REASON},
            },
        ]
    )

    assert holdings.unsettled_tickers == set()
