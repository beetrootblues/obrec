"""Venue message parsers, fed with captured-shape fixtures (no network)."""

from __future__ import annotations

import json

from obrec.models import TYPE_DELTA, TYPE_SNAPSHOT, TYPE_STATUS, TYPE_TRADE
from obrec.venues.binance import BinanceFeed
from obrec.venues.hyperliquid import HyperliquidFeed
from obrec.venues.okx import OkxFeed
from obrec.venues.polymarket import PolymarketFeed


# --------------------------------------------------------------------------- #
# Hyperliquid: full snapshot every message, dict levels, no sequence numbers
# --------------------------------------------------------------------------- #


def test_hyperliquid_l2book_becomes_a_snapshot():
    f = HyperliquidFeed(["BTC"], 20)
    raw = json.dumps({"channel": "l2Book", "data": {
        "coin": "BTC", "time": 1_700_000_000_000,
        "levels": [
            [{"px": "100.0", "sz": "2.0", "n": 3}, {"px": "99.0", "sz": "1.0", "n": 1}],
            [{"px": "101.0", "sz": "4.0", "n": 2}],
        ],
    }})
    recs = f._handle(raw)                     # noqa: SLF001
    assert len(recs) == 1
    r = recs[0]
    assert r.type == TYPE_SNAPSHOT
    assert r.bids == [[100.0, 2.0], [99.0, 1.0]]
    assert r.asks == [[101.0, 4.0]]
    assert r.ts_exchange_ms == 1_700_000_000_000
    assert r.seq is None                      # venue has no sequence numbers


def test_hyperliquid_trades_map_aggressor_side():
    f = HyperliquidFeed(["BTC"], 20)
    raw = json.dumps({"channel": "trades", "data": [
        {"coin": "BTC", "side": "B", "px": "100.0", "sz": "0.5", "time": 123,
         "tid": 1},
        {"coin": "BTC", "side": "A", "px": "99.5", "sz": "0.25", "time": 124,
         "tid": 2},
    ]})
    recs = f._handle(raw)                     # noqa: SLF001
    assert [r.type for r in recs] == [TYPE_TRADE, TYPE_TRADE]
    assert recs[0].trades[0]["side"] == "buy"     # B = buyer aggressor
    assert recs[1].trades[0]["side"] == "sell"


def test_hyperliquid_depth_is_capped_at_the_venue_limit():
    f = HyperliquidFeed(["BTC"], 200)
    assert f.depth == 20


def test_hyperliquid_subscription_response_is_ignored():
    f = HyperliquidFeed(["BTC"], 20)
    raw = json.dumps({"channel": "subscriptionResponse",
                      "data": {"method": "subscribe"}})
    assert f._handle(raw) == []               # noqa: SLF001


# --------------------------------------------------------------------------- #
# OKX: snapshot + update with seqId / prevSeqId
# --------------------------------------------------------------------------- #


def test_okx_snapshot_and_update():
    f = OkxFeed(["BTC-USDT"], 50)
    snap = json.dumps({
        "arg": {"channel": "books", "instId": "BTC-USDT"},
        "action": "snapshot",
        "data": [{"asks": [["101.0", "2.0", "0", "1"]],
                  "bids": [["100.0", "1.0", "0", "2"]],
                  "ts": "1700000000000", "seqId": 100, "prevSeqId": -1}],
    })
    recs = f._handle(snap)                    # noqa: SLF001
    assert recs[0].type == TYPE_SNAPSHOT
    assert recs[0].seq == 100
    assert recs[0].prev_seq is None           # -1 means "no previous"
    assert recs[0].bids == [[100.0, 1.0]]

    upd = json.dumps({
        "arg": {"channel": "books", "instId": "BTC-USDT"},
        "action": "update",
        "data": [{"asks": [], "bids": [["100.0", "0", "0", "0"],
                                       ["99.5", "3.0", "0", "1"]],
                  "ts": "1700000000100", "seqId": 105, "prevSeqId": 100}],
    })
    recs = f._handle(upd)                     # noqa: SLF001
    assert recs[0].type == TYPE_DELTA
    assert recs[0].seq == 105 and recs[0].prev_seq == 100
    assert recs[0].bids == [[100.0, 0.0], [99.5, 3.0]]


def test_okx_pong_is_not_json():
    f = OkxFeed(["BTC-USDT"], 50)
    assert f._handle("pong") == []            # noqa: SLF001
    assert f._handle("not json") == []        # noqa: SLF001


def test_okx_trades_side():
    f = OkxFeed(["BTC-USDT"], 50)
    raw = json.dumps({
        "arg": {"channel": "trades", "instId": "BTC-USDT"},
        "data": [{"px": "100.0", "sz": "1.5", "side": "sell", "ts": "1700000000000"}],
    })
    recs = f._handle(raw)                     # noqa: SLF001
    assert recs[0].type == TYPE_TRADE
    assert recs[0].trades[0]["side"] == "sell"


