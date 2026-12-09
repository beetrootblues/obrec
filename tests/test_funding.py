"""Funding accrual: sign conventions, boundaries, and the off switch."""

from __future__ import annotations

import pytest

from obrec.backtest import Portfolio, run_backtest

from .helpers import T0, rec, write_meta, write_partition


def test_long_pays_a_positive_rate():
    p = Portfolio()
    p.apply_funding(0.10)
    assert p.cash == pytest.approx(-0.10)
    assert p.funding_paid == pytest.approx(0.10)


def test_short_receives_a_positive_rate():
    p = Portfolio()
    p.apply_funding(-0.10)          # a short position's cost is negative
    assert p.cash == pytest.approx(0.10)
    assert p.funding_paid == pytest.approx(-0.10)


def _funding_recording(tmp_path):
    sym = "BTC"
    recs = [
        rec("snapshot", T0, venue="hyperliquid", symbol=sym,
            bids=[[99.0, 1.0]], asks=[[101.0, 1.0]], funding=0.001),
        # a 2.0 sell print: 1.0 clears the queue ahead, 1.0 fills our bid
        rec("trade", T0 + 1_000, venue="hyperliquid", symbol=sym, last=99.0,
            funding=0.001,
            trades=[{"ts": T0 + 1_000, "px": 99.0, "sz": 2.0, "side": "sell"}]),
        rec("snapshot", T0 + 5_000, venue="hyperliquid", symbol=sym,
            bids=[[99.0, 1.0]], asks=[[101.0, 1.0]], funding=0.001),
        rec("snapshot", T0 + 10_000, venue="hyperliquid", symbol=sym,
            bids=[[99.0, 1.0]], asks=[[101.0, 1.0]], funding=0.001),
    ]
    sdir = write_partition(tmp_path, "hyperliquid", sym, recs)
    write_meta(sdir, venue="hyperliquid", symbol=sym)
    return sdir


def test_funding_is_not_charged_by_default(tmp_path):
    path = _funding_recording(tmp_path)
    r = run_backtest(str(path), strategy_name="passive-mm", params={"size": 1.0})
    assert r.funding_paid == 0.0
    assert r.funding_events == 0
    assert r.funding_interval_s == 0.0


def test_funding_accrues_on_open_positions(tmp_path):
    path = _funding_recording(tmp_path)
    r = run_backtest(str(path), strategy_name="passive-mm", params={"size": 1.0},
                     funding_interval_s=5.0)
    assert any(f.side == "buy" for f in r.fills), "fixture should fill the bid"
    # long 1 @ mid 100, rate 0.001 per period -> 0.10 per period crossed
    assert r.funding_events >= 1
    assert r.funding_paid > 0.05
    assert r.funding_paid < 0.5
    # funding is inside cash, so the realisable mark must include it
    assert r.portfolio.cash + sum(m.realisable for m in r.marks) == pytest.approx(
        r.equity_realisable)


def test_zero_rate_charges_nothing(tmp_path):
    sym = "BTC"
    recs = [
        rec("snapshot", T0, venue="hyperliquid", symbol=sym,
            bids=[[99.0, 1.0]], asks=[[101.0, 1.0]], funding=0.0),
        rec("trade", T0 + 1_000, venue="hyperliquid", symbol=sym, last=99.0,
            funding=0.0,
            trades=[{"ts": T0 + 1_000, "px": 99.0, "sz": 2.0, "side": "sell"}]),
        rec("snapshot", T0 + 5_000, venue="hyperliquid", symbol=sym,
            bids=[[99.0, 1.0]], asks=[[101.0, 1.0]], funding=0.0),
    ]
    sdir = write_partition(tmp_path, "hyperliquid", sym, recs)
    write_meta(sdir, venue="hyperliquid", symbol=sym)
    r = run_backtest(str(sdir), strategy_name="passive-mm", params={"size": 1.0},
                     funding_interval_s=5.0)
    assert r.funding_paid == pytest.approx(0.0)
