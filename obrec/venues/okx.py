"""OKX public books feed.

OKX's ``books`` channel sends a 400-level snapshot followed by incremental
``update`` messages carrying ``seqId`` / ``prevSeqId``. That give us hard
proof of continuity, so a ``prevSeqId`` that does not match the previous
``seqId`` is a genuine hole and forces a resubscribe.

Port 8443 is being retired by OKX; 443 serves the same channel.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import AsyncIterator

import aiohttp
import websockets

from ..models import Record, now_ms, px
from .base import Feed

WS_URL = "wss://ws.okx.com:443/ws/v5/public"
REST_URL = "https://www.okx.com"


class OkxFeed(Feed):
    venue = "okx"
    supports_trades = True
    has_sequence = True
    max_depth = 400
    idle_timeout = 25.0
    has_funding = False

    def __init__(self, symbols, depth=50, *, trades=True, poll_interval=1.0, meta=None):
        super().__init__(symbols, depth, trades=trades, poll_interval=poll_interval, meta=meta)
        self.inst = symbols[0].upper().replace("/", "-")
        self.symbol = self.inst
        self.symbols = [self.inst]
        self.has_funding = self.inst.endswith("-SWAP")

    def _subs(self) -> list[dict]:
        args = [{"channel": "books", "instId": self.inst}]
        if self.trades:
            args.append({"channel": "trades", "instId": self.inst})
        return args

    async def _session(self) -> AsyncIterator[Record]:
        async with websockets.connect(
            WS_URL, open_timeout=15, close_timeout=5, max_size=2**25, ping_interval=20
        ) as ws:
            await ws.send(json.dumps({"op": "subscribe", "args": self._subs()}))
            pinger = asyncio.create_task(self._ping(ws))
            try:
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=self.idle_timeout)
                    for rec in self._handle(raw):
                        yield rec
            finally:
                pinger.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pinger

    async def _ping(self, ws) -> None:
        # OKX drops a connection that is silent for 30s; the text "ping"
        # keeps it alive independently of the protocol-level ping.
        while True:
            await asyncio.sleep(20)
            with contextlib.suppress(Exception):
                await ws.send("ping")

    def _handle(self, raw) -> list[Record]:
        if raw in ("pong", b"pong"):
            return []
        try:
            msg = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []

        arg = msg.get("arg") or {}
        chan = arg.get("channel")
        data = msg.get("data")
        if not isinstance(data, list):
            return []

        if chan == "books":
            out = []
            for item in data:
                bids = [[px(x[0]), px(x[1])] for x in item.get("bids", [])]
                asks = [[px(x[0]), px(x[1])] for x in item.get("asks", [])]
                ts = int(item.get("ts") or 0) or None
                seq = int(item["seqId"]) if item.get("seqId") else None
                prev = int(item["prevSeqId"]) if item.get("prevSeqId") not in (None, "", "-1") else None
                if msg.get("action") == "snapshot":
                    out.append(self.snapshot(bids, asks, symbol=self.inst,
                                             ts_exchange_ms=ts, seq=seq))
                else:
                    out.append(self.delta(bids, asks, symbol=self.inst,
                                          ts_exchange_ms=ts, seq=seq, prev_seq=prev))
            return out

        if chan == "trades":
            out = []
            for t in data:
                side = "buy" if t.get("side") == "buy" else "sell"
                out.append(self.trade(px(t.get("px")), px(t.get("sz")), side,
                                      symbol=self.inst,
                                      ts_exchange_ms=int(t.get("ts") or 0) or None))
            return out

        return []

    # -- REST -------------------------------------------------------------- #

    async def fetch_funding(self) -> float | None:
        if not self.has_funding:
            return None
        async with aiohttp.ClientSession() as s:
            url = f"{REST_URL}/api/v5/public/funding-rate?instId={self.inst}"
            async with s.get(url, headers={"User-Agent": "obrec/0.1"},
                             timeout=aiohttp.ClientTimeout(total=15)) as r:
                r.raise_for_status()
                js = await r.json()
                d = (js.get("data") or [{}])[0]
                v = d.get("fundingRate")
                return float(v) if v not in (None, "") else None

    async def poll_once(self) -> Record:
        async with aiohttp.ClientSession() as s:
            url = f"{REST_URL}/api/v5/market/books?instId={self.inst}&sz={min(self.depth, 400)}"
            async with s.get(url, headers={"User-Agent": "obrec/0.1"},
                             timeout=aiohttp.ClientTimeout(total=15)) as r:
                r.raise_for_status()
                js = await r.json()
        item = (js.get("data") or [{}])[0]
        bids = [[px(x[0]), px(x[1])] for x in item.get("bids", [])]
        asks = [[px(x[0]), px(x[1])] for x in item.get("asks", [])]
        return self.snapshot(bids, asks, symbol=self.inst,
                             ts_exchange_ms=int(item.get("ts") or 0) or None,
                             seq=int(item["seqId"]) if item.get("seqId") else None,
                             mode="poll")

    async def _session_poll(self) -> AsyncIterator[Record]:
        while True:
            yield await self.poll_once()
            await asyncio.sleep(self.poll_interval)
