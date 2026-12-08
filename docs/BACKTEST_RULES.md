# Backtest honesty rules

This is the contract between the recorder and any number the backtester prints.
Every rule below is enforced in code and covered by a test; none of them is a
convention you have to remember.

## 1. Fills require evidence

A resting order at price `P` for size `S` is filled only when one of these
happens:

**(a) Queue consumption by trade prints.** For a bid at `P`:

```
on print(price = P, size = v) with aggressor = sell:
    take = min(queue_ahead, v);  queue_ahead -= take;  v -= take
    if v > 0:  fill(min(remaining, v))
```

The `queue_ahead` at join time is the **entire size displayed at `P`** at that
moment (`--queue-share 0`, the default). You are last in the queue. Every
re-quote cancels and re-joins, so you go to the back again.

**(b) A print through the price.** If a print occurs at a price strictly worse
than `P` (a sells-side print at `P − tick` for our bid), the level at `P` must
have been fully consumed, so the remaining order is filled outright and
recorded with `reason = "trade_through"`.

**(c) Level depletion (opt-in only).** With `--evidence trades-or-depletion`,
a price level that disappears from the book *and* had at least one print at that
price since we joined counts as consumed. This is off by default because a size
drop alone cannot distinguish a fill from a cancellation. It is recorded as an
inference (`reason = "level_consumed"`).

Prints whose aggressor is on our own side never fill us. Prints with unknown
aggressor only fill us on (b), which is unambiguous.

### What never fills you

* the mid touching your price;
* the best bid or ask moving past your price;
* a shrinking displayed size at your level without a print;
* any assumption that you are at the front of the queue without saying so.

The backtester also counts how many orders a **naive touch-fill model** would
have filled (any print at the order's price, ignoring the queue) and prints that
number labelled `counterfactual (NOT used for PnL)`. That is the optimism gap,
quantified, without being used.

## 2. Gaps poison the book

Sequence numbers are checked on every delta (`U`/`u` on Binance,
`seqId`/`prevSeqId` on OKX). On a break:

* in the recorder: count the gap and re-snapshot;
* in replay: mark the symbol **stale** and emit no further book events for it;
* in the backtester: **cancel every open quote on that symbol** immediately.

No fills are simulated against a book with a hole in it. Deltas from venues with
no sequence numbers (Polymarket) are applied but counted as *unverified*, and the
report says so.

## 3. Positions are marked at what you could actually get

Let `q` be the signed position in symbol `s`, `bid_s` and `ask_s` the current
touch, and `cash` the running cash balance (fees already deducted).

```
realisable equity  = cash + Σ  q·bid_s   (q > 0)
                          q·ask_s       (q < 0)

depth-walk equity  = cash + Σ  Σ over levels you would sweep, for |q| shares

mark-to-mid equity = cash + Σ  q·((bid_s + ask_s) / 2)
```

`realisable`, `depth-walk realisable` and `mark-to-mid` are **always printed
together**, with the difference in currency and as a percentage of the mid mark.
There is no flag to suppress the mid line.

If a position is larger than the recorded depth, the remainder is valued at the
worst visible level and the report flags the symbol rather than extrapolating.

## 4. Complete sets redeem for exactly $1.00

For a Polymarket pair, matched inventory is merged, not marked:

```
m = min(long_yes, long_no)
realised += m · (1 − avg_cost_yes − avg_cost_no)
cash     += m · 1.00
yes -= m ; no -= m
```

Leftover one-sided inventory is then marked at the **bid**, because the only way
to turn a single outcome token into cash is to sell it into the bid. Marking it
at the midpoint of a book whose spread is one or more ticks is exactly the
fantasy this tool exists to prevent.

## 5. Fees are always charged

```
crypto venues:   fee = price · size · bps / 10,000        (maker or taker rate)
Polymarket:      fee = shares · rate · p · (1 − p)        (takers only)
                 maker fee = 0                            (venue rule)
```

Defaults are published base/retail rates and are printed with every result:

| venue | maker | taker |
|---|---|---|
| Binance (spot) | 10 bps | 10 bps |
| OKX (perp) | 2 bps | 5 bps |
| Hyperliquid (perp) | 1.5 bps | 4.5 bps |
| Polymarket | 0 | price-shaped, 0 unless the market is fee-enabled |

Override with `--maker-fee-bps`, `--taker-fee-bps`, `--poly-fee-rate`. A result
is never allowed to depend silently on a default.

## 6. Adverse selection is measured, not hidden

After every fill the mid is sampled at +1 s, +10 s and +60 s:

```
buy:   markout_bps = (mid(t+k) − fill_price) / fill_price · 10,000
sell:  markout_bps = (fill_price − mid(t+k)) / fill_price · 10,000
```

Negative means the price moved against the position — the signature of being
filled because you were wrong. Reported as count, mean, median and the fraction
adverse. Because replay is a single forward pass, a horizon is measured at the
first book update at or after it; if the recording ends first, the fill is
counted as **unresolved** rather than guessed.

## 7. Drawdown on realisable equity

Max drawdown is measured on the realisable equity path, so it cannot be
improved by marking positions at the mid.

---

## Reproducing the claim

`tests/test_backtest.py::test_one_sided_fill_mid_mark_is_a_lie` builds a book
where only the YES leg fills, and asserts:

```
realisable equity  =  0.00     (bought 50 @ 0.40, bid is 0.40)
mark-to-mid equity = +0.50     (mid is 0.41)
difference         = +0.50
```

That half-dollar is not a gain. It is the number a mid-marked backtest would
have reported, and it is exactly what the two columns in `obrec backtest` are
there to expose.
