"""A deterministic synthetic feed: real recorder, real storage, no network.

``--venue synth`` exists so the whole pipeline — record, storage, replay,
analyse, backtest — can be exercised end to end, reproducibly, without a
socket. It is not a venue: the book, the sequence numbers and the trade prints
are generated locally from a seeded RNG.

It is deliberately boring and it obeys the same record contract as the real
feeds: a full snapshot first, then sequenced deltas carrying only changed
levels, trade prints at the touch, and a funding rate stamped on every record.

Tuning (environment, per process):

=====================  ==========================================  ========
variable               meaning                                     default
=====================  ==========================================  ========
``OBREC_SYNTH_SEED``   base seed (mixed with a hash of the symbol)  7
``OBREC_SYNTH_INTERVAL``  seconds between updates                  0.02
``OBREC_SYNTH_FUNDING``   funding rate stamped on records           0.0001
=====================  ==========================================  ========
"""

from __future__ import annotations

import asyncio
import os
import random
import zlib
from typing import AsyncIterator

from ..models import Record
from .base import Feed

TICK = 0.01
BASE_MID = 100.0
SNAPSHOT_EVERY = 25
MID_MOVE_EVERY = 10
TRADE_EVERY = 2


class SynthFeed(Feed):
    """Locally generated, seeded order book with sequence numbers."""

    venue = "synth"
    supports_trades = True
    has_sequence = True
    max_depth = None
    idle_timeout = 30.0
    has_funding = True

    def __init__(
        self,
        symbols: list[str],
        depth: int = 20,
        *,
        trades: bool = True,
        poll_interval: float = 1.0,
        meta: dict | None = None,
    ) -> None:
        super().__init__(symbols, depth, trades=trades,
                         poll_interval=poll_interval, meta=meta)
        meta = meta or {}
        self.seed = int(os.environ.get("OBREC_SYNTH_SEED", meta.get("seed", 7)))
        self.interval = float(os.environ.get("OBREC_SYNTH_INTERVAL", 0.02))
        self._funding = float(os.environ.get("OBREC_SYNTH_FUNDING", 0.0001))
        # crc32 keeps the per-symbol seed stable across processes (hash() does
        # not, because Python randomises it per interpreter).
        self._rngs = {
            s: random.Random(zlib.crc32(s.encode()) ^ self.seed) for s in self.symbols
        }
        self._mid = {s: BASE_MID for s in self.symbols}
        self._seq = {s: 0 for s in self.symbols}
        self._books = {s: self._make_book(self._rngs[s], BASE_MID) for s in self.symbols}
        self.step = 0

    # -- book construction -------------------------------------------------- #

    def _make_book(self, rng: random.Random, mid: float) -> tuple[dict, dict]:
        bids: dict[float, float] = {}
        asks: dict[float, float] = {}
        for i in range(1, self.depth + 1):
            bids[round(mid - i * TICK, 10)] = round(rng.uniform(0.5, 5.0), 3)
            asks[round(mid + i * TICK, 10)] = round(rng.uniform(0.5, 5.0), 3)
        return bids, asks

    @staticmethod
    def _diff(old: dict, new: dict) -> list[list[float]]:
        out = [[p, s] for p, s in new.items() if old.get(p) != s]
        out += [[p, 0.0] for p in old if p not in new]
        return out

    def _jitter(self, rng: random.Random, levels: dict) -> list[list[float]]:
        out: list[list[float]] = []
        for _ in range(min(len(levels), rng.randint(1, 3))):
            p = rng.choice(sorted(levels))
            size = round(rng.uniform(0.5, 5.0), 3)
            levels[p] = size
            out.append([p, size])
        return out

    # -- generation --------------------------------------------------------- #

    def _step(self, sym: str) -> list[Record]:
        rng = self._rngs[sym]
        bids, asks = self._books[sym]
        recs: list[Record] = []

        if self.step % MID_MOVE_EVERY == 0:
            delta_px = TICK if rng.random() < 0.5 else -TICK
            self._mid[sym] = round(self._mid[sym] + delta_px, 10)
            new_bids, new_asks = self._make_book(rng, self._mid[sym])
            bchg = self._diff(bids, new_bids)
            achg = self._diff(asks, new_asks)
            bids, asks = new_bids, new_asks
            self._books[sym] = (bids, asks)
        else:
            bchg = self._jitter(rng, bids)
            achg = self._jitter(rng, asks)

        self._seq[sym] += 1
        recs.append(self.delta(
            bchg, achg, symbol=sym,
            seq=self._seq[sym], prev_seq=self._seq[sym] - 1,
        ))

        if self.trades and self.step % TRADE_EVERY == 0:
            side = "buy" if rng.random() < 0.5 else "sell"
            levels = asks if side == "buy" else bids
            price = min(levels) if side == "buy" else max(levels)
            size = round(rng.uniform(0.2, 4.0), 3)
            recs.append(self.trade(price, size, side, symbol=sym))

        if self.step % SNAPSHOT_EVERY == 0:
            recs.append(self.snapshot(
                bids.items(), asks.items(), symbol=sym, seq=self._seq[sym],
            ))
        return recs

    async def _session(self) -> AsyncIterator[Record]:
        for sym in self.symbols:
            self._rngs[sym] = random.Random(zlib.crc32(sym.encode()) ^ self.seed)
            self._mid[sym] = BASE_MID
            self._seq[sym] = 0
            self._books[sym] = self._make_book(self._rngs[sym], BASE_MID)
            bids, asks = self._books[sym]
            yield self.snapshot(bids.items(), asks.items(), symbol=sym, seq=0)

        while True:
            await asyncio.sleep(max(0.0, self.interval))
            self.step += 1
            for sym in self.symbols:
                for rec in self._step(sym):
                    yield rec

    async def fetch_funding(self) -> float | None:
        return self._funding

    def describe(self) -> dict:
        return {**super().describe(), "synthetic": True, "seed": self.seed}
