"""Polymarket CLOB market-channel feed, keyed by ERC-1155 ``token_id``.

A binary Polymarket market has two tokens (YES and NO). To do anything
useful with a prediction-market book you need **both**, because a complete
set (1 YES + 1 NO) redeems for exactly $1.00 and that is the whole game.

This feed subscribes to every token id it is given in one connection and
writes one record stream per token id (``symbol`` = token id), tagging each
record with the parent market, the outcome label and the sibling token so the
analyser can pair them back up.

Polymarket's ``price_change`` events carry no sequence numbers, so continuity
cannot be *proven*. Deltas are still applied (the venue's hashes and the
periodic full ``book`` re-sends are our only cross-checks) and are recorded
with ``seq`` absent. :mod:`obrec.analyse` reports what fraction of the book
was rebuilt from unverified deltas rather than pretending otherwise.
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

WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
CLOB = "https://clob.polymarket.com"
GAMMA = "https://gamma-api.polymarket.com"


class PolymarketFeed(Feed):
    venue = "polymarket"
    supports_trades = True
    has_sequence = False
    max_depth = None          # full book is sent; we truncate ourselves
    idle_timeout = 150.0      # prediction books go quiet for long stretches
    has_funding = False

    def __init__(self, symbols, depth=50, *, trades=True, poll_interval=1.0, meta=None):
        super().__init__(symbols, depth, trades=trades, poll_interval=poll_interval, meta=meta)
        self.tokens = list(symbols)
        self.symbol = self.tokens[0] if self.tokens else ""

    # -- session ----------------------------------------------------------- #

    async def _session(self) -> AsyncIterator[Record]:
        async with websockets.connect(
            WS_URL, open_timeout=20, close_timeout=5,
            max_size=2**26, ping_interval=None,
        ) as ws:
            await ws.send(json.dumps({"assets_ids": self.tokens, "type": "market"}))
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
            await asyncio.sleep(10)
            with contextlib.suppress(Exception):
                await ws.send("PING")

    # -- parsing ----------------------------------------------------------- #

    def _handle(self, raw) -> list[Record]:
        if raw in ("PONG", "PING", b"PONG", b"PING"):
            return []
        try:
            msg = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
        items = msg if isinstance(msg, list) else [msg]
        out: list[Record] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            et = it.get("event_type")
            if et == "book" or (et is None and "bids" in it and "asks" in it):
                out.extend(self._on_book(it))
            elif et == "price_change":
                out.extend(self._on_price_change(it))
            elif et == "last_trade_price":
                out.extend(self._on_last_trade(it))
            elif et == "tick_size_change":
                out.append(self._status(
                    "tick_size",
                    f"{it.get('asset_id')} tick -> {it.get('new_tick_size')} at {it.get('timestamp')}",
                    symbol=it.get("asset_id") or self.symbol,
                ))
        return out

    def _on_book(self, it: dict) -> list[Record]:
        asset = it.get("asset_id") or self.symbol
        bids = [[px(x["price"]), px(x["size"])] for x in it.get("bids", [])]
        asks = [[px(x["price"]), px(x["size"])] for x in it.get("asks", [])]
        return [self.snapshot(
            bids, asks,
            symbol=asset,
            ts_exchange_ms=int(it.get("timestamp") or 0) or None,
        )]

    def _on_price_change(self, it: dict) -> list[Record]:
        ch = it.get("price_changes") or []
        bids: dict[str, list] = {}
        asks: dict[str, list] = {}
        for c in ch:
            asset = c.get("asset_id") or it.get("asset_id") or self.symbol
            side = (c.get("side") or "").upper()
            level = [px(c.get("price")), px(c.get("size"))]
            (bids if side == "BUY" else asks).setdefault(asset, []).append(level)
        ts = int(it.get("timestamp") or 0) or None
        out: list[Record] = []
        for asset in set(bids) | set(asks):
            out.append(self.delta(
                bids.get(asset, []), asks.get(asset, []),
                symbol=asset, ts_exchange_ms=ts, seq=None, prev_seq=None,
            ))
        return out

    def _on_last_trade(self, it: dict) -> list[Record]:
        if not self.trades:
            return []
        asset = it.get("asset_id") or self.symbol
        side = (it.get("side") or "").lower()
        if side not in ("buy", "sell"):
            side = "unknown"
        return [self.trade(
            px(it.get("price")), px(it.get("size")), side,
            symbol=asset,
            ts_exchange_ms=int(it.get("timestamp") or 0) or None,
        )]

    # -- poll fallback ----------------------------------------------------- #

    async def poll_once(self, http: aiohttp.ClientSession) -> list[Record]:
        out = []
        for tok in self.tokens:
            async with http.get(f"{CLOB}/book?token_id={tok}",
                                timeout=aiohttp.ClientTimeout(total=15)) as r:
                r.raise_for_status()
                js = await r.json()
            out.append(self.snapshot(
                [[px(x["price"]), px(x["size"])] for x in js.get("bids", [])],
                [[px(x["price"]), px(x["size"])] for x in js.get("asks", [])],
                symbol=tok,
                ts_exchange_ms=int(js.get("timestamp") or 0) or None,
                mode="poll",
            ))
        return out

    async def _session_poll(self) -> AsyncIterator[Record]:
        async with aiohttp.ClientSession(headers={"User-Agent": "obrec/0.1"}) as http:
            while True:
                for rec in await self.poll_once(http):
                    yield rec
                await asyncio.sleep(self.poll_interval)

    async def resnapshot(self):
        """Periodic REST full-book anchor.

        Polymarket deltas carry no sequence numbers, so drift cannot be
        detected from the stream. A periodic REST book puts a known-good
        anchor into the recording that replay can re-seat on.
        """
        async with aiohttp.ClientSession(headers={"User-Agent": "obrec/0.1"}) as http:
            for rec in await self.poll_once(http):
                rec.note = "periodic_resnapshot(rest)"
                yield rec


# --------------------------------------------------------------------------- #
# market resolution (public REST, read-only)
# --------------------------------------------------------------------------- #


def _fees_from_clob(md: dict) -> dict:
    """Normalise Polymarket fee metadata to a fraction-of-shares rate."""
    out = {"maker_bps": 0.0, "taker_bps": 0.0, "taker_rate": 0.0, "source": "clob"}
    for key, dest in (("maker_base_fee", "maker_bps"), ("taker_base_fee", "taker_bps")):
        v = md.get(key)
        if isinstance(v, (int, float)):
            out[dest] = float(v)
    fs = md.get("feeSchedule") or md.get("fee_schedule")
    if isinstance(fs, dict) and fs.get("rate") is not None:
        out["taker_rate"] = float(fs["rate"])     # already a fraction
        out["exponent"] = fs.get("exponent", 1)
        out["taker_only"] = bool(fs.get("takerOnly", True))
        out["source"] = "feeSchedule"
    elif out["taker_bps"]:
        out["taker_rate"] = out["taker_bps"] / 10_000.0
    return out


async def resolve_market(spec: str) -> dict:
    """Resolve ``--symbol`` into token ids + metadata.

    Accepts:
      * a comma-separated pair of token ids (YES,NO or NO,YES)
      * a single token id (records fine; no complete-set pairing)
      * a market slug or question fragment (resolved through the Gamma API)
    """
    if "," in spec:
        toks = [t.strip() for t in spec.split(",") if t.strip()]
        return await _resolve_tokens(toks)

    if spec.isdigit() and len(spec) > 40:
        return {"tokens": [{"token_id": spec, "outcome": "TOKEN0"}], "slug": None,
                "condition_id": None, "question": None, "fees": {}, "tick_size": None,
                "neg_risk": None}

    # Try gamma: exact slug first, then a search on the question text.
    async with aiohttp.ClientSession(headers={"User-Agent": "obrec/0.1"}) as s:
        for url in (
            f"{GAMMA}/markets?slug={spec}",
            f"{GAMMA}/markets?closed=false&limit=20&order=volumeNum&ascending=false",
        ):
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status != 200:
                    continue
                js = await r.json()
            for m in js if isinstance(js, list) else [js]:
                if url.endswith(spec) or spec.lower() in (m.get("question") or "").lower():
                    toks = json.loads(m.get("clobTokenIds") or "[]")
                    if toks:
                        return await _resolve_market_dict(m, toks)
    raise SystemExit(f"could not resolve Polymarket market {spec!r}")


async def _resolve_tokens(toks: list[str]) -> dict:
    """Given token ids, try to find the parent market for labels and fees."""
    for m in await _scan_gamma_for_tokens(toks):
        try:
            ctoks = json.loads(m.get("clobTokenIds") or "[]")
        except (json.JSONDecodeError, TypeError):
            continue
        if toks[0] in ctoks:
            return await _resolve_market_dict(m, ctoks)
    return {"tokens": [{"token_id": t, "outcome": f"TOKEN{i}"} for i, t in enumerate(toks)],
            "slug": None, "condition_id": None, "question": None, "fees": {},
            "tick_size": None, "neg_risk": None}


async def _scan_gamma_for_tokens(toks: list[str]) -> list[dict]:
    async with aiohttp.ClientSession(headers={"User-Agent": "obrec/0.1"}) as s:
        async with s.get(
            f"{GAMMA}/markets?closed=false&limit=500&order=volumeNum&ascending=false",
            timeout=aiohttp.ClientTimeout(total=25),
        ) as r:
            if r.status != 200:
                return []
            js = await r.json()
    want = set(toks)
    out = []
    for m in js:
        try:
            ids = set(json.loads(m.get("clobTokenIds") or "[]"))
        except (json.JSONDecodeError, TypeError):
            continue
        if ids & want:
            out.append(m)
    return out


async def _resolve_market_dict(m: dict, toks: list[str]) -> dict:
    try:
        outcomes = json.loads(m.get("outcomes") or "[]")
    except (json.JSONDecodeError, TypeError):
        outcomes = []
    cid = m.get("conditionId") or m.get("condition_id")
    fees, tick, neg = {}, None, m.get("negRisk")
    if cid:
        async with aiohttp.ClientSession(headers={"User-Agent": "obrec/0.1"}) as s:
            with contextlib.suppress(Exception):
                async with s.get(f"{CLOB}/markets/{cid}",
                                 timeout=aiohttp.ClientTimeout(total=20)) as r:
                    if r.status == 200:
                        md = await r.json()
                        fees = _fees_from_clob(md)
                        tick = md.get("minimum_tick_size")
                        neg = md.get("neg_risk", neg)
            with contextlib.suppress(Exception):
                async with s.get(f"{CLOB}/tick-size?token_id={toks[0]}",
                                 timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status == 200:
                        tick = (await r.json()).get("minimum_tick_size") or tick
    return {
        "tokens": [
            {"token_id": t, "outcome": (outcomes[i] if i < len(outcomes) else f"TOKEN{i}")}
            for i, t in enumerate(toks)
        ],
        "slug": m.get("slug"),
        "condition_id": cid,
        "question": m.get("question"),
        "fees": fees,
        "tick_size": tick,
        "neg_risk": neg,
        "volume": m.get("volume"),
        "liquidity": m.get("liquidity"),
    }
