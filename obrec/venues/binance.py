"""Binance spot depth feed via the public market-data-only endpoints.

``data-api.binance.vision`` / ``data-stream.binance.vision`` serve the same
public market data as the main domain but are explicitly intended for
market-data consumers, and they are reachable from hosts where the main
``api.binance.com`` domain is geo-restricted (as it was during development).

The depth stream is a **diff** feed, so it must be seamed to a REST snapshot
using Binance's documented procedure:

1. open the stream and let updates queue up;
2. fetch ``/api/v3/depth``;
3. discard events whose ``u <= lastUpdateId``;
4. the first applied event must satisfy ``U <= lastUpdateId + 1 <= u``;
5. every later event must satisfy ``U == previous_u + 1``;
6. any violation means the book has a hole: throw it away and resnapshot.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import AsyncIterator

import aiohttp
import websockets

from ..models import Record, levels, now_ms, px, sort_book
from .base import Feed

REST_URL = "https://data-api.binance.vision"
WS_URL = "wss://data-stream.binance.vision/stream"


class BinanceFeed(Feed):
    venue = "binance"
    supports_trades = True
    has_sequence = True
    max_depth = 1000
    idle_timeout = 25.0
    has_funding = False

    def __init__(self, symbols, depth=50, *, trades=True, poll_interval=1.0, meta=None,
                 interval="100ms"):
        super().__init__(symbols, depth, trades=trades, poll_interval=poll_interval, meta=meta)
        raw = symbols[0].upper().replace("/", "").replace("-", "")
        self.symbol = raw
        self.symbols = [raw]
        self.market = raw.lower()
        self.interval = interval
        self._last_u: int | None = None
        self._pending_id = 0
        self._first_after_snapshot = True

    # -- endpoints --------------------------------------------------------- #

    def _ws_url(self) -> str:
        streams = [f"{self.market}@depth@{self.interval}"]
        if self.trades:
            streams.append(f"{self.market}@trade")
        return f"{WS_URL}?streams={'/'.join(streams)}"

    async def _rest_depth(self, session: aiohttp.ClientSession) -> dict:
        limit = 1000 if self.depth > 100 else max(100, self.depth)
        url = f"{REST_URL}/api/v3/depth?symbol={self.symbol}&limit={min(limit, 1000)}"
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
            r.raise_for_status()
            return await r.json()

    # -- session ----------------------------------------------------------- #

    async def _session(self) -> AsyncIterator[Record]:
        async with aiohttp.ClientSession(headers={"User-Agent": "obrec/0.1"}) as http:
            async with websockets.connect(
                self._ws_url(), open_timeout=15, close_timeout=5,
                max_size=2**25, ping_interval=20,
            ) as ws:
                snap = await self._rest_depth(http)
                last_update_id = int(snap["lastUpdateId"])
                self._last_u = None
                self._pending_id = last_update_id
                self._first_after_snapshot = True
                bids = [[px(p), px(q)] for p, q in snap["bids"]]
                asks = [[px(p), px(q)] for p, q in snap["asks"]]
                yield self.snapshot(
                    bids, asks, symbol=self.symbol,
                    ts_recv_ms=now_ms(), seq=last_update_id,
                )
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=self.idle_timeout)
                    for rec in await self._handle(raw, ws, http):
                        yield rec

    async def _handle(self, raw, ws, http) -> list[Record]:
        try:
            env = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
        stream = env.get("stream", "")
        d = env.get("data") or {}
        kind = d.get("e")

        if kind == "trade" or "@trade" in stream:
            return [self.trade(
                px(d.get("p")), px(d.get("q")),
                "sell" if d.get("m") else "buy",   # m = buyer is maker
                symbol=self.symbol,
                ts_exchange_ms=int(d.get("T") or d.get("E") or 0) or None,
            )]

        if kind != "depthUpdate":
            return []

        U = int(d["U"])
        u = int(d["u"])
        b = [[px(p), px(q)] for p, q in d.get("b", [])]
        a = [[px(p), px(q)] for p, q in d.get("a", [])]

        if self._last_u is None:
            # Binance's seam, step 3: anything that ended before the snapshot
            # is already reflected in it, so drop it silently. This is the
            # common case, because the socket buffers events while the REST
            # snapshot is in flight.
            if u <= self._pending_id:
                return []
            # Step 4: the first surviving event must straddle lastUpdateId.
            if not (U <= self._pending_id + 1 <= u):
                return await self._collect_resync(
                    ws, http, f"first event [{U},{u}] misses snapshot {self._pending_id}")
            prev = self._pending_id          # chain onto the snapshot's seq
        elif U != self._last_u + 1:
            if u <= self._last_u:
                return []  # stale duplicate
            return await self._collect_resync(
                ws, http, f"expected U={self._last_u + 1}, got {U}")
        else:
            prev = U - 1

        self._last_u = u
        self._first_after_snapshot = False
        return [self.delta(
            b, a, symbol=self.symbol,
            ts_exchange_ms=int(d.get("E") or 0) or None,
            seq=u, prev_seq=prev,
        )]

    async def _collect_resync(self, ws, http, why: str) -> list[Record]:
        out: list[Record] = []
        async for rec in self._resync(ws, http, why):
            out.append(rec)
        return out

    async def _resync(self, ws, http, why: str) -> AsyncIterator[Record]:
        """Snapshot again after a hole. The hole is real and is reported."""
        snap = await self._rest_depth(http)
        self._pending_id = int(snap["lastUpdateId"])
        self._last_u = None
        self._first_after_snapshot = True
        bids = [[px(p), px(q)] for p, q in snap["bids"]]
        asks = [[px(p), px(q)] for p, q in snap["asks"]]
        yield self._status("resync", f"binance depth hole ({why}); resnapshotted at {self._pending_id}")
        yield self.snapshot(
            bids, asks, symbol=self.symbol, ts_recv_ms=now_ms(),
            seq=self._pending_id,
        )

    # -- poll fallback ----------------------------------------------------- #

    async def _session_poll(self) -> AsyncIterator[Record]:
        async with aiohttp.ClientSession(headers={"User-Agent": "obrec/0.1"}) as http:
            while True:
                snap = await self._rest_depth(http)
                bids = [[px(p), px(q)] for p, q in snap["bids"]]
                asks = [[px(p), px(q)] for p, q in snap["asks"]]
                yield self.snapshot(
                    bids, asks, symbol=self.symbol,
                    ts_recv_ms=now_ms(), seq=int(snap["lastUpdateId"]), mode="poll",
                )
                await asyncio.sleep(self.poll_interval)
