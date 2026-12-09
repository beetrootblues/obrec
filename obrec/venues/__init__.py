"""Venue registry and feed construction."""

from __future__ import annotations

from .base import Feed
from .binance import BinanceFeed
from .hyperliquid import HyperliquidFeed
from .okx import OkxFeed
from .polymarket import PolymarketFeed, resolve_market
from .synth import SynthFeed

FEEDS: dict[str, type[Feed]] = {
    "hyperliquid": HyperliquidFeed,
    "binance": BinanceFeed,
    "okx": OkxFeed,
    "polymarket": PolymarketFeed,
    "synth": SynthFeed,
}

#: One-line description used by ``obrec venues`` and the README generator.
VENUE_INFO = {
    "hyperliquid": {
        "transport": "websocket l2Book (full snapshot each message) + trades",
        "sequence": "none (venue sends full books; gaps cannot be detected)",
        "depth": "20 levels per side (venue cap)",
        "trade_prints": "yes",
        "funding": "yes (perp, REST polled every 60s)",
        "endpoint": "wss://api.hyperliquid.xyz/ws",
    },
    "binance": {
        "transport": "websocket diff depth @100ms seamed to REST snapshot + trade stream",
        "sequence": "U / u update ids (hard continuity)",
        "depth": "up to 1000 levels (REST limit)",
        "trade_prints": "yes",
        "funding": "no (spot)",
        "endpoint": "wss://data-stream.binance.vision + data-api.binance.vision",
    },
    "okx": {
        "transport": "websocket books (400-level snapshot + updates) + trades",
        "sequence": "seqId / prevSeqId (hard continuity)",
        "depth": "400 levels",
        "trade_prints": "yes",
        "funding": "yes for -SWAP instruments",
        "endpoint": "wss://ws.okx.com:443/ws/v5/public",
    },
    "polymarket": {
        "transport": "websocket market channel (book snapshot + price_change) + last_trade_price",
        "sequence": "none (hashes only; deltas are unverifiable)",
        "depth": "full book",
        "trade_prints": "yes (last_trade_price; sparse)",
        "funding": "no",
        "endpoint": "wss://ws-subscriptions-clob.polymarket.com/ws/market",
    },
    "synth": {
        "transport": "locally generated book (no socket, no network)",
        "sequence": "monotonic seq / prev_seq (hard continuity, by construction)",
        "depth": "whatever --depth asks for",
        "trade_prints": "yes (generated at the touch)",
        "funding": "yes (fixed synthetic rate)",
        "endpoint": "none - deterministic fixture feed for tests and demos",
    },
}


async def build_feed(
    venue: str,
    symbol: str,
    depth: int = 50,
    *,
    mode: str = "ws",
    trades: bool = True,
    poll_interval: float = 1.0,
) -> Feed:
    venue = venue.lower()
    if venue not in FEEDS:
        raise SystemExit(f"unknown venue {venue!r}; choose from {', '.join(sorted(FEEDS))}")

    symbols = [symbol]
    meta: dict = {}

    if venue == "polymarket":
        resolved = await resolve_market(symbol)
        toks = [t["token_id"] for t in resolved["tokens"]]
        outcomes = {t["token_id"]: t["outcome"] for t in resolved["tokens"]}
        pairs: dict[str, str] = {}
        if len(toks) == 2:
            pairs = {toks[0]: toks[1], toks[1]: toks[0]}
        meta = {
            "market": resolved.get("condition_id"),
            "slug": resolved.get("slug"),
            "question": resolved.get("question"),
            "outcomes": outcomes,
            "pairs": pairs,
            "fees": resolved.get("fees") or {},
            "tick_size": resolved.get("tick_size"),
            "neg_risk": resolved.get("neg_risk"),
        }
        symbols = toks

    feed = FEEDS[venue](symbols, depth, trades=trades, poll_interval=poll_interval, meta=meta)
    feed.mode = mode
    return feed
