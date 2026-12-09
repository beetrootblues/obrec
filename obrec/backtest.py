"""Replay a recording through a conservative fill model and report PnL honestly.

Every number this module prints is one of:

* **realisable** — what you would get by hitting the book *now* (top of book,
  or walking the recorded depth for larger size);
* **mark to mid** — what the position is "worth" at the midpoint, which is the
  number that makes losing strategies look profitable;
* **realised** — cash actually booked from closed trades or merged sets.

Both marking conventions are always printed together. There is no flag to
hide one of them.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Callable, Iterable, Iterator

from .book import OrderBook
from .fees import FeeSchedule
from .fills import Fill, FillModel, Order, taker_fill
from .models import Trade
from .replay import Event, Replayer, display_name


# --------------------------------------------------------------------------- #
# portfolio
# --------------------------------------------------------------------------- #


@dataclass
class Position:
    qty: float = 0.0
    avg: float = 0.0          # average entry price, always positive


class Portfolio:
    def __init__(self) -> None:
        self.cash: float = 0.0
        self.fees_paid: float = 0.0
        self.realised: float = 0.0
        self.positions: dict[str, Position] = {}
        self.turnover: float = 0.0
        self.funding_paid: float = 0.0

    def apply(self, f: Fill) -> None:
        signed = f.size if f.side == "buy" else -f.size
        self.cash -= signed * f.price
        self.cash -= f.fee
        self.fees_paid += f.fee
        self.turnover += abs(signed) * f.price

        pos = self.positions.setdefault(f.symbol, Position())
        if abs(pos.qty) < 1e-12 or (pos.qty > 0) == (signed > 0):
            total = pos.qty + signed
            if abs(total) > 1e-12:
                pos.avg = (pos.avg * abs(pos.qty) + f.price * abs(signed)) / abs(total)
            pos.qty = total
        else:
            closing = min(abs(signed), abs(pos.qty))
            direction = 1.0 if pos.qty > 0 else -1.0
            self.realised += (f.price - pos.avg) * closing * direction
            pos.qty += signed
            if abs(pos.qty) < 1e-12:
                pos.qty = 0.0
                pos.avg = 0.0
            elif (pos.qty > 0) != (direction > 0):
                pos.avg = f.price     # flipped through zero

    def apply_funding(self, cost: float) -> None:
        """Book one funding payment. Positive cost = paid, negative = received."""
        self.cash -= cost
        self.funding_paid += cost

    def merge_complete_sets(self, yes: str, no: str) -> float:
        """Redeem min(yes, no) complete sets for $1.00 each."""
        y = self.positions.get(yes)
        n = self.positions.get(no)
        if not y or not n:
            return 0.0
        m = min(max(y.qty, 0.0), max(n.qty, 0.0))
        if m <= 1e-12:
            return 0.0
        self.realised += m * (1.0 - y.avg - n.avg)
        self.cash += m * 1.0
        y.qty -= m
        n.qty -= m
        for p in (y, n):
            if abs(p.qty) < 1e-12:
                p.qty = 0.0
                p.avg = 0.0
        return m


# --------------------------------------------------------------------------- #
# marking
# --------------------------------------------------------------------------- #


def walk_value(book: OrderBook, side: str, qty: float) -> float:
    """Cash from hitting the book for ``qty`` (side = the side you trade)."""
    if qty <= 1e-12:
        return 0.0
    bids, asks = book.top()
    levels = asks if side == "buy" else bids
    left, cash = qty, 0.0
    for price, size in levels:
        if left <= 1e-12:
            break
        take = min(left, size)
        cash += take * price
        left -= take
    if left > 1e-12 and levels:
        # Deeper than the recording: value the rest at the worst visible
        # level. Flagged in the report rather than silently extrapolated.
        cash += left * levels[-1][0]
    return cash


@dataclass
class SymbolMark:
    symbol: str
    qty: float
    avg: float
    bid: float | None
    ask: float | None
    mid: float | None
    realisable: float
    mid_value: float
    walk_realisable: float
    depth_short: bool


def mark(portfolio: Portfolio, books: dict[str, OrderBook]) -> list[SymbolMark]:
    out: list[SymbolMark] = []
    for sym, pos in portfolio.positions.items():
        if abs(pos.qty) < 1e-12:
            continue
        book = books.get(sym)
        if book is None or book.best_bid is None or book.best_ask is None:
            out.append(SymbolMark(sym, pos.qty, pos.avg, None, None, None, 0.0, 0.0, 0.0, True))
            continue
        bb, ba, mid = book.best_bid, book.best_ask, book.mid
        if pos.qty > 0:
            realisable = pos.qty * bb
            walk_cash = walk_value(book, "sell", pos.qty)
            walk_realisable = walk_cash
            short = pos.qty > sum(s for _, s in book.top()[0]) + 1e-12
        else:
            realisable = pos.qty * ba
            walk_cash = walk_value(book, "buy", abs(pos.qty))
            walk_realisable = -walk_cash
            short = abs(pos.qty) > sum(s for _, s in book.top()[1]) + 1e-12
        out.append(SymbolMark(
            sym, pos.qty, pos.avg, bb, ba, mid,
            realisable, pos.qty * mid, walk_realisable, short,
        ))
    return out


# --------------------------------------------------------------------------- #
# strategies
# --------------------------------------------------------------------------- #


class Strategy:
    name = "base"

    def __init__(self, symbols: list[str], params: dict | None = None) -> None:
        self.symbols = symbols
        self.params = params or {}
        self.notes: list[str] = []

    def on_book(self, ev: Event, ctx: "Context") -> None: ...
    def on_trade(self, ev: Event, ctx: "Context") -> None: ...
    def on_gap(self, ev: Event, ctx: "Context") -> None: ...
    def on_fill(self, f: Fill, ctx: "Context") -> None: ...
    def finish(self, ctx: "Context") -> dict:
        return {}


class PassiveMM(Strategy):
    """Quote both sides of one book. Joins the touch by default."""

    name = "passive-mm"

    def __init__(self, symbols, params=None):
        super().__init__(symbols, params)
        p = self.params
        self.size = float(p.get("size", 1.0))
        self.improve = int(p.get("improve_ticks", 0))
        self.max_inv = float(p.get("max_inventory", 5.0))
        self.quote_both = bool(p.get("quote_both", True))

    def on_book(self, ev: Event, ctx: "Context") -> None:
        book = ev.book
        sym = ev.symbol
        if book.best_bid is None or book.best_ask is None:
            return
        tick = ctx.replayer.tick(sym)
        pos = ctx.portfolio.positions.get(sym)
        inv = pos.qty if pos else 0.0

        want_bid = round(book.best_bid + self.improve * tick, 10)
        want_ask = round(book.best_ask - self.improve * tick, 10)
        if want_bid >= book.best_ask:
            want_bid = book.best_bid
        if want_ask <= book.best_bid:
            want_ask = book.best_ask

        if not self.quote_both:
            if inv > 0:
                want_bid = None
            elif inv < 0:
                want_ask = None
        if inv >= self.max_inv:
            want_bid = None
        if inv <= -self.max_inv:
            want_ask = None

        for side, want in (("buy", want_bid), ("sell", want_ask)):
            if want is None:
                ctx.cancel_side(sym, side, ev.ts_ms)
                continue
            existing = ctx.open_orders(sym, side)
            if any(abs(o.price - want) < 1e-12 for o in existing):
                for o in existing:
                    if abs(o.price - want) >= 1e-12:
                        ctx.cancel(o, ev.ts_ms)
                continue
            for o in existing:
                ctx.cancel(o, ev.ts_ms)
            ctx.place(sym, side, want, self.size, ev.ts_ms)


class CompleteSetMM(Strategy):
    """Post passive bids on both YES and NO of one Polymarket market.

    If both fill you hold 1 YES + 1 NO, which redeems for exactly $1.00, so
    the gross edge is ``1 - bid_yes - bid_no``. The strategy only quotes when
    that edge clears ``edge_floor``; otherwise it sits out. It never hedges
    by crossing the spread, because that is where the money goes.
    """

    name = "complete-set"

    def __init__(self, symbols, params=None):
        super().__init__(symbols, params)
        p = self.params
        if len(symbols) != 2:
            raise SystemExit(
                "complete-set needs two token ids (YES and NO). "
                "Record with --symbol <yes_token>,<no_token>."
            )
        self.size = float(p.get("size", 10.0))
        self.improve = int(p.get("improve_ticks", 0))
        self.edge_floor = float(p.get("edge_floor", 0.002))
        self.max_sets = float(p.get("max_sets", 50.0))
        self.sets_merged = 0.0
        self.quoted_events = 0
        self.skipped_events = 0
        self.last_sum: float | None = None
        self.sum_min: float | None = None
        self.sum_max: float | None = None

    def on_book(self, ev: Event, ctx: "Context") -> None:
        a, b = self.symbols
        for s in (a, b):
            if ctx.books[s].best_bid is None or ctx.books[s].best_ask is None:
                return
        ba, bb = ctx.books[a], ctx.books[b]
        tick_a, tick_b = ctx.replayer.tick(a), ctx.replayer.tick(b)

        want_a = round(ba.best_bid + self.improve * tick_a, 10)
        want_b = round(bb.best_bid + self.improve * tick_b, 10)
        if want_a >= ba.best_ask:
            want_a = ba.best_bid
        if want_b >= bb.best_ask:
            want_b = bb.best_bid

        gross = 1.0 - want_a - want_b
        fee = (ctx.fees.maker_fee(want_a, 1.0) + ctx.fees.maker_fee(want_b, 1.0))
        net = gross - fee
        self.last_sum = round(want_a + want_b, 10)

        pos_a = ctx.portfolio.positions.get(a)
        pos_b = ctx.portfolio.positions.get(b)
        held = min(max(pos_a.qty, 0) if pos_a else 0, max(pos_b.qty, 0) if pos_b else 0)

        if net < self.edge_floor or held >= self.max_sets:
            self.skipped_events += 1
            for s in (a, b):
                ctx.cancel_side(s, "buy", ev.ts_ms)
            return
        self.quoted_events += 1

        if self.sum_min is None or self.last_sum < self.sum_min:
            self.sum_min = self.last_sum
        if self.sum_max is None or self.last_sum > self.sum_max:
            self.sum_max = self.last_sum

        for s, want in ((a, want_a), (b, want_b)):
            existing = ctx.open_orders(s, "buy")
            if any(abs(o.price - want) < 1e-12 for o in existing):
                for o in existing:
                    if abs(o.price - want) >= 1e-12:
                        ctx.cancel(o, ev.ts_ms)
                continue
            for o in existing:
                ctx.cancel(o, ev.ts_ms)
            ctx.place(s, "buy", want, self.size, ev.ts_ms)

    def on_fill(self, f: Fill, ctx: "Context") -> None:
        a, b = self.symbols
        m = ctx.portfolio.merge_complete_sets(a, b)
        self.sets_merged += m

    def finish(self, ctx: "Context") -> dict:
        return {
            "sets_merged": round(self.sets_merged, 6),
            "sum_of_best_bids_min": self.sum_min,
            "sum_of_best_bids_max": self.sum_max,
            "book_events_quoted": self.quoted_events,
            "book_events_skipped_no_edge": self.skipped_events,
        }


STRATEGIES: dict[str, type[Strategy]] = {
    "passive-mm": PassiveMM,
    "complete-set": CompleteSetMM,
}


# --------------------------------------------------------------------------- #
# engine
# --------------------------------------------------------------------------- #


class Context:
    def __init__(self, replayer: Replayer, fees: FeeSchedule, model: FillModel) -> None:
        self.replayer = replayer
        self.fees = fees
        self.model = model
        self.books = replayer.books
        self.portfolio = Portfolio()
        self.fills: list[Fill] = []
        self.gap_cancels = 0

    def accrue_funding(self, rates: dict[str, float]) -> bool:
        """Charge one funding period on every open position.

        A rate is the fraction of notional paid by longs per period, so a
        long pays ``qty * reference_price * rate`` and a short receives it.
        The reference price is the current mid when the book has one (the
        honest mark for a perp) and the average entry price otherwise.
        """
        charged = False
        for sym, pos in self.portfolio.positions.items():
            if abs(pos.qty) < 1e-12:
                continue
            rate = rates.get(sym)
            if rate is None:
                continue
            book = self.books.get(sym)
            ref = book.mid if book is not None and book.mid is not None else pos.avg
            cost = pos.qty * ref * rate
            self.portfolio.apply_funding(cost)
            charged = charged or abs(cost) > 0
        return charged

    def place(self, symbol, side, price, size, ts_ms) -> Order:
        return self.model.place(symbol, side, price, size, ts_ms, self.books[symbol])

    def cancel(self, order: Order, ts_ms: int) -> None:
        self.model.cancel(order, ts_ms, "requote")

    def cancel_side(self, symbol: str, side: str, ts_ms: int) -> None:
        for o in self.model.open_orders(symbol):
            if o.side == side:
                self.cancel(o, ts_ms)

    def open_orders(self, symbol: str, side: str | None = None) -> list[Order]:
        return [o for o in self.model.open_orders(symbol)
                if side is None or o.side == side]

    def absorb(self, fills: Iterable[Fill]) -> list[Fill]:
        got = []
        for f in fills:
            f.fee = self.fees.fee(f.price, f.size, maker=f.is_maker)
            self.portfolio.apply(f)
            self.fills.append(f)
            got.append(f)
        return got


@dataclass
class Markout:
    horizon_s: float
    n: int = 0
    mean_bps: float = 0.0
    median_bps: float = 0.0
    pct_adverse: float = 0.0


@dataclass
class BacktestResult:
    venue: str
    symbols: list[str]
    strategy: str
    params: dict
    duration_s: float
    fills: list[Fill]
    portfolio: Portfolio
    marks: list[SymbolMark]
    equity_realisable: float
    equity_walk: float
    equity_mid: float
    markouts: dict[float, Markout]
    diagnostics: dict
    strategy_notes: dict
    max_drawdown: float
    unresolved_markouts: int
    fee_description: str
    funding_paid: float
    funding_events: int
    funding_interval_s: float
    data_quality: dict
    extra: dict = field(default_factory=dict)


def run_backtest(
    path: str,
    *,
    strategy_name: str = "complete-set",
    params: dict | None = None,
    venue: str | None = None,
    maker_bps: float | None = None,
    taker_bps: float | None = None,
    poly_rate: float | None = None,
    depth: int = 50,
    evidence: str = "trades",
    queue_share: float = 0.0,
    markouts: tuple[float, ...] = (1.0, 10.0, 60.0),
    symbols: list[str] | None = None,
    funding_interval_s: float = 0.0,
) -> BacktestResult:
    from .replay import build_sources, read_meta

    # CLI passes explicit Nones for unused knobs; let strategy defaults win.
    params = {k: v for k, v in (params or {}).items() if v is not None}
    sources = build_sources(path)
    if symbols:
        sources = {s: v for s, v in sources.items() if s in symbols}
    if not sources:
        raise SystemExit(f"no records found under {path!r}")

    meta = read_meta(path)
    venue = venue or meta.get("venue") or _guess_venue(next(iter(sources)))
    fees = FeeSchedule.for_venue(
        venue, maker_bps=maker_bps, taker_bps=taker_bps, poly_rate=poly_rate
    )

    replayer = Replayer(sources, depth=depth)
    model = FillModel(evidence=evidence, queue_share=queue_share)
    ctx = Context(replayer, fees, model)

    syms = list(sources)
    strat_cls = STRATEGIES.get(strategy_name)
    if strat_cls is None:
        raise SystemExit(f"unknown strategy {strategy_name!r}; "
                         f"choose from {', '.join(STRATEGIES)}")
    strategy = strat_cls(syms, params or {})

    # each entry: [fill_ts, symbol, side, price, {resolved horizons}]
    pending: list[list] = []
    realised_markouts: dict[float, list[float]] = {h: [] for h in markouts}
    first_ts = last_ts = None
    equity_peak = 0.0
    max_dd = 0.0

    # Funding is off unless asked for: charging a period the data cannot
    # justify is exactly the kind of invention this tool exists to avoid.
    funding_ms = max(0, int(round(funding_interval_s * 1000)))
    next_funding: int | None = None
    funding_rates: dict[str, float] = {}
    funding_events = 0

    for ev in replayer.events():
        if first_ts is None:
            first_ts = ev.ts_ms
        last_ts = ev.ts_ms

        if ev.funding is not None:
            funding_rates[ev.symbol] = float(ev.funding)
        if funding_ms and ev.kind in ("book", "trade"):
            if next_funding is None and first_ts is not None:
                next_funding = first_ts + funding_ms
            while next_funding is not None and ev.ts_ms >= next_funding:
                if ctx.accrue_funding(funding_rates):
                    funding_events += 1
                next_funding += funding_ms

        if ev.kind == "gap":
            ctx.model.cancel_all(ev.symbol, ev.ts_ms)
            ctx.gap_cancels += 1
            strategy.on_gap(ev, ctx)
            continue

        if ev.kind == "book":
            fills = ctx.absorb(model.on_book(ev.symbol, ev.book, ev.ts_ms))
            for f in fills:
                strategy.on_fill(f, ctx)
                pending.append([f.ts_ms, f.symbol, f.side, f.price, set()])
            strategy.on_book(ev, ctx)
            _resolve_markouts(pending, ev, realised_markouts, markouts)
            eq = _equity(ctx, "realisable")
            equity_peak = max(equity_peak, eq)
            max_dd = max(max_dd, equity_peak - eq)
            continue

        if ev.kind == "trade":
            t: Trade = ev.trade
            fills = ctx.absorb(model.on_trade(
                ev.symbol, t.price, t.size, t.ts_ms, t.aggressor,
                replayer.tick(ev.symbol),
            ))
            for f in fills:
                strategy.on_fill(f, ctx)
                pending.append([f.ts_ms, f.symbol, f.side, f.price, set()])
            strategy.on_trade(ev, ctx)

    unresolved = sum(1 for p in pending if len(p[4]) < len(markouts))
    notes = strategy.finish(ctx)
    marks = mark(ctx.portfolio, replayer.books)

    markout_objs: dict[float, Markout] = {}
    for h, vals in realised_markouts.items():
        if vals:
            markout_objs[h] = Markout(
                horizon_s=h, n=len(vals),
                mean_bps=statistics.fmean(vals),
                median_bps=statistics.median(vals),
                pct_adverse=100.0 * sum(1 for v in vals if v < 0) / len(vals),
            )
        else:
            markout_objs[h] = Markout(horizon_s=h)

    return BacktestResult(
        venue=venue,
        symbols=syms,
        strategy=strategy.name,
        params=strategy.params,
        duration_s=(last_ts - first_ts) / 1000.0 if first_ts and last_ts else 0.0,
        fills=ctx.fills,
        portfolio=ctx.portfolio,
        marks=marks,
        equity_realisable=ctx.portfolio.cash + sum(m.realisable for m in marks),
        equity_walk=ctx.portfolio.cash + sum(m.walk_realisable for m in marks),
        equity_mid=ctx.portfolio.cash + sum(m.mid_value for m in marks),
        markouts=markout_objs,
        diagnostics={**model.diagnostics(), "gap_cancels": ctx.gap_cancels},
        strategy_notes=notes,
        max_drawdown=max_dd,
        unresolved_markouts=unresolved,
        fee_description=fees.describe(),
        funding_paid=ctx.portfolio.funding_paid,
        funding_events=funding_events,
        funding_interval_s=funding_interval_s,
        data_quality=replayer.stats.__dict__,
    )


def _resolve_markouts(pending, ev: Event, out: dict[float, list[float]], horizons) -> None:
    """Measure mid move at each horizon, using the first book at/after it.

    Resolution is one forward pass: we cannot look ahead in a stream, so a
    horizon is measured at the first book update for that symbol whose
