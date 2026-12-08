"""Shared feed machinery: reconnect with exponential backoff, idle watchdogs,
status records and the helpers every venue needs to emit records.

Every venue feed is a plain async generator of :class:`obrec.models.Record`.
The recorder does the writing; the feed only knows how to stay connected and
turn venue messages into snapshot / delta / trade events.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from typing import AsyncIterator, Iterable

from ..models import (
    MODE_WS,
    Record,
    TYPE_DELTA,
    TYPE_SNAPSHOT,
    TYPE_STATUS,
    TYPE_TRADE,
    levels,
    now_ms,
    px,
    sort_book,
)

#: Backoff schedule shared by every venue.
BACKOFF_BASE = 0.5
BACKOFF_CAP = 30.0
#: A session that lived this long is considered healthy; reset the backoff.
HEALTHY_SESSION_S = 10.0


class Feed:
    """Base class. Subclasses implement :meth:`_session`."""

    venue: str = "unknown"
    supports_trades: bool = False
    has_sequence: bool = False
    #: Hard cap on levels the venue will give us (None = as deep as we ask).
    max_depth: int | None = None
    #: Reconnect if the socket is silent for this many seconds.
    idle_timeout: float = 30.0
    #: Does this venue publish a funding rate for the instrument?
    has_funding: bool = False

    def __init__(
        self,
        symbols: list[str],
        depth: int = 50,
        *,
        trades: bool = True,
        poll_interval: float = 1.0,
        meta: dict | None = None,
    ) -> None:
        self.symbols = list(symbols)
        self.symbol = self.symbols[0] if self.symbols else ""
        self.depth = depth
        self.trades = trades
        self.poll_interval = poll_interval
        self.meta = meta or {}
        self._funding: float | None = None
        self._last_price: dict[str, float | None] = {s: None for s in self.symbols}

        #: "ws" (default) or "poll" (explicitly labelled fallback)
        self.mode: str = "ws"

        # counters the recorder folds into its run summary
        self.reconnects = 0
        self.messages = 0

        if self.max_depth is not None and depth > self.max_depth:
            self.depth = self.max_depth

    # -- public ------------------------------------------------------------ #

    async def stream(self) -> AsyncIterator[Record]:
        """Yield records forever, reconnecting with exponential backoff."""
        attempt = 0
        funding_task: asyncio.Task | None = None
        if self.has_funding:
            funding_task = asyncio.create_task(self._funding_loop(), name=f"{self.venue}-funding")
        try:
            while True:
                started = time.monotonic()
                try:
                    yield self._status("connect", f"attempt {attempt + 1}")
                    gen = (
                        self._session_poll()
                        if self.mode == "poll" and hasattr(self, "_session_poll")
                        else self._session()
                    )
                    async for rec in gen:
                        self.messages += 1
                        yield rec
                    raise ConnectionError("session ended")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - every failure is retryable
                    lived = time.monotonic() - started
                    if lived >= HEALTHY_SESSION_S:
                        attempt = 0
                    self.reconnects += 1 if lived > 0.1 else 0
                    delay = min(BACKOFF_CAP, BACKOFF_BASE * (2 ** attempt))
                    delay *= 0.8 + random.random() * 0.4  # jitter
                    attempt += 1
                    yield self._status(
                        "reconnect",
                        f"{type(exc).__name__}: {exc}; retry in {delay:.1f}s",
                    )
                    await asyncio.sleep(delay)
        finally:
            if funding_task is not None:
                funding_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await funding_task

    async def _session(self) -> AsyncIterator[Record]:
        raise NotImplementedError

    async def fetch_funding(self) -> float | None:
        return None

    async def resnapshot(self):
        """Yield a fresh full book from REST mid-stream, if that is safe.

        Only venues whose live diffs carry no sequence number (Polymarket)
        can be refreshed without breaking the diff seam, so the default is a
        no-op and those venues override it.
        """
        for _ in ():
            yield  # pragma: no cover

    async def _funding_loop(self) -> None:
        while True:
            try:
                val = await self.fetch_funding()
                if val is not None:
                    self._funding = val
            except Exception:  # noqa: BLE001 - funding is decoration, never fatal
                pass
            await asyncio.sleep(60.0)

    # -- record helpers ---------------------------------------------------- #

    def _status(self, kind: str, note: str, symbol: str | None = None) -> Record:
        return Record(
            type=TYPE_STATUS,
            ts_recv_ms=now_ms(),
            venue=self.venue,
            symbol=symbol or self.symbol,
            note=f"{kind}: {note}",
            funding=self._funding,
        )

    def snapshot(
        self,
        bids: Iterable,
        asks: Iterable,
        *,
        symbol: str | None = None,
        ts_exchange_ms: int | None = None,
        ts_recv_ms: int | None = None,
        seq: int | None = None,
        prev_seq: int | None = None,
        mode: str = MODE_WS,
        last: float | None = None,
    ) -> Record:
        b, a = sort_book(bids, asks)
        return Record(
            type=TYPE_SNAPSHOT,
            ts_recv_ms=ts_recv_ms or now_ms(),
            ts_exchange_ms=ts_exchange_ms,
            venue=self.venue,
            symbol=symbol or self.symbol,
            bids=[[p, s] for p, s in b[: self.depth]],
            asks=[[p, s] for p, s in a[: self.depth]],
            last=last if last is not None else self._last_price.get(symbol or self.symbol),
            funding=self._funding,
            depth=self.depth,
            seq=seq,
            prev_seq=prev_seq,
            mode=mode,
            market=self.meta.get("market"),
            outcome=self.meta.get("outcomes", {}).get(symbol or self.symbol),
            pair_token=self.meta.get("pairs", {}).get(symbol or self.symbol),
        )

    def delta(
        self,
        bids: Iterable,
        asks: Iterable,
        *,
        symbol: str | None = None,
        ts_exchange_ms: int | None = None,
        ts_recv_ms: int | None = None,
        seq: int | None = None,
        prev_seq: int | None = None,
        seq_break: bool = False,
    ) -> Record:
        sym = symbol or self.symbol
        return Record(
            type=TYPE_DELTA,
            ts_recv_ms=ts_recv_ms or now_ms(),
            ts_exchange_ms=ts_exchange_ms,
            venue=self.venue,
            symbol=sym,
            bids=levels(bids),
            asks=levels(asks),
            last=self._last_price.get(sym),
            funding=self._funding,
            depth=self.depth,
            seq=seq,
            prev_seq=prev_seq,
            seq_break=seq_break,
            market=self.meta.get("market"),
            outcome=self.meta.get("outcomes", {}).get(sym),
            pair_token=self.meta.get("pairs", {}).get(sym),
        )

    def trade(
        self,
        price: float,
        size: float,
        side: str,
        *,
        symbol: str | None = None,
        ts_exchange_ms: int | None = None,
        ts_recv_ms: int | None = None,
    ) -> Record:
        sym = symbol or self.symbol
        self._last_price[sym] = price
        return Record(
            type=TYPE_TRADE,
            ts_recv_ms=ts_recv_ms or now_ms(),
            ts_exchange_ms=ts_exchange_ms,
            venue=self.venue,
            symbol=sym,
            last=price,
            funding=self._funding,
            trades=[{"ts": ts_exchange_ms or ts_recv_ms or now_ms(),
                     "px": price, "sz": size, "side": side}],
            market=self.meta.get("market"),
            outcome=self.meta.get("outcomes", {}).get(sym),
            pair_token=self.meta.get("pairs", {}).get(sym),
        )

    # -- misc -------------------------------------------------------------- #

    def describe(self) -> dict:
        return {
            "venue": self.venue,
            "symbols": self.symbols,
            "depth": self.depth,
            "trades": self.trades,
            "sequence_numbers": self.has_sequence,
            "funding": self.has_funding,
            **({"market": self.meta.get("market")} if self.meta.get("market") else {}),
        }
