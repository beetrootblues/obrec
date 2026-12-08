"""Record and event model shared by the recorder, analyser and backtester.

On-disk format (one JSON object per line, gzip members):

    {
      "type":    "snapshot" | "delta" | "trade" | "status" | "heartbeat",
      "ts_recv_ms":    int,      # local wall clock when we parsed the message
      "ts_exchange_ms": int|null,# venue timestamp when the venue provides one
      "venue":   str,
      "symbol":  str,
      "bids":    [[price, size], ...],
      "asks":    [[price, size], ...],
      "last":    float|null,     # last trade price, if the venue exposes it
      "funding": float|null,     # funding rate, only on venues that have it
      ...
    }

Semantics of ``bids``/``asks`` depend on ``type``:

  snapshot  full book, best level first, truncated to the requested depth.
  delta     *only the levels that changed*. A size of 0 removes the level.
  trade     bids/asks empty; prints live in ``trades``.
  status    connection / resync / gap markers, bids/asks empty.
  heartbeat liveness + live counters, bids/asks empty.

Recording changes rather than the whole book is what keeps a multi-venue
recording small enough to keep. ``replay.py`` rebuilds the book from
snapshot + deltas and does not care which venue produced them.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Any, Iterable

# --------------------------------------------------------------------------- #
# record types
# --------------------------------------------------------------------------- #

TYPE_SNAPSHOT = "snapshot"
TYPE_DELTA = "delta"
TYPE_TRADE = "trade"
TYPE_STATUS = "status"
TYPE_HEARTBEAT = "heartbeat"

MODE_WS = "ws"
MODE_POLL = "poll"

#: Fields always present in a record, in stable order.
REQUIRED_FIELDS = (
    "type",
    "ts_recv_ms",
    "ts_exchange_ms",
    "venue",
    "symbol",
    "bids",
    "asks",
    "last",
    "funding",
)


def now_ms() -> int:
    return int(time.time() * 1000)


def px(x: Any) -> float:
    """Parse a venue price/size into float, defensively.

    Venues send prices as strings ("0.035"), ints, or floats. Rounding here
    keeps Polymarket's 3-decimal tick exact and stops float noise from
    creating phantom price levels that never merge on replay.
    """
    if x is None:
        return 0.0
    v = float(x)
    return round(v, 10)


def levels(raw: Iterable[Any]) -> list[list[float]]:
    """Normalise ``[[px, sz], ...]`` (lists, tuples, or dicts) to float pairs."""
    out: list[list[float]] = []
    for lv in raw:
        if isinstance(lv, dict):
            p = lv.get("price", lv.get("px"))
            s = lv.get("size", lv.get("sz"))
        else:
            p, s = lv[0], lv[1]
        out.append([px(p), px(s)])
    return out


@dataclass(slots=True)
class Record:
    """One captured market-data event."""

    type: str
    ts_recv_ms: int
    venue: str
    symbol: str
    ts_exchange_ms: int | None = None
    bids: list[list[float]] = field(default_factory=list)
    asks: list[list[float]] = field(default_factory=list)
    last: float | None = None
    funding: float | None = None

    # provenance / integrity ------------------------------------------------
    mode: str = MODE_WS
    depth: int | None = None
    seq: int | None = None
    prev_seq: int | None = None
    seq_break: bool = False

    # polymarket complete-set bookkeeping -----------------------------------
    market: str | None = None
    outcome: str | None = None
    pair_token: str | None = None

    # trade events ----------------------------------------------------------
    trades: list[dict] | None = None

    # human readable reason for a status record ----------------------------
    note: str | None = None

    # heartbeat counters ----------------------------------------------------
    stats: dict | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        # Drop keys that carry no information so lines stay small.
        for k in (
            "seq",
            "prev_seq",
            "market",
            "outcome",
            "pair_token",
            "trades",
            "note",
            "stats",
            "depth",
        ):
            if d.get(k) is None:
                d.pop(k, None)
        if not d["seq_break"]:
            d.pop("seq_break", None)
        if d.get("mode") == MODE_WS:
            d.pop("mode", None)  # ws is the default; only poll is labelled
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Record":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass(slots=True)
class Trade:
    """A single print used by the fill model."""

    ts_ms: int
    price: float
    size: float
    #: "buy"  = aggressor bought (hit the ask)
    #: "sell" = aggressor sold  (hit the bid)
    #: "unknown" when the venue does not say
    aggressor: str = "unknown"

    def to_dict(self) -> dict:
        return {"ts": self.ts_ms, "px": self.price, "sz": self.size, "side": self.aggressor}


def sort_book(bids: Iterable, asks: Iterable):
    """Return (bids desc, asks asc), dropping non-positive sizes.

    Accepts ``[[px, sz]]``, ``[(px, sz)]``, venue lists with extra columns
    (OKX sends 4-tuples) and dicts (Hyperliquid/Polymarket send objects).
    """
    def pairs(raw: Iterable) -> list[tuple[float, float]]:
        out = []
        for lv in raw:
            p, s = _extract(lv)
            if s > 0:
                out.append((p, s))
        return out

    return (sorted(pairs(bids), key=lambda t: -t[0]),
            sorted(pairs(asks), key=lambda t: t[0]))


def _extract(lv) -> tuple[float, float]:
    if isinstance(lv, dict):
        p = lv.get("price", lv.get("px"))
        s = lv.get("size", lv.get("sz"))
    else:
        p, s = lv[0], lv[1]
    return px(p), px(s)
