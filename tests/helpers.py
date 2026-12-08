"""Shared test helpers: record and partition builders (no network)."""

from __future__ import annotations

import json
from pathlib import Path

from obrec.storage import PartitionWriter

#: 2025-01-01T00:00:00Z
T0 = 1_735_689_600_000


def rec(
    rtype: str = "snapshot",
    ts_ms: int = T0,
    *,
    venue: str = "testvenue",
    symbol: str = "SYM",
    bids=(),
    asks=(),
    **kw,
) -> dict:
    d = {
        "type": rtype,
        "ts_recv_ms": ts_ms,
        "ts_exchange_ms": kw.pop("ts_ex", None),
        "venue": venue,
        "symbol": symbol,
        "bids": [[float(p), float(s)] for p, s in bids],
        "asks": [[float(p), float(s)] for p, s in asks],
        "last": kw.pop("last", None),
        "funding": kw.pop("funding", None),
    }
    d.update(kw)
    return d


def write_partition(root: Path, venue: str, symbol: str, records: list[dict], **kw) -> Path:
    w = PartitionWriter(root, venue, symbol, **kw)
    for r in records:
        w.write(r)
    w.seal()
    return w._dir.parent  # noqa: SLF001 - tests inspect layout deliberately


def write_meta(sdir: Path, **meta) -> None:
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "meta.json").write_text(json.dumps(meta))


def make_complete_set_recording(
    root: Path,
    *,
    yes: str = "11111111111111111111111111111111111111111111111111111111111111111",
    no: str = "22222222222222222222222222222222222222222222222222222222222222222",
    fill_both: bool = True,
) -> Path:
    """A tiny synthetic Polymarket pair recording.

    YES 0.40 x 0.42, NO 0.58 x 0.60 -> sum of best bids 0.98, i.e. 2 cents of
    gross edge per complete set. Queue at each bid is 100; the seller prints
    are 150, so 100 goes to the queue ahead and 50 would fill a 50-lot.
    """
    yes_recs = [
        rec("snapshot", T0, venue="polymarket", symbol=yes,
            bids=[[0.40, 100.0]], asks=[[0.42, 100.0]], market="0xabc", outcome="Yes",
            pair_token=no),
        rec("trade", T0 + 1000, venue="polymarket", symbol=yes, last=0.40,
            trades=[{"ts": T0 + 1000, "px": 0.40, "sz": 150.0, "side": "sell"}]),
        rec("snapshot", T0 + 4000, venue="polymarket", symbol=yes,
            bids=[[0.40, 100.0]], asks=[[0.42, 100.0]], market="0xabc", outcome="Yes",
            pair_token=no),
    ]
    no_recs = [
        rec("snapshot", T0, venue="polymarket", symbol=no,
            bids=[[0.58, 100.0]], asks=[[0.60, 100.0]], market="0xabc", outcome="No",
            pair_token=yes),
    ]
    if fill_both:
        no_recs.append(rec("trade", T0 + 1500, venue="polymarket", symbol=no, last=0.58,
                           trades=[{"ts": T0 + 1500, "px": 0.58, "sz": 150.0,
                                    "side": "sell"}]))
    no_recs.append(rec("snapshot", T0 + 5000, venue="polymarket", symbol=no,
                       bids=[[0.58, 100.0]], asks=[[0.60, 100.0]], market="0xabc",
                       outcome="No", pair_token=yes))

    ydir = write_partition(root, "polymarket", yes, yes_recs)
    ndir = write_partition(root, "polymarket", no, no_recs)
    common = dict(venue="polymarket", market="0xabc", question="Test market",
                  slug="test-market", outcomes={yes: "Yes", no: "No"},
                  pairs={yes: no, no: yes},
                  fees={"maker_bps": 0, "taker_bps": 0, "taker_rate": 0.0},
                  tick_size=0.01)
    write_meta(ydir, **common)
    write_meta(ndir, **common)
    return root / "polymarket"
