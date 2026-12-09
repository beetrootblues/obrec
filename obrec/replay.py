"""Replay recorded partitions back into a live book stream.

Both ``analyse`` and ``backtest`` consume this, so the book that the analyser
measures is bit-for-bit the book the backtester fills against.

The one rule that matters: **a gap poisons the book**. If a sequence hole is
detected, the symbol is marked ``stale`` and no further book events are
emitted for it until a fresh snapshot re-seats the book. A backtester that
kept trading through a hole would be inventing liquidity that it never saw.
"""

from __future__ import annotations

import heapq
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from .book import ApplyResult, BookSync, OrderBook
from .models import TYPE_DELTA, TYPE_SNAPSHOT, TYPE_TRADE, Trade, px
from .storage import expand_paths, iter_records, safe_name


@dataclass
class Event:
    kind: str                 # "book" | "trade" | "gap"
    ts_ms: int
    symbol: str
    book: OrderBook
    trade: Trade | None = None
    seq: int | None = None
    funding: float | None = None


@dataclass
class ReplayStats:
    records: int = 0
    snapshots: int = 0
    deltas: int = 0
    trades: int = 0
    gaps: int = 0
    unverified_deltas: int = 0
    stale_ms: int = 0
    skipped: int = 0
    first_ts_ms: int | None = None
    last_ts_ms: int | None = None
    per_symbol: dict = field(default_factory=dict)

    def bump(self, sym: str, key: str, n: int = 1) -> None:
        d = self.per_symbol.setdefault(sym, {})
        d[key] = d.get(key, 0) + n


def infer_tick(prices: list[float]) -> float | None:
    """Smallest non-zero gap between adjacent distinct prices."""
    ps = sorted({round(p, 10) for p in prices if p > 0})
    best = None
    for a, b in zip(ps, ps[1:]):
        d = round(b - a, 10)
        if d > 0 and (best is None or d < best):
            best = d
    return best


