from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

SETTLEMENT_REASON = "market_settlement"


@dataclass
class SideHolding:
    qty: int = 0
    cost: Decimal = Decimal("0")
    fees: Decimal = Decimal("0")


@dataclass
class MarketHolding:
    yes: SideHolding = field(default_factory=SideHolding)
    no: SideHolding = field(default_factory=SideHolding)
    # Yes/no pairs already turned back into $1 each, by closing or by arbitrage.
    redeemed_pairs: int = 0


@dataclass(frozen=True)
class Settlement:
    yes_qty: int
    no_qty: int
    payout: Decimal
    pnl: Decimal
    fees: Decimal


class PaperHoldings:
    """
    Contracts a paper account still owns, built from its fills and credits.

    This covers what strategy positions miss, such as one leg of a spread that
    filled alone, or an order that filled further after its position was saved.
    """

    def __init__(self) -> None:
        self._markets: dict[str, MarketHolding] = {}

    @classmethod
    def from_ledger(cls, rows: list[dict[str, Any]]) -> PaperHoldings:
        """Rebuild holdings from paper_ledger_entries rows, oldest first."""
        holdings = cls()
        for row in rows:
            ticker = row.get("ticker")
            if ticker is None:
                continue
            amount = Decimal(str(row["amount"]))
            metadata = row.get("metadata_json") or {}
            if row["entry_type"] == "fill_debit":
                holdings.record_fill(ticker, row["side"], int(metadata["fill_qty"]), -amount)
            elif row["entry_type"] == "fill_fee":
                holdings.record_fill(ticker, row["side"], 0, Decimal("0"), -amount)
            elif metadata.get("reason") == SETTLEMENT_REASON:
                holdings.remove(ticker)
            elif row["entry_type"] == "realized_credit":
                holdings.record_redeemed_pairs(ticker, int(metadata["qty"]))
        return holdings

    @property
    def unsettled_tickers(self) -> set[str]:
        return {
            ticker
            for ticker, market in self._markets.items()
            if max(market.yes.qty, market.no.qty) > market.redeemed_pairs
        }

    def record_fill(
        self,
        ticker: str,
        side: str,
        qty: int,
        cost: Decimal,
        fees: Decimal = Decimal("0"),
    ) -> None:
        market = self._markets.setdefault(ticker, MarketHolding())
        holding = market.yes if side == "yes" else market.no
        holding.qty += qty
        holding.cost += cost
        holding.fees += fees

    def record_redeemed_pairs(self, ticker: str, qty: int) -> None:
        self._markets.setdefault(ticker, MarketHolding()).redeemed_pairs += qty

    def settle(self, ticker: str, yes_value: Decimal) -> Settlement:
        """
        Value the contracts still owned when YES pays yes_value and NO pays the rest.
        """
        market = self._markets[ticker]
        yes_qty = max(market.yes.qty - market.redeemed_pairs, 0)
        no_qty = max(market.no.qty - market.redeemed_pairs, 0)
        payout = yes_qty * yes_value + no_qty * (1 - yes_value)
        cost = fees = Decimal("0")
        for holding, qty in ((market.yes, yes_qty), (market.no, no_qty)):
            if qty > 0:
                cost += holding.cost * qty / holding.qty
                fees += holding.fees * qty / holding.qty
        return Settlement(
            yes_qty=yes_qty,
            no_qty=no_qty,
            payout=payout,
            pnl=payout - cost - fees,
            fees=fees,
        )

    def remove(self, ticker: str) -> None:
        self._markets.pop(ticker, None)

    def clear(self) -> None:
        self._markets.clear()
