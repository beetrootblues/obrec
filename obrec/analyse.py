"""Descriptive analysis of a recording: spread, depth, imbalance, trade flow,
and the Polymarket complete-set check.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .book import OrderBook
from .fees import FeeSchedule
from .replay import Event, Replayer, build_sources, display_name, read_meta

DEFAULT_BANDS = (5.0, 10.0, 25.0, 50.0, 100.0)
#: Ignore inter-event gaps longer than this when integrating time-weighted stats.
MAX_DT_MS = 5_000


@dataclass
class SymbolAnalysis:
    symbol: str
    outcome: str | None = None
    samples: int = 0
    two_sided_samples: int = 0
    crossed: int = 0
    first_ts_ms: int | None = None
    last_ts_ms: int | None = None
    tick: float | None = None

    # spread / mid, time weighted
    spread_sum_ms: float = 0.0
    spread_bps_sum_ms: float = 0.0
    mid_sum_ms: float = 0.0
    tw_ms: float = 0.0
    spread_min: float | None = None
    spread_max: float | None = None
    mid_first: float | None = None
    mid_last: float | None = None

    imbalance_sum_ms: float = 0.0
    micro_sum_ms: float = 0.0
    band_size_sum: dict[float, float] = field(default_factory=dict)
    band_ms: float = 0.0

    # trade flow
    trades: int = 0
    trade_volume: float = 0.0
    trade_notional: float = 0.0
    buy_volume: float = 0.0
    sell_volume: float = 0.0
    unknown_volume: float = 0.0
    effective_spread_bps_sum: float = 0.0
    effective_spread_n: int = 0
    prints_through_bid: int = 0
    prints_through_ask: int = 0

    def spread_bps(self) -> float | None:
        return self.spread_bps_sum_ms / self.tw_ms if self.tw_ms > 0 else None


@dataclass
class CompleteSet:
    yes_symbol: str
    no_symbol: str
    samples: int = 0
    tw_ms: float = 0.0
    sum_bids_sum_ms: float = 0.0
    sum_asks_sum_ms: float = 0.0
    sum_bids_min: float | None = None
    sum_bids_max: float | None = None
    sum_asks_min: float | None = None
    sum_asks_max: float | None = None
    time_bids_below_1_ms: float = 0.0
    time_room_for_tick_ms: float = 0.0
    fee_cost_per_set: float = 0.0
    tick: float | None = None
    taker_fee_per_set: float = 0.0

    def mean_sum_bids(self) -> float | None:
        return self.sum_bids_sum_ms / self.tw_ms if self.tw_ms > 0 else None

    def mean_sum_asks(self) -> float | None:
        return self.sum_asks_sum_ms / self.tw_ms if self.tw_ms > 0 else None


@dataclass
class AnalysisResult:
    venue: str
    symbols: list[str]
    meta: dict
    per_symbol: dict[str, SymbolAnalysis]
    complete_set: CompleteSet | None
    replayer_stats: dict
    tick_sizes: dict[str, float | None]

    def to_dict(self) -> dict:
        return {
            "venue": self.venue,
            "symbols": self.symbols,
            "meta": {k: v for k, v in self.meta.items() if k in
                     ("slug", "question", "condition_id", "tick_size", "fees", "mode")},
            "per_symbol": {s: _sym_dict(a) for s, a in self.per_symbol.items()},
            "complete_set": _cs_dict(self.complete_set) if self.complete_set else None,
            "replay": self.replayer_stats,
        }


def _sym_dict(a: SymbolAnalysis) -> dict:
    return {
        "outcome": a.outcome,
        "first_ts_ms": a.first_ts_ms,
        "last_ts_ms": a.last_ts_ms,
        "samples": a.samples,
        "two_sided_pct": 100.0 * a.two_sided_samples / max(1, a.samples),
        "crossed_books": a.crossed,
        "tick": a.tick,
        "spread_tw": a.spread_sum_ms / a.tw_ms if a.tw_ms else None,
        "spread_bps_tw": a.spread_bps(),
        "spread_min": a.spread_min,
        "spread_max": a.spread_max,
        "mid_first": a.mid_first,
        "mid_last": a.mid_last,
        "mid_change_pct": (
            (a.mid_last - a.mid_first) / a.mid_first * 100.0
            if a.mid_first and a.mid_last else None
        ),
        "imbalance_tw": a.imbalance_sum_ms / a.tw_ms if a.tw_ms else None,
        "microprice_tw": a.micro_sum_ms / a.tw_ms if a.tw_ms else None,
        "depth": {
            f"{b:g}bps": a.band_size_sum.get(b, 0.0) / a.band_ms if a.band_ms else None
            for b in sorted(a.band_size_sum)
        },
        "trades": a.trades,
        "trade_volume": a.trade_volume,
        "trade_notional": a.trade_notional,
        "buy_volume": a.buy_volume,
        "sell_volume": a.sell_volume,
        "unknown_volume": a.unknown_volume,
        "effective_spread_bps": (
            a.effective_spread_bps_sum / a.effective_spread_n if a.effective_spread_n else None
        ),
        "prints_through_bid": a.prints_through_bid,
        "prints_through_ask": a.prints_through_ask,
    }


def _cs_dict(cs: CompleteSet) -> dict:
    return {
        "yes_symbol": cs.yes_symbol,
        "no_symbol": cs.no_symbol,
        "samples": cs.samples,
        "mean_sum_best_bids": cs.mean_sum_bids(),
        "mean_sum_best_asks": cs.mean_sum_asks(),
        "sum_bids_min": cs.sum_bids_min,
        "sum_bids_max": cs.sum_bids_max,
        "sum_asks_min": cs.sum_asks_min,
        "sum_asks_max": cs.sum_asks_max,
        "time_bids_below_1_pct": 100.0 * cs.time_bids_below_1_ms / cs.tw_ms if cs.tw_ms else None,
        "time_room_for_tick_pct": 100.0 * cs.time_room_for_tick_ms / cs.tw_ms if cs.tw_ms else None,
        "fee_cost_per_set": cs.fee_cost_per_set,
        "taker_fee_per_set": cs.taker_fee_per_set,
        "tick": cs.tick,
    }


# --------------------------------------------------------------------------- #
# main pass
# --------------------------------------------------------------------------- #


def analyse(
    path: str,
    *,
    depth: int = 50,
    bands: tuple[float, ...] = DEFAULT_BANDS,
    venue: str | None = None,
    maker_bps: float | None = None,
    taker_bps: float | None = None,
    poly_rate: float | None = None,
    top_levels: int = 5,
) -> AnalysisResult:
    sources = build_sources(path)
    if not sources:
        raise SystemExit(f"no records found under {path!r}")

    meta = read_meta(path)
    venue = venue or meta.get("venue") or (
        "polymarket" if any(s.isdigit() and len(s) > 40 for s in sources) else "binance"
    )
    fees = FeeSchedule.for_venue(
        venue, maker_bps=maker_bps, taker_bps=taker_bps, poly_rate=poly_rate
    )

    replayer = Replayer(sources, depth=depth)
    per: dict[str, SymbolAnalysis] = {
        s: SymbolAnalysis(symbol=s, tick=None) for s in sources
    }
    outcomes = meta.get("outcomes") or {}
    for s, a in per.items():
        a.outcome = outcomes.get(s)

    pairs = _pair_up(sources, meta)
    cs: CompleteSet | None = None
    if pairs:
        yes_sym, no_sym = pairs
        tick = meta.get("tick_size") or 0.001
        cs = CompleteSet(
            yes_symbol=yes_sym, no_symbol=no_sym, tick=float(tick) if tick else None,
        )
        a0 = per[yes_sym]
        b0 = per[no_sym]
        if a0.outcome and b0.outcome:
            # Make sure the YES leg is first regardless of subscription order.
            if str(a0.outcome).lower().startswith("no"):
                cs = CompleteSet(yes_symbol=no_sym, no_symbol=yes_sym,
                                 tick=cs.tick)

    last_ts: dict[str, int] = {}
    last_mid: dict[str, float] = {}
    cs_last_ts: int | None = None
    cs_fee_sum_ms = 0.0
    cs_taker_fee_sum_ms = 0.0

    for ev in replayer.events():
        if ev.kind == "gap":
            continue
        sym = ev.symbol
        a = per.get(sym)
        if a is None:
            continue

        if ev.kind == "trade":
            t = ev.trade
            a.trades += 1
            a.trade_volume += t.size
            a.trade_notional += t.price * t.size
            if t.aggressor == "buy":
                a.buy_volume += t.size
            elif t.aggressor == "sell":
                a.sell_volume += t.size
            else:
                a.unknown_volume += t.size
            mid = last_mid.get(sym)
            if mid:
                a.effective_spread_bps_sum += 2.0 * abs(t.price - mid) / mid * 1e4
                a.effective_spread_n += 1
                if t.price < mid:
                    a.prints_through_bid += 1
                elif t.price > mid:
                    a.prints_through_ask += 1
            last_ts[sym] = t.ts_ms
            continue

        # book event
        book = ev.book
        if a.first_ts_ms is None:
            a.first_ts_ms = ev.ts_ms
        a.last_ts_ms = ev.ts_ms
        a.samples += 1

        dt = ev.ts_ms - last_ts.get(sym, ev.ts_ms)
        if dt < 0 or dt > MAX_DT_MS:
            dt = 0
        last_ts[sym] = ev.ts_ms

        bb, ba, mid = book.best_bid, book.best_ask, book.mid
        if bb is None or ba is None:
            continue
        a.two_sided_samples += 1
        if bb >= ba:
            a.crossed += 1

        if a.tick is None:
            a.tick = replayer.ticks.get(sym)
        a.mid_first = a.mid_first if a.mid_first is not None else mid
        a.mid_last = mid
        last_mid[sym] = mid

        spread = ba - bb
        a.spread_min = spread if a.spread_min is None else min(a.spread_min, spread)
        a.spread_max = spread if a.spread_max is None else max(a.spread_max, spread)
        a.spread_sum_ms += spread * dt
        a.spread_bps_sum_ms += (spread / mid * 1e4 if mid else 0.0) * dt
        a.mid_sum_ms += mid * dt
        a.tw_ms += dt

        bids, asks = book.top(top_levels)
        bsz = sum(s for _, s in bids)
        asz = sum(s for _, s in asks)
        if bsz + asz > 0:
            a.imbalance_sum_ms += (bsz - asz) / (bsz + asz) * dt
        if bsz + asz > 0:
            micro = (bb * asz + ba * bsz) / (bsz + asz)
            a.micro_sum_ms += micro * dt

        for band in bands:
            size_b, _ = book.depth_within_bps("buy", band)
            size_a, _ = book.depth_within_bps("sell", band)
            a.band_size_sum[band] = a.band_size_sum.get(band, 0.0) + (size_b + size_a) * dt
        a.band_ms += dt

        if cs is not None:
            dt_cs = 0 if cs_last_ts is None else max(0, min(ev.ts_ms - cs_last_ts, MAX_DT_MS))
            cs_last_ts = ev.ts_ms
            by = replayer.books[cs.yes_symbol]
            bn = replayer.books[cs.no_symbol]
            if (by.best_bid is not None and by.best_ask is not None
                    and bn.best_bid is not None and bn.best_ask is not None):
                sum_bids = by.best_bid + bn.best_bid
                sum_asks = by.best_ask + bn.best_ask
                cs.samples += 1
                cs.tw_ms += dt_cs
                cs.sum_bids_sum_ms += sum_bids * dt_cs
                cs.sum_asks_sum_ms += sum_asks * dt_cs
                cs.sum_bids_min = (sum_bids if cs.sum_bids_min is None
                                   else min(cs.sum_bids_min, sum_bids))
                cs.sum_bids_max = (sum_bids if cs.sum_bids_max is None
                                   else max(cs.sum_bids_max, sum_bids))
                cs.sum_asks_min = (sum_asks if cs.sum_asks_min is None
                                   else min(cs.sum_asks_min, sum_asks))
                cs.sum_asks_max = (sum_asks if cs.sum_asks_max is None
                                   else max(cs.sum_asks_max, sum_asks))
                if sum_bids < 1.0:
                    cs.time_bids_below_1_ms += dt_cs

                maker_fee = (fees.maker_fee(by.best_bid, 1.0)
                             + fees.maker_fee(bn.best_bid, 1.0))
                cs_fee_sum_ms += maker_fee * dt_cs
                cs_taker_fee_sum_ms += (fees.taker_fee(by.best_ask, 1.0)
                                        + fees.taker_fee(bn.best_ask, 1.0)) * dt_cs

                tick = cs.tick or 0.001
                improved_both = (by.best_bid + tick < by.best_ask
                                 and bn.best_bid + tick < bn.best_ask)
                if improved_both and 1.0 - (sum_bids + 2 * tick) - maker_fee > 0:
                    cs.time_room_for_tick_ms += dt_cs

    if cs is not None:
        if cs.tw_ms > 0:
            cs.fee_cost_per_set = cs_fee_sum_ms / cs.tw_ms
            cs.taker_fee_per_set = cs_taker_fee_sum_ms / cs.tw_ms
        if cs.sum_bids_min is None:
            cs = None

    return AnalysisResult(
        venue=venue,
        symbols=list(sources),
        meta=meta,
        per_symbol=per,
        complete_set=cs,
        replayer_stats=replayer.stats.__dict__,
        tick_sizes={s: replayer.ticks.get(s) for s in sources},
    )


def _pair_up(sources: dict, meta: dict) -> tuple[str, str] | None:
    pairs = meta.get("pairs") or {}
    if pairs:
        a, b = next(iter(pairs.items()))
        if a in sources and b in sources:
            return a, b
    if len(sources) == 2:
        return tuple(sources)  # type: ignore[return-value]
    return None


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #


def render(r: AnalysisResult) -> str:
    L: list[str] = []
    add = L.append
    add("")
    add("=" * 78)
    add(f"  ANALYSIS  {r.venue}")
    add("=" * 78)
    m = r.meta or {}
    if m.get("question"):
        add(f"  market         {m['question']}")
    if m.get("slug"):
        add(f"  slug           {m['slug']}")
    if m.get("mode"):
        add(f"  capture mode   {m['mode']}"
            + ("  (REST POLL: queue changes are missed by construction)"
               if m.get("mode") == "poll" else ""))
    rp = r.replayer_stats
    add(f"  records        {rp.get('records', 0):,}   "
        f"snapshots {rp.get('snapshots', 0):,}   "
        f"deltas {rp.get('deltas', 0):,}   trades {rp.get('trades', 0):,}")
    if rp.get("gaps"):
        add(f"  sequence gaps  {rp['gaps']:,}  (book marked stale after each)")
    if rp.get("unverified_deltas"):
        add(f"  unverified     {rp['unverified_deltas']:,} deltas applied without a"
            " sequence number")
    add("")

    for sym, a in r.per_symbol.items():
        name = display_name(sym)
        label = f"{name}" + (f"  [{a.outcome}]" if a.outcome else "")
        add(f"  {label}")
        add("  " + "-" * (len(label) + 2))
        dur = ((a.last_ts_ms or 0) - (a.first_ts_ms or 0)) / 1000.0
        add(f"    window            {dur:.1f} s "
            f"({a.samples:,} book updates, "
            f"{100.0 * a.two_sided_samples / max(1, a.samples):.0f}% two-sided)")
        if a.crossed:
            add(f"    crossed books     {a.crossed} (would be an arbitrage;"
                " almost always a stale-side artefact)")
        if a.tw_ms > 0:
            add(f"    mid (first->last) {a.mid_first:.6g} -> {a.mid_last:.6g}"
                f"  ({_pct(a.mid_first, a.mid_last):+.3f}%)")
            add(f"    spread (tw mean)  {a.spread_sum_ms / a.tw_ms:.6g}"
                f"   {a.spread_bps():.2f} bps"
                f"   [min {a.spread_min:.6g}, max {a.spread_max:.6g}]")
            add(f"    tick (inferred)   {a.tick if a.tick else 'n/a'}")
            add(f"    imbalance (top5)  {a.imbalance_sum_ms / a.tw_ms:+.3f}"
                "   (+1 all bid / -1 all ask)")
            add(f"    microprice        {a.micro_sum_ms / a.tw_ms:.6g}")
            add("    depth within mid bands (size, both sides):")
            for band in sorted(a.band_size_sum):
                v = a.band_size_sum[band] / a.band_ms if a.band_ms else 0.0
                add(f"      {band:>5.0f} bps      {v:>16,.4f}")
        else:
            add("    (no two-sided book samples)")

        if a.trades:
            tot = a.trade_volume or 1.0
            add(f"    trades            {a.trades:,}   volume {a.trade_volume:,.4f}"
                f"   notional {a.trade_notional:,.2f}")
            add(f"    aggressor split   buy {100 * a.buy_volume / tot:.1f}%"
                f" / sell {100 * a.sell_volume / tot:.1f}%"
                f" / unknown {100 * a.unknown_volume / tot:.1f}%")
            if a.effective_spread_n:
                add(f"    effective spread  {a.effective_spread_bps_sum / a.effective_spread_n:.2f} bps"
                    "   (2|print-mid|/mid, trade-weighted count only)")
                add(f"    prints above/below mid  {a.prints_through_ask} / {a.prints_through_bid}")
        else:
            add("    trades            none recorded (venue gave no prints in this window)")
        add("")

    if r.complete_set:
        add("  COMPLETE-SET CHECK (Polymarket)  ---------------------------------")
        cs = r.complete_set
        add(f"    YES {display_name(cs.yes_symbol)}   NO {display_name(cs.no_symbol)}")
        ms, msk = cs.mean_sum_bids(), cs.mean_sum_asks()
        if ms is not None:
            add(f"    sum of best bids (tw mean)   {ms:.6f}"
                f"   [min {cs.sum_bids_min:.6f}, max {cs.sum_bids_max:.6f}]")
            add(f"    sum of best asks (tw mean)   {msk:.6f}"
                f"   [min {cs.sum_asks_min:.6f}, max {cs.sum_asks_max:.6f}]")
            add("")
            add("    A complete set costs bid_yes + bid_no and redeems for exactly $1.00.")
            gross = 1.0 - ms
            add(f"      gross passive edge          {gross:+.6f} per set"
                f"   ({gross / max(ms, 1e-9) * 1e4:+.1f} bps of cost)")
            add(f"      maker fees                  {-cs.fee_cost_per_set:+.6f}")
            add(f"      net passive edge            {gross - cs.fee_cost_per_set:+.6f} per set")
            taker_cost = 1.0 - (msk or 0.0)
            add(f"      crossing instead (asks)     {taker_cost:+.6f} per set"
                "   (negative = you lose before fees)")
            pct1 = 100.0 * cs.time_bids_below_1_ms / cs.tw_ms if cs.tw_ms else 0.0
            pctt = 100.0 * cs.time_room_for_tick_ms / cs.tw_ms if cs.tw_ms else 0.0
            add(f"      time sum(bids) < 1.00       {pct1:.1f}%")
            add(f"      time with room to improve by a tick on both legs "
                f"and stay under 1.00: {pctt:.1f}%")
            tick = cs.tick or 0.001
            add("")
            add(f"    Reading: with a {tick:g} tick, improving both bids costs "
                f"{2 * tick:g} per set.")
            if gross - cs.fee_cost_per_set - 2 * tick <= 0:
                add("    So you cannot sit at the front of the queue and still have edge:")
                add("    you must join behind existing size, and then you only get filled")
                add("    when the market is about to move against you. That is the whole")
                add("    reason a complete-set maker looks profitable on paper.")
        else:
            add("    (not enough overlapping two-sided samples to evaluate)")
        add("")

    add("=" * 78)
    add("")
    return "\n".join(L)


def _pct(a: float | None, b: float | None) -> float:
    if not a or not b:
        return 0.0
    return (b - a) / a * 100.0


def write_json(r: AnalysisResult, path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(r.to_dict(), indent=2))
