"""The fill model: only evidence-based fills, never touch-based ones."""

from __future__ import annotations

from obrec.book import OrderBook
from obrec.fills import FillModel, taker_fill


def mk(bid=100.0, bid_sz=10.0, ask=101.0, ask_sz=10.0) -> OrderBook:
    b = OrderBook(20)
    b.set_snapshot([[bid, bid_sz]], [[ask, ask_sz]], seq=1)
    return b


def test_queue_ahead_is_the_displayed_size():
    m = FillModel()
    o = m.place("SYM", "buy", 100.0, 5.0, 0, mk(bid_sz=12.0))
    assert o.queue_ahead == 12.0


def test_no_fill_while_queue_stands():
    m = FillModel()
    b = mk()
    o = m.place("SYM", "buy", 100.0, 5.0, 0, b)
    assert m.on_trade("SYM", 100.0, 4.0, 1, "sell") == []
    assert o.remaining == 5.0
    # exactly consuming the queue is still no fill
    assert m.on_trade("SYM", 100.0, 6.0, 2, "sell") == []
    assert o.remaining == 5.0


def test_fill_only_after_queue_is_consumed():
    m = FillModel()
    o = m.place("SYM", "buy", 100.0, 5.0, 0, mk(bid_sz=10.0))
    # the first print only clears the queue in front of us
    assert m.on_trade("SYM", 100.0, 10.0, 2, "sell") == []
    assert o.filled == 0.0
    fills = m.on_trade("SYM", 100.0, 3.0, 3, "sell")
    assert len(fills) == 1
    assert fills[0].size == 3.0
    assert fills[0].price == 100.0
    assert fills[0].reason == "queue_consumed"
    assert o.filled == 3.0


def test_trade_through_price_fills_the_whole_order():
    m = FillModel()
    o = m.place("SYM", "buy", 100.0, 5.0, 0, mk())
    fills = m.on_trade("SYM", 99.0, 0.01, 4, "sell")
    assert len(fills) == 1
    assert fills[0].size == 5.0
    assert fills[0].reason == "trade_through"
    assert o.status == "filled"


def test_trade_on_the_other_side_never_fills():
    m = FillModel()
    m.place("SYM", "buy", 100.0, 5.0, 0, mk())
    # aggressor *bought*, so they hit the ask: our bid is untouched
    assert m.on_trade("SYM", 100.0, 500.0, 5, "buy") == []
    assert m.on_trade("SYM", 101.0, 500.0, 6, "sell") == []


def test_naive_touch_fill_would_have_filled_but_we_do_not():
    m = FillModel()
    m.place("SYM", "buy", 100.0, 5.0, 0, mk(bid_sz=10.0))
    for i in range(20):
        m.on_trade("SYM", 100.0, 0.5, i, "sell")     # small prints at our price
    d = m.diagnostics()
    assert d["orders_filled"] == 0
    assert d["naive_touch_fill_orders"] == 1
    assert d["naive_touch_fill_pct"] == 100.0


def test_queue_share_front_fills_immediately():
    m = FillModel(queue_share=1.0)
    o = m.place("SYM", "buy", 100.0, 5.0, 0, mk(bid_sz=10.0))
    assert o.queue_ahead == 0.0
    fills = m.on_trade("SYM", 100.0, 1.0, 1, "sell")
    assert len(fills) == 1 and fills[0].size == 1.0


def test_sell_side_mirrors_buy_side():
    m = FillModel()
    b = mk()
    m.place("SYM", "sell", 101.0, 5.0, 0, b)
    assert m.on_trade("SYM", 101.0, 10.0, 1, "buy") == []
    fills = m.on_trade("SYM", 101.0, 2.0, 2, "buy")
    assert len(fills) == 1 and fills[0].size == 2.0
    assert m.on_trade("SYM", 102.0, 1.0, 3, "buy")[0].reason == "trade_through"


def test_unknown_aggressor_only_fills_on_through_trade():
    m = FillModel()
    m.place("SYM", "buy", 100.0, 5.0, 0, mk())
    assert m.on_trade("SYM", 100.0, 99.0, 1, "unknown") == []
    fills = m.on_trade("SYM", 99.0, 1.0, 2, "unknown")
    assert len(fills) == 1 and fills[0].reason == "trade_through"


def test_depletion_evidence_is_opt_in_and_requires_a_print():
    # default model: a vanished level is NOT a fill
    strict = FillModel(evidence="trades")
    strict.place("SYM", "buy", 100.0, 5.0, 0, mk())
    empty = mk(bid_sz=10.0)
    empty.apply_levels([[100.0, 0.0]], [])
    assert strict.on_book("SYM", empty, 9) == []

    loose = FillModel(evidence="trades-or-depletion")
    loose.place("SYM", "buy", 100.0, 5.0, 0, mk())
    # no print at the price yet -> still no fill
    assert loose.on_book("SYM", empty, 9) == []
    # one small print at our price, then the level vanishes -> fill
    loose.on_trade("SYM", 100.0, 0.1, 10, "sell")
    fills = loose.on_book("SYM", empty, 12)
    assert len(fills) == 1 and fills[0].reason == "level_consumed"


def test_cancelled_order_never_fills():
    m = FillModel()
    o = m.place("SYM", "buy", 100.0, 5.0, 0, mk())
    m.cancel(o, 5)
    assert m.on_trade("SYM", 99.0, 100.0, 6, "sell") == []


def test_partial_fills_accumulate_to_full():
    m = FillModel()
    o = m.place("SYM", "buy", 100.0, 5.0, 0, mk(bid_sz=0.0))
    m.on_trade("SYM", 100.0, 2.0, 1, "sell")
    m.on_trade("SYM", 100.0, 2.0, 2, "sell")
    m.on_trade("SYM", 100.0, 2.0, 3, "sell")
    assert o.filled == 5.0 and o.status == "filled"


def test_taker_walk_uses_only_visible_depth():
    b = mk(bid=100.0, bid_sz=1.0, ask=101.5, ask_sz=5.0)
    b.apply_levels([], [[102.0, 5.0]])
    # ask for more than the book holds: we get everything visible, no more
    fills = taker_fill(b, "buy", 12.0)
    assert [f.price for f in fills] == [101.5, 102.0]
    assert abs(sum(f.size for f in fills) - 10.0) < 1e-9
    assert all(not f.is_maker for f in fills)


def test_taker_respects_limit_price():
    b = mk(ask=101.5, ask_sz=5.0)
    b.apply_levels([], [[102.0, 5.0]])
    fills = taker_fill(b, "buy", 100.0, limit=101.6)
    assert len(fills) == 1 and fills[0].price == 101.5
