from __future__ import annotations

from decimal import Decimal
from typing import Any


class OrderBook:
    """
    Resting YES and NO bids for one market, built from Kalshi's websocket messages.

    Kalshi only lists bids. A NO bid at 0.54 is the same offer as a YES ask at 0.46.
    """

    def __init__(self, snapshot: dict[str, Any]) -> None:
        # Kalshi leaves a side out when it has no bids.
        self._sides = {
            "yes": _parse_levels(snapshot.get("yes_dollars_fp") or []),
            "no": _parse_levels(snapshot.get("no_dollars_fp") or []),
        }

    def apply_delta(self, delta: dict[str, Any]) -> None:
        side = self._sides[delta["side"]]
        price = Decimal(delta["price_dollars"])
        quantity = side.get(price, Decimal("0")) + Decimal(delta["delta_fp"])
        if quantity > 0:
            side[price] = quantity
        else:
            side.pop(price, None)

    def best_bid(self, side: str) -> tuple[Decimal | None, Decimal | None]:
        """Best price and size on a side, or (None, None) when nobody is bidding."""
        levels = self._sides[side]
        if not levels:
            return None, None
        price = max(levels)
        return price, levels[price]


def _parse_levels(levels: list[list[str]]) -> dict[Decimal, Decimal]:
    return {Decimal(price): Decimal(quantity) for price, quantity in levels}
