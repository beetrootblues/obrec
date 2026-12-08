"""Analysis on a synthetic Polymarket pair: spread, depth, complete-set check."""

from __future__ import annotations

import pytest

from obrec.analyse import analyse, render

from .helpers import make_complete_set_recording


def test_complete_set_check_on_a_synthetic_pair(tmp_path):
    root = make_complete_set_recording(tmp_path)
    a = analyse(str(root), top_levels=5, poly_rate=0.0)

    assert a.venue == "polymarket"
    cs = a.complete_set
    assert cs is not None
    assert cs.mean_sum_bids() == pytest.approx(0.98, abs=1e-9)
    assert cs.mean_sum_asks() == pytest.approx(1.02, abs=1e-9)
    assert cs.sum_bids_min == pytest.approx(0.98)
    assert cs.sum_asks_min == pytest.approx(1.02)
    # the gross passive edge is 2 cents and makers pay no fee
    assert 1.0 - cs.mean_sum_bids() == pytest.approx(0.02)
    assert cs.fee_cost_per_set == pytest.approx(0.0)


def test_fee_accounting_changes_the_complete_set_verdict(tmp_path):
    root = make_complete_set_recording(tmp_path)
    a = analyse(str(root), poly_rate=0.05)
    cs = a.complete_set
    # maker fees stay zero even on a fee-enabled market
    assert cs.fee_cost_per_set == pytest.approx(0.0)
    # but crossing costs a taker fee on both legs: ~0.05*0.4*0.6 + 0.05*0.58*0.42
    expected = 0.05 * 0.42 * 0.58 + 0.05 * 0.60 * 0.40
    assert cs.taker_fee_per_set == pytest.approx(expected, rel=1e-6)


def test_spread_and_depth_are_measured_per_symbol(tmp_path):
    root = make_complete_set_recording(tmp_path)
    # the synthetic book has a 2c spread on a 41c mid (~490 bps), so a 500 bps
    # band is the smallest one that captures both sides
    a = analyse(str(root), bands=(5.0, 500.0))
    for sym in a.symbols:
        s = a.per_symbol[sym]
        assert s.two_sided_samples > 0
        assert s.spread_min == pytest.approx(0.02)
        assert s.spread_bps() == pytest.approx(0.02 / s.mid_last * 1e4, rel=1e-6)
        # nothing sits within 5 bps of the mid when the spread is ~490 bps
        assert s.band_size_sum[5.0] / s.band_ms == pytest.approx(0.0)
        # both sides hold 100 shares within 500 bps
        assert s.band_size_sum[500.0] / s.band_ms == pytest.approx(200.0)


def test_trade_flow_is_attributed(tmp_path):
    root = make_complete_set_recording(tmp_path)
    a = analyse(str(root))
    total_sells = sum(s.sell_volume for s in a.per_symbol.values())
    assert total_sells == pytest.approx(300.0)     # 150 on each leg
    assert all(s.trades == 1 for s in a.per_symbol.values())


def test_render_does_not_crash_and_mentions_the_edge(tmp_path):
    root = make_complete_set_recording(tmp_path)
    text = render(analyse(str(root)))
    assert "COMPLETE-SET CHECK" in text
    assert "sum of best bids" in text
    assert "0.98" in text
