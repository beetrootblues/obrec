"""The synthetic feed: deterministic, contract-compliant and replayable.

These tests do not touch the network. They exercise the same record
constructors the real venues use, so a bug in the book/delta contract shows up
here before it shows up in a live recording.
"""

from __future__ import annotations

import asyncio

import pytest

from obrec.replay import Replayer, build_sources
from obrec.storage import PartitionWriter
from obrec.venues.synth import BASE_MID, SynthFeed


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setenv("OBREC_SYNTH_INTERVAL", "0")
    monkeypatch.setenv("OBREC_SYNTH_SEED", "11")


def drain(feed: SynthFeed, n: int) -> list[dict]:
    async def go():
        out = []
        async for rec in feed._session():  # noqa: SLF001 - the generator under test
            out.append(rec.to_dict())
            if len(out) >= n:
                break
        return out

    return asyncio.run(go())


def shape(records: list[dict]) -> list[dict]:
    """Record fields that must be reproducible, timestamps excluded."""
    keep = ("type", "venue", "symbol", "bids", "asks", "last",
            "seq", "prev_seq", "funding")
    out = []
    for r in records:
        d = {k: r.get(k) for k in keep}
        # trade timestamps are wall-clock at generation; the print itself is
        # what must be reproducible
        d["trades"] = [{k: t.get(k) for k in ("px", "sz", "side")}
                       for t in (r.get("trades") or [])]
        out.append(d)
    return out


def test_first_record_is_a_valid_snapshot():
    recs = drain(SynthFeed(["TEST"], 10), 1)
    snap = recs[0]
    assert snap["type"] == "snapshot"
    assert len(snap["bids"]) == 10 and len(snap["asks"]) == 10
    bid_prices = [p for p, _ in snap["bids"]]
    ask_prices = [p for p, _ in snap["asks"]]
    assert bid_prices == sorted(bid_prices, reverse=True)
    assert ask_prices == sorted(ask_prices)
    assert bid_prices[0] < ask_prices[0], "book must not be crossed"
    assert all(size > 0 for _, size in snap["bids"] + snap["asks"])


def test_same_seed_is_identical():
    a = shape(drain(SynthFeed(["TEST"], 10), 60))
    b = shape(drain(SynthFeed(["TEST"], 10), 60))
    assert a == b


def test_different_seed_moves_the_book(monkeypatch):
    a = shape(drain(SynthFeed(["TEST"], 10), 40))
    monkeypatch.setenv("OBREC_SYNTH_SEED", "99")
    b = shape(drain(SynthFeed(["TEST"], 10), 40))
    assert a != b


def test_symbols_get_their_own_path():
    feed = SynthFeed(["AAA", "BBB"], 5)
    recs = drain(feed, 40)
    a = [r["bids"][0][1] for r in recs if r["symbol"] == "AAA" and r["type"] == "snapshot"]
    b = [r["bids"][0][1] for r in recs if r["symbol"] == "BBB" and r["type"] == "snapshot"]
    assert a and b and a != b


def test_deltas_carry_contiguous_sequence_numbers():
    recs = drain(SynthFeed(["TEST"], 10), 80)
    deltas = [r for r in recs if r["type"] == "delta"]
    assert len(deltas) > 20
    for prev, cur in zip(deltas, deltas[1:]):
        assert cur["seq"] == prev["seq"] + 1
        assert cur["prev_seq"] == prev["seq"]


def test_deltas_only_carry_changed_levels():
    recs = drain(SynthFeed(["TEST"], 10), 120)
    deltas = [r for r in recs if r["type"] == "delta"]
    avg_levels = sum(len(d["bids"]) + len(d["asks"]) for d in deltas) / len(deltas)
    # A full book has 20 levels; a delta is a handful of changed ones.
    assert avg_levels < 10
    # a mid move replaces levels, so a diff can hold at most 2x depth entries
    assert all(len(d["bids"]) <= 20 and len(d["asks"]) <= 20 for d in deltas)


def test_trade_prints_are_inside_the_book_and_sided():
    recs = drain(SynthFeed(["TEST"], 10), 120)
    trades = [r for r in recs if r["type"] == "trade"]
    assert len(trades) > 10
    for r in trades:
        assert r["bids"] == [] and r["asks"] == []
        t = r["trades"][0]
        assert t["side"] in ("buy", "sell")
        assert t["sz"] > 0
        assert BASE_MID - 2 < t["px"] < BASE_MID + 2
        assert r["last"] == t["px"]


def test_funding_rate_is_stamped_on_every_record():
    recs = drain(SynthFeed(["TEST"], 5), 30)
    assert all(r["funding"] == pytest.approx(0.0001) for r in recs)


def test_snapshots_repeat_to_allow_resync():
    recs = drain(SynthFeed(["TEST"], 5), 150)
    snaps = [r for r in recs if r["type"] == "snapshot"]
    assert len(snaps) >= 3
    assert recs[0]["type"] == "snapshot"


def test_depth_is_respected():
    recs = drain(SynthFeed(["TEST"], 4), 1)
    assert len(recs[0]["bids"]) == 4 and len(recs[0]["asks"]) == 4


def test_replay_rebuilds_exactly_the_feed_book(tmp_path):
    """Delta contract check: replay must land on the generator's own book."""
    feed = SynthFeed(["TEST"], 8)
    recs = drain(feed, 140)

    w = PartitionWriter(tmp_path, "synth", "TEST")
    for r in recs:
        w.write(r)
    w.seal()

    sources = build_sources(str(tmp_path / "synth" / "TEST"))
    rep = Replayer(sources, depth=8)
    for _ev in rep.events():
        pass

    book = rep.books["TEST"]
    bids, asks = book.top(8)
    expected_bids = sorted(feed._books["TEST"][0].items(), key=lambda x: -x[0])[:8]
    expected_asks = sorted(feed._books["TEST"][1].items())[:8]
    assert [(p, s) for p, s in bids] == expected_bids
    assert [(p, s) for p, s in asks] == expected_asks
    assert rep.stats.gaps == 0
    assert rep.stats.deltas > 0