timestamp
    is at or past ``fill_ts + horizon``. If the recording ends first, the
    horizon stays unresolved and is reported as such rather than guessed.
    """
    if ev.kind != "book" or not pending:
        return
    mid = ev.book.mid
    if mid is None:
        return
    keep: list[list] = []
    for item in pending:
        fill_ts, sym, side, px, done = item
        if sym != ev.symbol:
            keep.append(item)
            continue
        for h in horizons:
            if h in done:
                continue
            if ev.ts_ms >= fill_ts + int(h * 1000):
                move = (mid - px) / px * 1e4
                out[h].append(move if side == "buy" else -move)
                done.add(h)
        if len(done) < len(horizons):
            keep.append(item)
    pending[:] = keep


def _equity(ctx: Context, mode: str) -> float:
    marks = mark(ctx.portfolio, ctx.books)
    if mode == "realisable":
        return ctx.portfolio.cash + sum(m.realisable for m in marks)
    return ctx.portfolio.cash + sum(m.mid_value for m in marks)


def _guess_venue(symbol: str) -> str:
    if symbol.isdigit() and len(symbol) > 40:
        return "polymarket"
    return "binance"


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #


def render(result: BacktestResult) -> str:
    p = result.portfolio
    L: list[str] = []
    add = L.append

    add("")
    add("=" * 78)
    add(f"  BACKTEST  {result.venue} / {result.strategy}")
    add("=" * 78)
    add(f"  symbols        {', '.join(display_name(s) for s in result.symbols)}")
    add(f"  data window    {result.duration_s:.1f} s")
    add(f"  fees           {result.fee_description}")
    add("")

    add("  DATA QUALITY")
    dq = result.data_quality
    add(f"    records replayed     {dq.get('records', 0):,}")
    add(f"    snapshots            {dq.get('snapshots', 0):,}")
    add(f"    deltas               {dq.get('deltas', 0):,}"
        f"   (unverified: {dq.get('unverified_deltas', 0):,})")
    add(f"    trade prints         {dq.get('trades', 0):,}")
    add(f"    sequence gaps        {dq.get('gaps', 0):,}")
    add("")

    add("  FILLS")
    add(f"    orders placed        {result.diagnostics.get('orders_placed', 0):,}")
    add(f"    orders filled        {result.diagnostics.get('orders_filled', 0):,}")
    add(f"    orders cancelled     {result.diagnostics.get('orders_cancelled', 0):,}")
    add(f"    orders still open    {result.diagnostics.get('orders_still_open', 0):,}")
    add(f"    fills                {len(result.fills):,}"
        f"   notional {p.turnover:,.2f}")
    if result.fills:
        add(f"    fill reasons         {_reason_counts(result.fills)}")
    diag = result.diagnostics
    if diag.get("orders_placed"):
        add("")
        add("    counterfactual (NOT used for PnL):")
        add(f"      orders a naive touch-fill model would have filled: "
            f"{diag.get('naive_touch_fill_orders', 0)} / {diag.get('orders_placed', 0)}"
            f"  ({diag.get('naive_touch_fill_pct', 0):.0f}%)")
        add("      ^ this is the 500x-optimism trap. It is printed, never counted.")
    add("")

    add("  POSITIONS AT END OF DATA")
    if not result.marks:
        add("    (flat)")
    else:
        add(f"    {'symbol':<20} {'qty':>12} {'avg':>12} {'bid':>12} {'ask':>12}"
            f" {'realisable':>13} {'at mid':>13}")
        for m in result.marks:
            add(f"    {display_name(m.symbol):<20} {m.qty:>12.6f} {m.avg:>12.4f}"
                f" {(m.bid or 0):>12.4f} {(m.ask or 0):>12.4f}"
                f" {m.realisable:>13.4f} {m.mid_value:>13.4f}")
        short = [m for m in result.marks if m.depth_short]
        if short:
            add(f"    ! position larger than recorded depth for "
                f"{', '.join(display_name(m.symbol) for m in short)}")
    add("")

    add("  PnL  -----------------------------------------------------------------")
    add(f"    cash                     {p.cash:>16,.6f}")
    add(f"    fees paid                {p.fees_paid:>16,.6f}")
    if result.funding_interval_s > 0:
        add(f"    funding charged          {p.funding_paid:>16,.6f}"
            f"   ({result.funding_events} period(s) at the recorded rate)")
    else:
        add("    funding charged          not modelled"
            " (--funding-interval 8h to charge it)")
    add(f"    realised (closed/merged) {p.realised:>16,.6f}")
    add("")
    add(f"    REALISABLE EQUITY        {result.equity_realisable:>16,.6f}"
        "   <- hit the book now")
    add(f"    realisable (depth walk)  {result.equity_walk:>16,.6f}"
        "   <- for the whole size")
    add(f"    MARK-TO-MID EQUITY       {result.equity_mid:>16,.6f}"
        "   <- the illusion")
    diff = result.equity_mid - result.equity_realisable
    add(f"    mid minus realisable     {diff:>16,.6f}"
        f"   ({_pct(diff, result.equity_mid)} of the mid mark)")
    add(f"    max drawdown (realisable){result.max_drawdown:>16,.6f}")
    add("")

    add("  ADVERSE-SELECTION MARKOUTS (mid move after our fill)")
    for h in sorted(result.markouts):
        mo = result.markouts[h]
        if mo.n:
            add(f"    {h:>5.0f}s   n={mo.n:<6} mean {mo.mean_bps:>+8.2f} bps"
                f"   median {mo.median_bps:>+8.2f} bps"
                f"   adverse {mo.pct_adverse:>5.1f}%")
        else:
            add(f"    {h:>5.0f}s   (no fills to measure)")
    if result.unresolved_markouts:
        add(f"    {result.unresolved_markouts} fill(s) too close to the end of data"
            " to resolve all horizons")
    add("")

    if result.strategy_notes:
        add("  STRATEGY")
        for k, v in result.strategy_notes.items():
            add(f"    {k:<30}{v}")
        add("")

    add("  HONESTY RULES APPLIED")
    add("    * a passive order fills only on trade prints at/through its price,")
    add("      after the size that was ahead of it in the queue is consumed;")
    add("    * queue position at join = the full displayed size (last in line);")
    add("    * a sequence gap cancels all quotes until a fresh snapshot;")
    add("    * open positions are valued at the bid you could sell into (or the")
    add("      ask you would pay to cover), never at mid;")
    add("    * fees are charged on every fill, maker and taker separately;")
    add("    * funding is charged only when --funding-interval is given, at the")
    add("      last recorded rate, and is otherwise labelled as unmodelled.")
    add("=" * 78)
    add("")
    return "\n".join(L)


def _reason_counts(fills: list[Fill]) -> str:
    from collections import Counter
    c = Counter(f.reason or "?" for f in fills)
    return ", ".join(f"{k}={v}" for k, v in sorted(c.items()))


def _pct(a: float, b: float) -> str:
    if abs(b) < 1e-12:
        return "n/a"
    return f"{100.0 * a / abs(b):+.1f}%"
