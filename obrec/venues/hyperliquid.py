"""Hyperliquid L2 feed (public, read-only).

Hyperliquid's ``l2Book`` subscription pushes a **full snapshot every time**,
20 levels per side, with no sequence numbers. There is therefore no such thing
as a detectable sequence gap here: continuity is proven by the venue, not by
us, and the recorder labels these records ``snapshot`` with ``seq`` omitted.
A silent socket is the only failure mode, so the idle watchdog is tight.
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

WS_URL = "wss://api.hyperliquid.xyz/ws"
INFO_URL = "https://api.hyperliquid.xyz/info"


class HyperliquidFeed(Feed):
    venue = "hyperliquid"
    supports_trades = True
    has_sequence = False
    max_depth = 20          # venue hard cap on l2Book
    idle_timeout = 15.0
    has_funding = True

    def __init__(self, symbols, depth=50, *, trades=True, poll_interval=1.0, meta=None):
        super().__init__(symbols, depth, trades=trades, poll_interval=poll_interval, meta=meta)
        self.coin = self.symbol

    # -- subscription ------------------------------------------------------ #

    def _subs(self) -> list[dict]:
        # ``fast: true`` matters. Without it Hyperliquid only pushes l2Book when
        # the *aggregated* top-20 changes, which measured as ~1 message per 10s
        # on BTC — useless for queue modelling. With it we get a full 20-level
        # snapshot roughly twice a second.
        subs = [{"type": "l2Book", "coin": self.coin, "fast": True}]
        if self.trades:
            subs.append({"type": "trades", "coin": self.coin})
        return subs

    async def _session(self) -> AsyncIterator[Record]:
        async with websockets.connect(
            WS_URL, open_timeout=15, close_timeout=5, max_size=2**25, ping_interval=20
        ) as ws:
            for sub in self._subs():
                await ws.send(json.dumps({"method": "subscribe", "subscription": sub}))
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
        while True:
            await asyncio.sleep(20)
            with contextlib.suppress(Exception):
                await ws.send(json.dumps({"method": "ping"}))

    # -- parsing ----------------------------------------------------------- #

    def _handle(self, raw) -> list[Record]:
        try:
            msg = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
        chan = msg.get("channel")
        data = msg.get("data")

        if chan == "l2Book" and isinstance(data, dict):
            lv = data.get("levels") or [[], []]
            bids = lv[0] if len(lv) > 0 else []
            asks = lv[1] if len(lv) > 1 else []
            return [self.snapshot(
                bids, asks,
                symbol=self.coin,
                ts_exchange_ms=int(data.get("time") or 0) or None,
                ts_recv_ms=now_ms(),
            )]

        if chan == "trades" and isinstance(data, list):
            out = []
            for t in data:
                side = "buy" if t.get("side") == "B" else "sell"
                out.append(self.trade(
                    px(t.get("px")), px(t.get("sz")), side,
                    symbol=self.coin,
                    ts_exchange_ms=int(t.get("time") or 0) or None,
                ))
            return out

        return []

    # -- REST -------------------------------------------------------------- #

    async def _post_info(self, payload: dict):
        async with aiohttp.ClientSession() as s:
            async with s.post(INFO_URL, json=payload,
                              headers={"User-Agent": "obrec/0.1"},
                              timeout=aiohttp.ClientTimeout(total=15)) as r:
                r.raise_for_status()
                return await r.json()

    async def fetch_funding(self) -> float | None:
        data = await self._post_info({"type": "metaAndAssetCtxs"})
        if not isinstance(data, list) or len(data) < 2:
            return None
        meta, ctxs = data[0], data[1]
        for i, asset in enumerate(meta.get("universe", [])):
            if asset.get("name") == self.coin and i < len(ctxs):
                f = ctxs[i].get("funding")
                return float(f) if f is not None else None
        return None

    async def poll_once(self) -> Record:
        """REST fallback: one full book snapshot."""
        data = await self._post_info({"type": "l2Book", "coin": self.coin})
        lv = data.get("levels") or [[], []]
        return self.snapshot(
            lv[0], lv[1],
            symbol=self.coin,
            ts_exchange_ms=int(data.get("time") or 0) or None,
            mode="poll",
        )

    async def _session_poll(self) -> AsyncIterator[Record]:
        while True:
            yield await self.poll_once()
            await asyncio.sleep(self.poll_interval)