# --------------------------------------------------------------------------- #
# Polymarket: book / price_change / last_trade_price
# --------------------------------------------------------------------------- #


def test_polymarket_book_snapshot_sorts_levels():
    tok = "1" * 77
    f = PolymarketFeed([tok], 50)
    # Polymarket sends bids ascending (worst first); they must come out best-first
    raw = json.dumps([{
        "event_type": "book", "asset_id": tok, "market": "0xabc",
        "bids": [{"price": "0.01", "size": "5"}, {"price": "0.40", "size": "100"}],
        "asks": [{"price": "0.42", "size": "100"}],
        "timestamp": "1700000000000",
    }])
    recs = f._handle(raw)                     # noqa: SLF001
    assert len(recs) == 1
    assert recs[0].type == TYPE_SNAPSHOT
    assert recs[0].bids == [[0.40, 100.0], [0.01, 5.0]]
    assert recs[0].asks == [[0.42, 100.0]]


def test_polymarket_price_change_is_split_per_asset():
    tok_a = "1" * 77
    tok_b = "2" * 77
    f = PolymarketFeed([tok_a, tok_b], 50)
    raw = json.dumps({
        "event_type": "price_change", "market": "0xabc",
        "timestamp": "1700000000100",
        "price_changes": [
            {"asset_id": tok_a, "price": "0.41", "size": "0", "side": "BUY"},
            {"asset_id": tok_a, "price": "0.405", "size": "50", "side": "BUY"},
            {"asset_id": tok_b, "price": "0.59", "size": "70", "side": "SELL"},
        ],
    })
    recs = f._handle(raw)                     # noqa: SLF001
    by_sym = {r.symbol: r for r in recs}
    assert set(by_sym) == {tok_a, tok_b}
    assert by_sym[tok_a].type == TYPE_DELTA
    assert by_sym[tok_a].bids == [[0.41, 0.0], [0.405, 50.0]]   # 0 size = remove
    assert by_sym[tok_b].asks == [[0.59, 70.0]]
    assert by_sym[tok_a].seq is None          # Polymarket has no sequence ids


def test_polymarket_last_trade_price_and_tick_change():
    tok = "1" * 77
    f = PolymarketFeed([tok], 50)
    ltp = json.dumps([{"event_type": "last_trade_price", "asset_id": tok,
                       "price": "0.405", "size": "12", "side": "BUY",
                       "timestamp": "1700000000200"}])
    recs = f._handle(ltp)                     # noqa: SLF001
    assert recs[0].type == TYPE_TRADE
    assert recs[0].trades[0]["side"] == "buy"
    assert recs[0].last == 0.405

    tick = json.dumps([{"event_type": "tick_size_change", "asset_id": tok,
                        "old_tick_size": "0.01", "new_tick_size": "0.001",
                        "timestamp": "1700000000300"}])
    recs = f._handle(tick)                    # noqa: SLF001
    assert recs[0].type == TYPE_STATUS
    assert "0.001" in recs[0].note


def test_polymarket_handles_a_bare_object_not_a_list():
    tok = "1" * 77
    f = PolymarketFeed([tok], 50)
    raw = json.dumps({"event_type": "book", "asset_id": tok,
                      "bids": [{"price": "0.4", "size": "1"}], "asks": []})
    recs = f._handle(raw)                     # noqa: SLF001
    assert len(recs) == 1 and recs[0].type == TYPE_SNAPSHOT


# --------------------------------------------------------------------------- #
# Binance: symbol normalisation and stream URL (the diff seam is exercised
# live in the smoke test because it needs a REST snapshot + socket together)
# --------------------------------------------------------------------------- #


def test_binance_normalises_symbol_and_builds_stream_url():
    f = BinanceFeed(["btc/usdt"], 50)
    assert f.symbol == "BTCUSDT"
    assert f.market == "btcusdt"
    url = f._ws_url()                          # noqa: SLF001
    assert "btcusdt@depth@100ms" in url
    assert "btcusdt@trade" in url
    assert "data-stream.binance.vision" in url


def test_binance_trade_side_uses_is_buyer_maker():
    f = BinanceFeed(["BTCUSDT"], 50)
    raw = json.dumps({"stream": "btcusdt@trade",
                      "data": {"e": "trade", "T": 1700000000000,
                               "p": "100.0", "q": "1.0", "m": True}})
    recs = __import__("asyncio").run(f._handle(raw, None, None))  # noqa: SLF001
    assert recs[0].trades[0]["side"] == "sell"     # maker was the buyer