class Replayer:
    def __init__(
        self,
        sources: dict[str, list[Path]],
        *,
        depth: int = 50,
        tick: float | None = None,
    ) -> None:
        self.sources = sources
        self.depth = depth
        self.forced_tick = tick
        self.books = {s: OrderBook(depth) for s in sources}
        self.syncs = {s: BookSync(self.books[s]) for s in sources}
        self.stale = {s: True for s in sources}
        self.ticks: dict[str, float | None] = {s: tick for s in sources}
        self.stats = ReplayStats()
        self._tick_seen = {s: [] for s in sources}

    # -- iteration --------------------------------------------------------- #

    def _stream(self, symbol: str):
        for path in self.sources[symbol]:
            for rec in iter_records(path):
                ts = int(rec.get("ts_recv_ms") or 0)
                yield ts, rec

    def events(self) -> Iterator[Event]:
        streams = [self._stream(s) for s in self.sources]
        for ts, rec in heapq.merge(*streams, key=lambda t: t[0]) if streams else ():
            sym = rec.get("symbol") or ""
            if sym not in self.books:
                self.stats.skipped += 1
                continue
            rtype = rec.get("type")
            book = self.books[sym]
            self.stats.records += 1
            self.stats.bump(sym, "records")
            if self.stats.first_ts_ms is None:
                self.stats.first_ts_ms = ts
            self.stats.last_ts_ms = ts

            if rtype == TYPE_TRADE:
                for t in rec.get("trades") or []:
                    tr = Trade(int(t.get("ts") or ts), px(t.get("px")),
                               px(t.get("sz")), t.get("side") or "unknown")
                    book.last_update_ms = tr.ts_ms
                    self.stats.trades += 1
                    self.stats.bump(sym, "trades")
                    yield Event("trade", tr.ts_ms, sym, book, trade=tr)
                continue

            if rtype == TYPE_SNAPSHOT:
                self.syncs[sym].on_snapshot(
                    rec.get("bids") or [], rec.get("asks") or [],
                    rec.get("seq"), ts,
                )
                self.stats.snapshots += 1
                self.stats.bump(sym, "snapshots")
                self.stale[sym] = False
                if self.ticks.get(sym) is None and not self.forced_tick:
                    self._tick_seen[sym] = [p for p, _ in book.top(20)[0]]
                    self.ticks[sym] = infer_tick(self._tick_seen[sym])
                yield Event("book", ts, sym, book, seq=rec.get("seq"),
                            funding=rec.get("funding"))
                continue

            if rtype == TYPE_DELTA:
                res = self.syncs[sym].on_delta(
                    rec.get("bids") or [], rec.get("asks") or [],
                    rec.get("seq"), rec.get("prev_seq"), ts,
                )
                self.stats.deltas += 1
                self.stats.bump(sym, "deltas")
                if rec.get("seq") is None:
                    self.stats.unverified_deltas += 1
                if res is ApplyResult.NO_STATE:
                    # deltas that arrived before any snapshot: dropped, not a gap
                    self.stats.bump(sym, "no_state")
                    continue
                if res is ApplyResult.GAP:
                    self.stats.gaps += 1
                    self.stats.bump(sym, "gaps")
                    if not self.stale[sym]:
                        self.stale[sym] = True
                        yield Event("gap", ts, sym, book)
                    continue
                if self.stale[sym]:
                    continue
                yield Event("book", ts, sym, book, seq=rec.get("seq"),
                            funding=rec.get("funding"))
                continue

            # status / heartbeat / unknown
            self.stats.bump(sym, "skipped")
        self._finish()

    def _finish(self) -> None:
        for sym, sync in self.syncs.items():
            self.stats.bump(sym, "gaps_total", sync.stats.gaps)
            self.stats.bump(sym, "resyncs", sync.stats.resyncs)
            self.stats.bump(sym, "stale", sync.stats.stale)
            self.stats.bump(sym, "duplicates", sync.stats.duplicates)
            self.stats.bump(sym, "out_of_order", sync.stats.out_of_order)

    # -- lookups ----------------------------------------------------------- #

    def tick(self, symbol: str) -> float:
        t = self.ticks.get(symbol)
        if t and t > 0:
            return t
        return 0.01


# --------------------------------------------------------------------------- #
# path handling
# --------------------------------------------------------------------------- #


def build_sources(path: str, symbol: str | None = None) -> dict[str, list[Path]]:
    """Group recorded files under ``path`` by symbol directory."""
    files = expand_paths(path)
    groups: dict[str, list[Path]] = {}
    root = Path(path)
    for f in files:
        # <root>/<venue>/<symbol>/<date>/part-*.jsonl.gz  (or any suffix)
        sym = f.parent.parent.name if f.parent.parent != f.parent else f.parent.name
        if symbol and sym != symbol and symbol not in sym:
            continue
        groups.setdefault(sym, []).append(f)
    if not groups and files:
        groups["default"] = sorted(files)
    return groups


def read_meta(path: str) -> dict:
    """Read ``meta.json`` written next to a symbol's partitions, if present."""
    p = Path(path)
    cands: list[Path] = []
    if p.is_file():
        cands = [p.parent.parent.parent / "meta.json", p.parent.parent / "meta.json"]
    else:
        cands = [p / "meta.json", p.parent / "meta.json", p.parent.parent / "meta.json"]
    for c in cands:
        try:
            if c.is_file():
                return json.loads(c.read_text())
        except (OSError, json.JSONDecodeError):
            continue
    # Fall back to the first meta.json anywhere below the path (the usual
    # case: a venue directory holding one symbol directory per token).
    if p.is_dir():
        for c in sorted(p.rglob("meta.json")):
            try:
                return json.loads(c.read_text())
            except (OSError, json.JSONDecodeError):
                continue
    return {}


def display_name(symbol: str) -> str:
    """Token ids are unreadable in tables; shorten them."""
    if symbol.isdigit() and len(symbol) > 20:
        return "tok:" + symbol[:6] + "…" + symbol[-4:]
    return safe_name(symbol)
