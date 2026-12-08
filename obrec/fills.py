"""The fill model. This is the part of the tool that must not lie.

A resting order fills only when there is evidence that the liquidity in front
of it is gone. Two kinds of evidence are accepted:

``trades``  (default, strictest)
    A trade print at the order's price consumes queue ahead of you before it
    can fill you; a print *through* your price proves the whole level was
    swept and fills you outright.

``trades-or-depletion``  (looser, opt-in)
    Additionally: if the price level your order sits on disappears from the
    book **and** at least one print has happened at that price since you
    joined, the level was consumed. Use this only when you believe the venue
    delays trade prints; it can overfill, because a cancel is
    indistinguishable from a fill in a level-size drop alone.

What is deliberately **not** modelled: fills on "the mid touched my price",
fills on "the best bid went past my price", or any positive queue position
without evidence. Those are the models that turn a 150-second dry run into 24
fills and a 60-minute live run into 0.

``queue_share`` lets you claim part of the queue at join time (0.0 = you are
last in the queue behind everything displayed, which is the default).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .book import OrderBook


@dataclass
class Order:
    id: int
    symbol: str
    side: str                  # "buy" | "sell"
    price: float
    size: float
    placed_ts_ms: int
    queue_ahead: float = 0.0   # size resting in front of us at join time
    filled: float = 0.0
    status: str = "open"       # open | filled | cancelled
    reason: str | None = None
    #: how many times a naive touch-fill model would have filled this order
    touch_opportunities: int = 0
    #: prints seen at exactly our price since joining
    prints_at_price: int = 0

    @property
    def remaining(self) -> float:
        return max(0.0, self.size - self.filled)

    @property
    def is_open(self) -> bool:
        return self.status == "open" and self.remaining > 1e-12


@dataclass
class Fill:
    order_id: int
    symbol: str
    side: str
    price: float
    size: float
    ts_ms: int
    fee: float = 0.0
    is_maker: bool = True
    reason: str = ""

    @property
    def notional(self) -> float:
        return self.price * self.size

    def __str__(self) -> str:  # pragma: no cover
        return (f"{self.side} {self.size:g}@{self.price:g} "
                f"({self.reason}) fee={self.fee:.6f}")


class FillModel:
    """Tracks resting orders per symbol and decides when they fill."""

    def __init__(self, *, evidence: str = "trades", queue_share: float = 0.0) -> None:
        if evidence not in ("trades", "trades-or-depletion"):
            raise ValueError(f"unknown fill evidence {evidence!r}")
        self.evidence = evidence
        self.queue_share = max(0.0, min(1.0, queue_share))
        self.orders: dict[int, Order] = {}
        self._next_id = 1
        self._cancelled: list[Order] = []

    # -- placement --------------------------------------------------------- #

    def place(
        self,
        symbol: str,
        side: str,
        price: float,
        size: float,
        ts_ms: int,
        book: OrderBook,
    ) -> Order:
        """Join the queue. ``queue_ahead`` is what is *currently displayed*."""
        displayed = book.size_at(side, price) if book else 0.0
        qa = displayed * (1.0 - self.queue_share)
        order = Order(
            id=self._next_id, symbol=symbol, side=side, price=round(price, 10),
            size=size, placed_ts_ms=ts_ms, queue_ahead=qa,
        )
        self._next_id += 1
        self.orders[order.id] = order
        return order

    def cancel(self, order: Order, ts_ms: int, reason: str = "requote") -> None:
        if order.is_open:
            order.status = "cancelled"
            order.reason = reason
            self._cancelled.append(order)

    def cancel_all(self, symbol: str | None = None, ts_ms: int = 0) -> None:
        for o in list(self.orders.values()):
            if o.is_open and (symbol is None or o.symbol == symbol):
                self.cancel(o, ts_ms)

    def open_orders(self, symbol: str | None = None) -> list[Order]:
        return [o for o in self.orders.values()
                if o.is_open and (symbol is None or o.symbol == symbol)]

    # -- evidence: trade prints -------------------------------------------- #

    def on_trade(self, symbol: str, price: float, size: float, ts_ms: int,
                 aggressor: str, tick: float = 0.0) -> list[Fill]:
        fills: list[Fill] = []
        half = (tick or 0.0) / 2.0
        for o in self.open_orders(symbol):
            if o.remaining <= 0:
                continue
            # Only the aggressor on the *other* side can consume our resting
            # order. An unknown aggressor only ever fills us on a through
            # trade, which is unambiguous.
            consuming = (
                (o.side == "buy" and aggressor == "sell")
                or (o.side == "sell" and aggressor == "buy")
            )
            unknown = aggressor == "unknown"

            if o.side == "buy":
                through = price < o.price - half
                at = abs(price - o.price) <= half
            else:
                through = price > o.price + half
                at = abs(price - o.price) <= half

            if at:
                o.prints_at_price += 1
                if o.remaining > 0:
                    o.touch_opportunities += 1

            if through and (consuming or unknown):
                fills.append(self._fill(o, o.remaining, ts_ms, "trade_through", fill_px=o.price))
                continue

            if at and consuming:
                vol = size
                if o.queue_ahead > 0:
                    take = min(o.queue_ahead, vol)
                    o.queue_ahead -= take
                    vol -= take
                if vol > 0 and o.remaining > 0:
                    fills.append(self._fill(o, min(o.remaining, vol), ts_ms, "queue_consumed"))
        return fills

    # -- evidence: book level checks (opt-in) ------------------------------ #

    def on_book(self, symbol: str, book: OrderBook, ts_ms: int) -> list[Fill]:
        if self.evidence != "trades-or-depletion":
            return []
        fills: list[Fill] = []
        for o in self.open_orders(symbol):
            if o.prints_at_price == 0:
                continue
            resting = book.size_at(o.side, o.price)
            if resting <= 1e-12:
                fills.append(self._fill(o, o.remaining, ts_ms, "level_consumed"))
            elif resting < o.queue_ahead:
                # Level drained past our queue position, with prints at this
                # price as corroboration. Still an inference, not a proof.
                o.queue_ahead = resting
        return fills

    def _fill(self, o: Order, qty: float, ts_ms: int, reason: str,
              fill_px: float | None = None) -> Fill:
        qty = min(qty, o.remaining)
        o.filled += qty
        if o.remaining <= 1e-12:
            o.status = "filled"
            o.reason = reason
        return Fill(
            order_id=o.id, symbol=o.symbol, side=o.side,
            price=fill_px if fill_px is not None else o.price,
            size=qty, ts_ms=ts_ms, is_maker=True, reason=reason,
        )

    # -- diagnostics ------------------------------------------------------- #

    def diagnostics(self) -> dict:
        open_left = self.open_orders()
        touched = [o for o in self.orders.values() if o.touch_opportunities > 0]
        naive_filled = [o for o in touched if o.touch_opportunities > 0]
        return {
            "orders_placed": len(self.orders),
            "orders_filled": sum(1 for o in self.orders.values() if o.status == "filled"),
            "orders_cancelled": sum(1 for o in self.orders.values() if o.status == "cancelled"),
            "orders_still_open": len(open_left),
            "orders_touched": len(touched),
            "naive_touch_fill_orders": len(naive_filled),
            "naive_touch_fill_pct": (
                round(100.0 * len(naive_filled) / max(1, len(self.orders)), 1)
            ),
        }


# --------------------------------------------------------------------------- #
# aggressive execution (used only to unwind inventory honestly)
# --------------------------------------------------------------------------- #


def taker_fill(
    book: OrderBook,
    side: str,
    size: float,
    *,
    limit: float | None = None,
    order_id: int = -1,
    symbol: str = "",
    ts_ms: int = 0,
) -> list[Fill]:
    """Walk the visible book to buy/sell ``size``. No hidden liquidity."""
    bids, asks = book.top()
    levels = asks if side == "buy" else bids
    out: list[Fill] = []
    left = size
    for price, avail in levels:
        if left <= 1e-12:
            break
        if limit is not None:
            if side == "buy" and price > limit:
                break
            if side == "sell" and price < limit:
                break
        take = min(left, avail)
        if take <= 0:
            continue
        out.append(Fill(order_id=order_id, symbol=symbol, side=side, price=price,
                        size=take, ts_ms=ts_ms, is_maker=False, reason="taker_walk"))
        left -= take
    return out
