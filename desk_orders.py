"""
Order submission for the Trade Desk, behind one interface.

Only ManualGateway exists: it hands back text to paste into Kalshi and touches no
network. A live gateway would implement OrderGateway and be returned by gateway();
nothing else would need to change.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True)
class Order:
    ticker: str
    side: str           # yes | no
    contracts: int
    limit: Decimal      # dollars, for the side being bought


@dataclass(frozen=True)
class Submission:
    placed: bool        # True only if an order actually reached Kalshi
    text: str           # what to copy


class OrderGateway(Protocol):
    def submit(self, order: Order) -> Submission: ...


class ManualGateway:
    def submit(self, order: Order) -> Submission:
        cents = (order.limit * 100).normalize()
        return Submission(False, f"{order.ticker} | BUY {order.side.upper()} | "
                                 f"{order.contracts} contracts | limit {cents:f}¢")


def gateway() -> OrderGateway:
    return ManualGateway()
