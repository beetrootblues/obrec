"""Fee schedules, especially the Polymarket price-shaped taker fee."""

from __future__ import annotations

import pytest

from obrec.fees import VENUE_FEES, FeeSchedule


def test_polymarket_makers_are_never_charged():
    f = FeeSchedule.for_venue("polymarket", poly_rate=0.05)
    assert f.maker_fee(0.5, 1_000.0) == 0.0
    assert f.maker_fee(0.03, 1_000.0) == 0.0


def test_polymarket_taker_fee_formula():
    # fee = shares * rate * p * (1 - p)
    f = FeeSchedule.for_venue("polymarket", poly_rate=0.04)
    assert f.taker_fee(0.50, 100.0) == pytest.approx(100.0 * 0.04 * 0.5 * 0.5)
    assert f.taker_fee(0.10, 100.0) == pytest.approx(100.0 * 0.04 * 0.1 * 0.9)
    assert f.taker_fee(0.90, 100.0) == pytest.approx(100.0 * 0.04 * 0.9 * 0.1)


def test_polymarket_fee_curve_peaks_at_fifty_cents():
    f = FeeSchedule.for_venue("polymarket", poly_rate=0.05)
    assert f.taker_fee(0.5, 1.0) > f.taker_fee(0.01, 1.0)
    assert f.taker_fee(0.5, 1.0) > f.taker_fee(0.99, 1.0)
    assert f.taker_fee(0.30, 1.0) == pytest.approx(f.taker_fee(0.70, 1.0))


def test_polymarket_fee_free_market_costs_nothing():
    f = FeeSchedule.for_venue("polymarket", poly_rate=0.0)
    assert f.taker_fee(0.5, 1_000.0) == 0.0


def test_bps_venues():
    b = FeeSchedule.for_venue("binance")
    assert b.maker_bps == VENUE_FEES["binance"]["maker_bps"]
    assert b.taker_fee(100.0, 1.0) == pytest.approx(100.0 * 10 / 10_000)
    h = FeeSchedule.for_venue("hyperliquid")
    assert h.taker_fee(50_000.0, 0.1) == pytest.approx(50_000.0 * 0.1 * 4.5 / 10_000)


def test_overrides_win():
    f = FeeSchedule.for_venue("binance", maker_bps=0.0, taker_bps=2.0)
    assert f.maker_fee(100.0, 1.0) == 0.0
    assert f.taker_fee(100.0, 1.0) == pytest.approx(0.02)
    assert "2" in f.describe()


def test_describe_is_explicit():
    assert "maker 0" in FeeSchedule.for_venue("polymarket", poly_rate=0.04).describe()
