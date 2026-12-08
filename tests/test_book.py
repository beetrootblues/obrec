"""Book apply, ordering, buffering, gap detection and snapshot resync."""

from __future__ import annotations

import pytest

from obrec.book import ApplyResult, BookSync, OrderBook


def book(depth: int = 10) -> OrderBook:
    b = OrderBook(depth)
    b.set_snapshot([[99.0, 1.0], [98.0, 2.0]], [[101.0, 1.0], [102.0, 3.0]], seq=10)
    return b


def synced(b: OrderBook, max_buffer: int = 512) -> BookSync:
    """A BookSync that has already been given a snapshot (as a feed would)."""
    s = BookSync(b, max_buffer=max_buffer)
    s.have_state = True
    return s


# --------------------------------------------------------------------------- #
# snapshots and best levels
# --------------------------------------------------------------------------- #


def test_snapshot_sorts_and_finds_touch():
    b = OrderBook(10)
    # deliberately unsorted, with a zero size that must be dropped
    b.set_snapshot(
        [[98.0, 2.0], [99.0, 1.0], [97.0, 0.0]],
        [[102.0, 3.0], [101.0, 1.0]],
        seq=1,
    )
    assert b.best_bid == 99.0
    assert b.best_ask == 101.0
    assert b.mid == 100.0
    assert b.spread == 2.0
    assert 97.0 not in b.bids
    bids, asks = b.top()
    assert [p for p, _ in bids] == [99.0, 98.0]
    assert [p for p, _ in asks] == [101.0, 102.0]


def test_delta_applies_and_removes_levels():
    b = book()
    b.apply_levels([[99.0, 5.0], [98.0, 0.0]], [[101.0, 0.0], [100.5, 2.0]])
    assert b.bids[99.0] == 5.0
    assert 98.0 not in b.bids
    assert 101.0 not in b.asks
    assert b.best_ask == 100.5


def test_trim_keeps_only_top_levels():
    b = OrderBook(3)
    b.set_snapshot([[p, 1.0] for p in (100.0, 99.0, 98.0, 97.0, 96.0, 95.0)], [])
    assert len(b.bids) <= 12          # trimming is lazy but bounded
    b.apply_levels([[p, 1.0] for p in range(1, 50)], [])
    assert b.best_bid == 100.0
    assert len(b.bids) <= 12


def test_crossed_book_detected():
    b = OrderBook(5)
    b.set_snapshot([[100.0, 1.0]], [[99.0, 1.0]])
    assert b.is_crossed


def test_depth_within_bps():
    b = OrderBook(10)
    b.set_snapshot([[100.0, 10.0], [99.9, 10.0], [90.0, 10.0]],
                   [[100.1, 5.0], [100.2, 5.0], [110.0, 5.0]])
    size, notional = b.depth_within_bps("buy", 15.0)   # 15 bps of 100.05 ~ 0.15
    assert size == pytest.approx(20.0)
    assert notional == pytest.approx(100.0 * 10 + 99.9 * 10)


# --------------------------------------------------------------------------- #
# sequence handling
# --------------------------------------------------------------------------- #


def test_contiguous_delta_applied():
    b = book()
    s = synced(b)
    assert s.on_delta([[99.0, 4.0]], [], seq=11, prev_seq=10) is ApplyResult.APPLIED
    assert b.last_seq == 11


def test_duplicate_and_stale_dropped():
    b = book()
    s = synced(b)
    s.on_delta([[99.0, 4.0]], [], seq=11, prev_seq=10)
    assert s.on_delta([[99.0, 9.0]], [], seq=11, prev_seq=10) is ApplyResult.DUPLICATE
    assert s.on_delta([[99.0, 7.0]], [], seq=9, prev_seq=8) is ApplyResult.STALE
    # the book still holds the applied value, not the stale one
    assert b.bids[99.0] == 4.0
    assert s.stats.duplicates == 1 and s.stats.stale == 1


def test_out_of_order_is_buffered_then_drained():
    """Updates that arrive early wait for the hole, then drain in order."""
    b = book()
    s = synced(b)
    assert s.on_delta([[95.0, 1.0]], [], seq=13, prev_seq=None) is ApplyResult.BUFFERED
    assert s.on_delta([[96.0, 1.0]], [], seq=12, prev_seq=None) is ApplyResult.BUFFERED
    assert 95.0 not in b.bids and 96.0 not in b.bids
    assert b.last_seq == 10

    # the missing seq 11 finally lands and everything drains 11 -> 12 -> 13
    assert s.on_delta([[97.0, 1.0]], [], seq=11, prev_seq=None) is ApplyResult.APPLIED
    assert b.last_seq == 13
    for px in (97.0, 96.0, 95.0):
        assert b.bids[px] == 1.0
    assert s.stats.out_of_order == 2


def test_gap_reported_when_hole_never_fills():
    b = book()
    s = synced(b)
    results = [
        s.on_delta([[90.0 - i, 1.0]], [], seq=100 + i, prev_seq=99 + i)
        for i in range(BookSync.PATIENCE + 2)
    ]
    assert ApplyResult.GAP in results
    assert s.stats.gaps > 0
    # nothing from the broken run was applied to the book
    assert b.last_seq == 10


def test_prev_seq_contiguity_is_used_directly():
    """OKX-style prevSeqId: contiguity is prev_seq == last_seq, not seq-1."""
    b = book()
    s = synced(b)
    # prev_seq == last_seq (10) means this event is next, whatever its seq is
    assert s.on_delta([[99.0, 3.0]], [], seq=13, prev_seq=10) is ApplyResult.APPLIED
    assert b.last_seq == 13
    # a real hole (prevSeqId 11 is behind us) is refused
    assert s.on_delta([[99.0, 2.0]], [], seq=17, prev_seq=11) is ApplyResult.BUFFERED


def test_delta_before_snapshot_is_refused():
    b = OrderBook(5)
    s = BookSync(b)          # deliberately has never seen a snapshot
    res = s.on_delta([[1.0, 1.0]], [], seq=5, prev_seq=4)
    assert res is ApplyResult.NO_STATE
    assert s.stats.dropped_before_snapshot == 1
    assert b.bids == {}


def test_unsequenced_venue_applies_but_is_counted_unverified():
    b = book()
    s = synced(b)
    assert s.on_delta([[99.0, 8.0]], [], seq=None, prev_seq=None) is ApplyResult.APPLIED
    assert b.bids[99.0] == 8.0
    assert s.stats.unverified == 1


def test_force_resync_clears_state():
    b = book()
    s = synced(b)
    s.force_resync()
    assert b.last_seq is None
    assert not b.bids and not b.asks
    assert s.stats.resyncs == 1
    # a fresh snapshot re-seats the book
    s.on_snapshot([[50.0, 1.0]], [[51.0, 1.0]], seq=500)
    assert b.last_seq == 500
    assert b.best_bid == 50.0


def test_buffer_overflow_reports_gap():
    b = book()
    s = synced(b, max_buffer=3)
    results = [
        s.on_delta([[90.0, 1.0]], [], seq=1000 + i, prev_seq=999 + i)
        for i in range(6)
    ]
    assert ApplyResult.GAP in results
    assert s.stats.buffered_overflow >= 1
