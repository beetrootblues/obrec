"""Order book state machine: snapshot application, incremental deltas,
out-of-order buffering and gap detection.

The rules here are deliberately boring, because everything downstream
(fills, PnL) trusts them:

* a snapshot *replaces* the book and pins ``last_seq``;
* a delta is only applied when it continues the sequence;
* a delta that arrives early is buffered and drained once the hole is
  filled, up to ``max_buffer`` events;
* a delta that arrives late (older than ``last_seq``) is counted as stale
  and dropped — it is already reflected in the book;
* anything still missing after the buffer flushes is a **gap**: the caller
  must resync from a fresh snapshot, because a book with a hole in it will
  silently produce wrong spreads and wrong fills.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Iterable

from .models import px, sort_book


class ApplyResult(str, Enum):
    APPLIED = "applied"
    BUFFERED = "buffered"          # out of order, held for later
    GAP = "gap"                    # sequence broke: resync required
    STALE = "stale"                # older than current state: dropped
    DUPLICATE = "duplicate"        # already seen
    NO_STATE = "no_state"          # no snapshot yet


class OrderBook:
    """Sparse price-level book, best level first on demand."""

    __slots__ = ("bids", "asks", "depth", "last_seq", "last_update_ms",
                 "applied", "dropped", "snapshots")

    def __init__(self, depth: int = 50) -> None:
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.depth = depth
        self.last_seq: int | None = None
        self.last_update_ms: int = 0
        self.applied = 0
        self.dropped = 0
        self.snapshots = 0

    # -- construction ------------------------------------------------------ #

    def reset(self) -> None:
        self.bids.clear()
        self.asks.clear()
        self.last_seq = None

    def set_snapshot(self, bids: Iterable, asks: Iterable, seq: int | None = None) -> None:
        b, a = sort_book(bids, asks)
        self.bids = dict(b)
        self.asks = dict(a)
        self.last_seq = seq
        self.snapshots += 1
        self._trim()

    def apply_levels(self, bids: Iterable, asks: Iterable) -> None:
        """Apply a set of level changes. Size 0 removes the level."""
        for p, s in bids:
            if s <= 0:
                self.bids.pop(p, None)
            else:
                self.bids[p] = s
        for p, s in asks:
            if s <= 0:
                self.asks.pop(p, None)
            else:
                self.asks[p] = s
        self.applied += 1
        self._trim()

    def _trim(self) -> None:
        """Keep only the top ``depth`` levels on each side.

        Correctness note: removing levels that are not in the top ``depth``
        can never change the top ``depth``, so trimming after every update
        is safe and bounds memory on 400-level feeds (OKX).
        """
        if len(self.bids) > self.depth * 4:
            keep = sorted(self.bids.items(), key=lambda t: -t[0])[: self.depth]
            self.bids = dict(keep)
        if len(self.asks) > self.depth * 4:
            keep = sorted(self.asks.items(), key=lambda t: t[0])[: self.depth]
            self.asks = dict(keep)

    # -- views ------------------------------------------------------------- #

    def top(self, n: int | None = None) -> tuple[list, list]:
        n = self.depth if n is None else n
        bids = sorted(self.bids.items(), key=lambda t: -t[0])[:n]
        asks = sorted(self.asks.items(), key=lambda t: t[0])[:n]
        return bids, asks

    @property
    def best_bid(self) -> float | None:
        return max(self.bids) if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return min(self.asks) if self.asks else None

    @property
    def mid(self) -> float | None:
        bb, ba = self.best_bid, self.best_ask
        if bb is None or ba is None:
            return None
        return (bb + ba) / 2.0

    @property
    def spread(self) -> float | None:
        bb, ba = self.best_bid, self.best_ask
        if bb is None or ba is None:
            return None
        return ba - bb

    @property
    def is_crossed(self) -> bool:
        bb, ba = self.best_bid, self.best_ask
        return bb is not None and ba is not None and bb >= ba

    def size_at(self, side: str, price: float) -> float:
        book = self.bids if side == "buy" else self.asks
        return book.get(round(price, 10), 0.0)

    def depth_within_bps(self, side: str, bps: float) -> tuple[float, float]:
        """(size, notional) resting within ``bps`` of the touch on ``side``."""
        mid = self.mid
        if mid is None or mid <= 0:
            return 0.0, 0.0
        band = mid * bps / 10_000.0
        if side == "buy":
            levels = [(p, s) for p, s in self.top()[0] if p >= mid - band]
        else:
            levels = [(p, s) for p, s in self.top()[1] if p <= mid + band]
        return sum(s for _, s in levels), sum(p * s for p, s in levels)

    def __repr__(self) -> str:  # pragma: no cover - debug only
        bb, ba = self.best_bid, self.best_ask
        return f"<OrderBook {len(self.bids)}b/{len(self.asks)}a bid={bb} ask={ba} seq={self.last_seq}>"


@dataclass(slots=True)
class SyncStats:
    gaps: int = 0                 # sequence holes we actually observed
    resyncs: int = 0              # snapshots we had to force after a hole
    stale: int = 0                # updates older than current state
    duplicates: int = 0           # updates already applied
    out_of_order: int = 0         # updates that arrived early
    buffered_overflow: int = 0    # buffer full, had to give up
    dropped_before_snapshot: int = 0  # deltas that beat the snapshot
    unverified: int = 0           # deltas with no sequence numbers at all


class BookSync:
    """Sequence-aware wrapper that decides what a feed should do next.

    Contiguity rule: an update is contiguous iff ``prev_seq == last_seq``
    when the venue supplies ``prev_seq``, else iff ``seq == last_seq + 1``.
    Venues without sequence numbers (Polymarket) can never be proven
    contiguous, so those updates are applied but counted ``unverified``.
    """

    #: How many non-progressing buffered updates we tolerate before giving up
    #: and asking for a fresh snapshot.
    PATIENCE = 8

    def __init__(self, book: OrderBook, *, max_buffer: int = 512) -> None:
        self.book = book
        self.max_buffer = max_buffer
        self.pending: dict[int, tuple] = {}
        self.stats = SyncStats()
        self._stalled = 0
        #: Whether we have ever been given a full book. This is NOT the same
        #: as ``last_seq is not None``: Polymarket sends full books but no
        #: sequence numbers, so ``last_seq`` stays None forever on that venue.
        self.have_state = False

    def needs_snapshot(self) -> bool:
        return not self.have_state

    def on_snapshot(self, bids, asks, seq: int | None, ts_ms: int = 0) -> ApplyResult:
        self.pending.clear()
        self._stalled = 0
        self.have_state = True
        self.book.set_snapshot(bids, asks, seq)
        self.book.last_update_ms = ts_ms or self.book.last_update_ms
        return ApplyResult.APPLIED

    def on_delta(
        self,
        bids,
        asks,
        seq: int | None,
        prev_seq: int | None,
        ts_ms: int = 0,
    ) -> ApplyResult:
        """Apply one incremental update, buffering it when it arrives early."""
        if not self.have_state:
            self.stats.dropped_before_snapshot += 1
            return ApplyResult.NO_STATE

        last = self.book.last_seq

        if seq is None:
            self.book.apply_levels(bids, asks)
            self.book.last_update_ms = ts_ms or self.book.last_update_ms
            self.stats.unverified += 1
            return ApplyResult.APPLIED

        if last is None:
            # A sequenced venue whose snapshot carried no seq: adopt this one
            # as the anchor rather than rejecting everything that follows.
            self.book.apply_levels(bids, asks)
            self.book.last_seq = seq
            self.book.last_update_ms = ts_ms or self.book.last_update_ms
            return ApplyResult.APPLIED

        if seq <= last:
            if seq == last:
                self.stats.duplicates += 1
                return ApplyResult.DUPLICATE
            self.stats.stale += 1
            return ApplyResult.STALE

        contiguous = (prev_seq == last) if prev_seq is not None else (seq == last + 1)
        if not contiguous:
            # Arrived early: hold it until the hole is filled. If the hole
            # never fills we bail out and the caller resyncs.
            self.stats.gaps += 1
            self.stats.out_of_order += 1
            if self._buffer(seq, bids, asks, prev_seq, ts_ms):
                return ApplyResult.GAP
            drained = self._drain(ts_ms)
            if drained is ApplyResult.APPLIED:
                self._stalled = 0
                return ApplyResult.BUFFERED
            self._stalled += 1
            if self._stalled > self.PATIENCE or drained is ApplyResult.GAP:
                self.pending.clear()
                self._stalled = 0
                return ApplyResult.GAP
            return ApplyResult.BUFFERED

        self.book.apply_levels(bids, asks)
        self.book.last_seq = seq
        self.book.last_update_ms = ts_ms or self.book.last_update_ms

        if self.pending:
            drained = self._drain(ts_ms)
            if drained is ApplyResult.GAP:
                self.pending.clear()
                return ApplyResult.GAP
            self._stalled = 0
        return ApplyResult.APPLIED

    # -- buffering --------------------------------------------------------- #

    def _buffer(self, seq, bids, asks, prev_seq, ts_ms) -> bool:
        """Hold an early update. Returns True if the buffer had to be dropped."""
        if len(self.pending) >= self.max_buffer:
            self.pending.clear()
            self.stats.buffered_overflow += 1
            return True
        self.pending[seq] = (bids, asks, prev_seq, ts_ms)
        return False

    def _drain(self, ts_ms: int) -> ApplyResult:
        """Apply buffered deltas in sequence order while they are contiguous."""
        progressed = False
        while self.pending:
            last = self.book.last_seq
            if last is None:
                return ApplyResult.NO_STATE
            nxt = self.pending.pop(last + 1, None)
            if nxt is None:
                return ApplyResult.APPLIED if progressed else ApplyResult.BUFFERED
            bids, asks, _prev, pts = nxt
            self.book.apply_levels(bids, asks)
            self.book.last_seq = last + 1
            self.book.last_update_ms = pts or self.book.last_update_ms
            progressed = True
        return ApplyResult.APPLIED

    # -- recovery ---------------------------------------------------------- #

    def force_resync(self) -> None:
        self.stats.resyncs += 1
        self.pending.clear()
        self._stalled = 0
        self.have_state = False
        self.book.reset()
