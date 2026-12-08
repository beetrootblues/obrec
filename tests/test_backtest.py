"""End-to-end backtests of synthetic recordings.

The point of these tests is the headline claim of the tool: a one-sided
position marked to mid shows a profit that does not exist if you value it at
the bid you would actually have to sell into.
"""

from __future__ import annotations

import pytest

from obrec.backtest import run_backtest
from obrec.storage import PartitionWriter

from .helpers import T0, make_complete_set_recording, rec


def test_complete_set_both_legs_merge_into_one_dollar(tmp_path):
    root = make_complete_set_recording(tmp_path)
    r = run_backtest(
        str(root),
        strategy_name="complete-set",
        params={"size": 50.0, "edge_floor": 0.001},
    )
    assert r.venue == "polymarket"
    assert len(r.fills) == 2, "one fill per leg"
    assert all(f.is_maker for f in r.fills)
    assert r.strategy_notes["sets_merged"] == pytest.approx(50.0)

    # 50 sets at 0.40 + 0.58 redeem for 50 * $1.00
    assert r.portfolio.cash == pytest.approx(1.0)
    assert r.portfolio.realised == pytest.approx(1.0)
    assert r.portfolio.fees_paid == 0.0        # Polymarket makers pay nothing
    assert r.equity_realisable == pytest.approx(1.0)
    assert r.equity_mid == pytest.approx(1.0)
    assert not r.marks, "a merged set leaves no open position"


def test_one_sided_fill_mid_mark_is_a_lie(tmp_path):
    root = make_complete_set_recording(tmp_path, fill_both=False)
    r = run_backtest(
        str(root),
        strategy_name="complete-set",
        params={"size": 50.0, "edge_floor": 0.001},
    )
    assert len(r.fills) == 1
    assert r.strategy_notes["sets_merged"] == pytest.approx(0.0)

    assert len(r.marks) == 1
    m = r.marks[0]
    assert m.qty == pytest.approx(50.0)
    assert m.bid == pytest.approx(0.40)
    assert m.mid == pytest.approx(0.41)

    # cash = -50 * 0.40 = -20 ; realisable = 50 * bid 0.40 = 20  -> flat
    assert r.equity_realisable == pytest.approx(0.0)
    # at mid 0.41 the same position "earns" +0.50 out of nowhere
    assert r.equity_mid == pytest.approx(0.5)
    assert r.equity_mid - r.equity_realisable == pytest.approx(0.5)


def test_no_fill_when_queue_is_never_consumed(tmp_path):
    yes, no = "1" * 77, "2" * 77
    w = PartitionWriter(tmp_path, "polymarket", yes)
    w.write(rec("snapshot", T0, venue="polymarket", symbol=yes,
                bids=[[0.40, 1000.0]], asks=[[0.42, 100.0]], outcome="Yes"))
    # 10 shares print at our price while 1000 sit ahead of us in the queue
    w.write(rec("trade", T0 + 100, venue="polymarket", symbol=yes, last=0.40,
                trades=[{"ts": T0 + 100, "px": 0.40, "sz": 10.0, "side": "sell"}]))
    w.write(rec("snapshot", T0 + 900, venue="polymarket", symbol=yes,
                bids=[[0.40, 990.0]], asks=[[0.42, 100.0]], outcome="Yes"))
    w.seal()

    w2 = PartitionWriter(tmp_path, "polymarket", no)
    for ts in (T0, T0 + 900):
        w2.write(rec("snapshot", ts, venue="polymarket", symbol=no,
                     bids=[[0.59, 100.0]], asks=[[0.61, 100.0]], outcome="No"))
    w2.seal()

    r = run_backtest(str(tmp_path), strategy_name="complete-set",
                     params={"size": 10.0, "edge_floor": 0.0})
    assert r.fills == []
    assert r.diagnostics["orders_filled"] == 0
    assert r.diagnostics["naive_touch_fill_orders"] >= 1
    assert r.equity_realisable == pytest.approx(0.0)
    assert r.equity_mid == pytest.approx(0.0)


def test_no_quotes_when_there_is_no_edge(tmp_path):
    yes, no = "3" * 77, "4" * 77
    for sym, other in ((yes, no), (no, yes)):
        w = PartitionWriter(tmp_path, "polymarket", sym)
        for i in range(3):
            w.write(rec("snapshot", T0 + i * 500, venue="polymarket", symbol=sym,
                        bids=[[0.50, 100.0]], asks=[[0.52, 100.0]],
                        outcome="Yes", pair_token=other))
        w.seal()

    r = run_backtest(str(tmp_path), strategy_name="complete-set",
                     params={"size": 10.0, "edge_floor": 0.002})
    assert r.diagnostics["orders_placed"] == 0
    assert r.strategy_notes["book_events_quoted"] == 0


def test_markouts_reported_and_unresolved_flagged(tmp_path):
    root = make_complete_set_recording(tmp_path)
    r = run_backtest(str(root), strategy_name="complete-set",
                     params={"size": 50.0, "edge_floor": 0.001})
    # the recording is ~5s long, so 1s resolves but 10s and 60s cannot
    assert r.markouts[1.0].n == 2
    assert r.markouts[10.0].n == 0
    assert r.unresolved_markouts == 2


def test_passive_mm_on_a_single_symbol_charges_fees(tmp_path):
    sym = "BTCUSDT"
    w = PartitionWriter(tmp_path, "binance", sym)
    for i in range(4):
        w.write(rec("snapshot", T0 + i * 250, venue="binance", symbol=sym,
                    bids=[[100.0, 1.0]], asks=[[100.5, 1.0]]))
    w.write(rec("trade", T0 + 1200, venue="binance", symbol=sym, last=100.0,
                trades=[{"ts": T0 + 1200, "px": 100.0, "sz": 5.0, "side": "sell"}]))
    for i in range(4):
        w.write(rec("snapshot", T0 + 1500 + i * 250, venue="binance", symbol=sym,
                    bids=[[100.0, 1.0]], asks=[[100.5, 1.0]]))
    w.seal()

    r = run_backtest(str(tmp_path), strategy_name="passive-mm", venue="binance",
                     params={"size": 1.0, "max_inventory": 10.0})
    assert r.venue == "binance"
    assert len(r.fills) >= 1
    assert r.portfolio.fees_paid > 0
    # bought at 100 with the bid still at 100: no realisable profit after fees
    assert r.equity_realisable <= 1e-9
    assert r.equity_mid > r.equity_realisable
