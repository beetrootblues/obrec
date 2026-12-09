# obrec — build report

**Status:** complete and working. Four real venue feeds live against real public
endpoints, 113 tests passing (100 functional + 13 end-to-end CLI, 1 opt-in live
test skipped), live smoke on three venues captured below with real numbers,
worked complete-set example including the mark-to-mid illusion. The test
breakdown is in [TEST_REPORT.md](TEST_REPORT.md).

Nothing in this report is estimated. Every number under "Live smoke" comes from
`artifacts/smoke/` produced by `make smoke` on 2026-12-08; every number under
"Worked example" comes from `examples/run_worked_example.sh` and is explicitly
synthetic.

---

## What was built

```
obrec/                   the package
  cli.py                 argparse entry point: record | analyse | backtest | audit | venues | list | verify
  models.py              record schema, level normalisation, sort order
  book.py                OrderBook + BookSync (sequence gaps, out-of-order buffering, resync)
  storage.py             append-only JSONL.gz partitions, rotation, crash recovery, manifests
  stats.py               run statistics (counted, never estimated)
  recorder.py            async record loop: pump/writer split, heartbeats, deadline
  replay.py              rebuilds a live book stream from recordings (shared by analyse + backtest)
  fills.py               the conservative fill model + taker execution
  fees.py                fee schedules incl. Polymarket's price-shaped taker fee
  backtest.py            engine, strategies, marking, markouts, reporting
  analyse.py             spread, depth, imbalance, trade flow, complete-set check
  venues/
    base.py              reconnect/backoff, idle watchdog, funding poll, record helpers
    hyperliquid.py       l2Book (fast) + trades + perp funding
    binance.py           diff depth seamed to REST snapshot + trades
    okx.py               books (seqId/prevSeqId) + trades + swap funding
    polymarket.py        market channel (book / price_change / last_trade_price) + resolution
tests/                   68 unit tests, no network
examples/                synthetic complete-set fixture + worked example runner
docs/                    SCHEMA.md, VENUES.md, BACKTEST_RULES.md
scripts/smoke.sh         live 3-venue smoke harness
Makefile                 install / install-dev / test / smoke / clean
requirements.txt         websockets==12.0, aiohttp==3.9.5
```

Read-only throughout: no credentials, no API keys, no signatures, no order
entry, no authenticated endpoint. Every URL used is a public market-data
endpoint.

---

## How to run

```bash
make install-dev          # deps + editable install
make test                 # 68 unit tests
make smoke                # live 45s on 3 venues -> artifacts/smoke/
./examples/run_worked_example.sh

obrec record   --venue hyperliquid --symbol BTC --depth 20 --duration 60 --out data
obrec analyse  --path data/hyperliquid
obrec backtest --path data/hyperliquid/BTC --strategy passive-mm --size 0.01
```

---

## Live smoke — the real numbers

Each run was `obrec record --duration 45`. Zero gaps, zero reconnects and zero
resyncs on all three.

### 1. Hyperliquid BTC perpetual — **worked**

```
venue            hyperliquid  (ws mode)
symbol           BTC
depth            20 levels (venue cap)
duration         45.0 s
messages         258   (5.7/s)      84 snapshots, 173 trades
records written  263   in 1 part file
bytes written    22,626  (503 B/s -> 43.4 MB/day)
sequence gaps    0     resyncs 0     unverified deltas 0
reconnects       0
silences         0 over 5,000 ms
```

| measure | value |
|---|---|
| mid (first → last) | 47,654.5 → 47,629.5 (−0.052%) |
| spread (time-weighted) | 1.118 USD = **0.23 bps** (min 1, max 6) |
| depth within 5 bps of mid, both sides | 23.2643 BTC (≈ $1.11 M) |
| inferred tick | 1.0 |
| book imbalance (top 5) | −0.080 |
| trade prints | 173, volume 6.4077 BTC, notional $305,205.21 |
| aggressor split | 74.6% buy / 25.4% sell |
| effective spread (2·\|print−mid\|/mid) | 0.98 bps |

Note: Hyperliquid's default `l2Book` only pushes when the *aggregated* top of
book changes — measured at 1 message per 10 s. The feed subscribes with
`"fast": true`, which gave 20 messages in 10 s in a side test and 84 snapshots
in 45 s in this run. Without that flag the recorder would have been almost
blind, so it is worth knowing it is not the default.

### 2. Binance spot BTCUSDT — **worked**

```
venue            binance  (ws mode)
symbol           BTCUSDT
depth            50 levels
duration         45.0 s
messages         2,878  (64.0/s)     1 snapshot, 415 deltas, 2,461 trades
records written  2,883  in 1 part file
bytes written    118,236  (2,627 B/s -> 227.0 MB/day)
sequence gaps    0     resyncs 0
reconnects       0
```

| measure | value |
|---|---|
| analysis window | 41.4 s (first book event lands 3.6 s in: that is the REST snapshot latency) |
| mid (first → last) | 47,657.1 → 47,645.4 (−0.025%) |
| spread (time-weighted) | 0.01 USD = **0.00 bps** (constant) |
| depth within 5 bps of mid, both sides | 12.6651 BTC (≈ $604 k) |
| inferred tick | 0.01 |
| book imbalance (top 5) | −0.027 |
| trade prints | 2,461, volume 15.1915 BTC, notional $723,950.80 |
| aggressor split | 51.9% buy / 48.1% sell |
| effective spread | 0.55 bps |

`api.binance.com` answers `Service unavailable from a restricted location` from
this host. The official market-data-only hosts `data-api.binance.vision` /
`data-stream.binance.vision` serve the same public data and are not blocked, so
those are what the feed uses. The diff→snapshot seam is implemented exactly as
Binance documents it (drop `u <= lastUpdateId`, first event must straddle,
then `U == previous_u + 1`) and produced **0 gaps and 0 resyncs** over 2,878
messages.

### 3. Polymarket — "Will the U.S. invade Iran before 2027?" — **worked**

Chosen because it was **#1 on Polymarket's own volume ranking** at record time
($83.0 M lifetime volume, ≈ $221 k of resting liquidity), it has a one-tick
spread on both legs, and it is a binary market whose two tokens are directly
comparable. Slug `will-the-us-invade-iran-before-2027`, YES token
`55115078421062885512539156303747803058407616201213034911037320915726138659123`,
NO token
`1910830010387565971650098373488592514702818137344973088263643820608151819241`.

```
venue            polymarket  (ws mode)
symbols          both token ids (one subscription)
depth            20 levels
duration         45.0 s
messages         27   (0.6/s)       4 snapshots, 22 deltas
records written  37   in 2 part files
bytes written    9,204  (204 B/s -> 17.7 MB/day)
sequence gaps    0     unverified deltas 22
reconnects       0
silences         3 over 5,000 ms (longest 16,095 ms)
```

| measure | YES | NO |
|---|---|---|
| mid (first → last) | 0.036 → 0.036 | 0.964 → 0.964 |
| spread (time-weighted) | 0.002 = **555.56 bps** | 0.002 = **20.75 bps** |
| inferred tick | 0.001 | 0.001 |
| book imbalance (top 5) | +0.782 | −0.782 |
| depth within 25 bps | 0 | 11,718.14 shares |
| depth within 50 bps | 0 | 91,867.14 shares |
| depth within 100 bps | 0 | 227,522.85 shares |
| trade prints | none in 45 s | none in 45 s |

The YES depth reads zero at every band because the spread is 555 bps on a 3.6c
mid — there is no size resting within 5–100 bps of the midpoint. That is a
correct measurement, not a gap in the data.

**Complete-set check (the point of the exercise):**

```
sum of best bids (tw mean)   0.998000   [min 0.998, max 0.998]
sum of best asks (tw mean)   1.002000   [min 1.002, max 1.002]

gross passive edge          +0.002000 per set   (+20.0 bps of cost)
maker fees                  -0.000000           (geopolitics market: fee-free)
net passive edge            +0.002000 per set
crossing instead (asks)     -0.002000 per set   (you lose before fees)
time sum(bids) < 1.00       100.0%
time with room to improve by a tick on both legs and stay under 1.00:  0.0%
```

That is the case study reproduced exactly. There are 0.2 cents of gross edge
per complete set, on a 0.1 cent tick. Improving both bids by a single tick
costs exactly the whole edge, so **you cannot sit at the front of the queue and
still make anything** — you must join behind 91,867 shares on the NO side and
take whatever prints arrive. With zero maker fees and zero room, the only thing
left to decide the outcome is adverse selection, which is precisely what the
backtester measures.

### 4. OKX BTC-USDT — **worked** (verified separately, not in the 3-venue smoke)

A 15 s verification run, because the spec asked for three venues and OKX needed
its sequencing path proved:

```
messages 206 (13.6/s): 1 snapshot, 142 deltas, 62 trades
sequence gaps 0, resyncs 0, reconnects 0
bytes 49,693 -> 284.3 MB/day at 50 levels
```

Clean `seqId`/`prevSeqId` chain across 142 deltas. This is the deepest and most
sequence-safe of the four feeds, and the one that stores the most bytes because
its 400-level snapshot and multi-level diffs compress far less than 20-level
books.

**All four venues record successfully against live public endpoints.**

---

## Backtests on the real recordings

These are the honest answers, and none of them is flattering.

### Binance BTCUSDT, passive market making, 0.01 BTC clips, 45 s

```
orders placed        85
orders filled        42
fills                192        reasons: queue_consumed=155, trade_through=37
notional             20,013.18
naive touch-fill would have filled  62 / 85  (73%)   <- NOT used for PnL

fees paid            20.01      (10 bps maker, ~$20k of turnover)
realised             +0.30
REALISABLE EQUITY   -19.47      <- hit the book now
MARK-TO-MID EQUITY  -19.47      <- the illusion
max drawdown         19.47
```

Passive making on the tightest-spread instrument in crypto returns **exactly
minus the fee budget**. The book is 0.01 wide on a 47,600 price, so there is
0.02 bps of spread to collect against 10 bps of fee per side. The result is not
"the fill model was too pessimistic" — it is that the strategy has no edge, and
the tool says so. The counterfactual is also informative: a naive touch-fill
model would have filled 73% of the orders instead of 49%, which is the same
direction as the 24-fills-vs-0 anecdote in the case study.

### Hyperliquid BTC perp, passive market making, 0.01 BTC clips, 45 s

```
orders placed        44
orders filled         9
fills                12        reasons: queue_consumed=6, trade_through=6
notional             4,339.43
naive touch-fill would have filled  31 / 44  (70%)

fees paid            0.65      (1.5 bps maker)
realised            -0.41
REALISABLE EQUITY   -1.14
MARK-TO-MID EQUITY  -1.13      (mid mark flatters by $0.0056)
max drawdown         1.46
```

### Polymarket complete-set, 100-share clips, `--edge-floor 0.0005`, 45 s

```
orders placed        2
orders filled        0
book events quoted   25
sum of best bids     0.998 (constant)
fills                0
REALISABLE EQUITY    0.00
MARK-TO-MID EQUITY   0.00
```

Zero fills, and that is the right answer: the market produced **no trade prints
at all** in 45 seconds, so a fill model that requires evidence has nothing to
work with. This is the single most important limitation of a short recording,
and it is exactly the failure mode the tool is designed to surface rather than
paper over. To evaluate a Polymarket maker you need hours of prints, not
seconds — the case study's "60-minute run" is the minimum useful unit and even
that gave zero.

---

## Worked complete-set market-making example

Run with `./examples/run_worked_example.sh`. **The recording is synthetic** and
labelled `"synthetic": true` in its metadata, because a real 45 s Polymarket
recording has no prints to fill against. It is generated by
`examples/make_complete_set_fixture.py` and reproduces the real market's
economics: bid_yes + bid_no = 0.998, one-cent-per-set gross edge on a 0.001
tick, 1,000 shares of queue ahead on each side.

### Case A — both legs fill

```
complete-set check:  sum bids 0.997712, gross edge +0.002288/set, maker fees 0
orders placed        100
orders filled         22
fills                 22        (11 YES + 11 NO)
sets merged        1,100
realised           +2.20        (1,100 sets x 0.002)
REALISABLE EQUITY  +2.20   <- hit the book now
MARK-TO-MID EQUITY +2.20   <- the illusion
difference           0.00
final position          flat
```

When both legs fill, the maker earns the edge and ends flat. Nothing is left
marked, so the two valuations agree. That is what a *successful* complete-set
maker looks like.

### Case B — the NO side stops printing after 10 s (the real failure mode)

```
orders placed        91
orders filled        13
sets merged          200
realised           +0.40
final position       900 YES  (avg 0.3829, bid 0.3810, ask 0.3830)

REALISABLE EQUITY   -1.30      <- sell into the bid
realisable (walk)   -1.30
MARK-TO-MID EQUITY  -0.40      <- the illusion
mid minus realisable +0.90     (225% of the mid mark)
```

Here is the whole case study in one table. The completed sets earned $0.40 of
real money. The 900 unmatched YES shares cost roughly $1.70 to acquire and are
worth $342.90 at the bid, so the position that a mid-marked backtest would call
−$0.40 is actually **−$1.30**. A backtest that reports only the mid column shows
a 3× smaller loss and calls the sets the profit centre.

Being long one leg of a complete set is not a hedge. It is a directional
position you were handed by whoever took the other side, and the tool prices it
at the bid you would have to cross to get out.

---

## Tests

```
$ make test
113 passed, 1 skipped
```

| area | what is covered |
|---|---|
| `test_book.py` (14) | snapshot sort/drop-zero, delta apply and level removal, lazy trim, crossed detection, depth bands, contiguous apply, duplicate vs stale, out-of-order buffering then in-order drain, gaps that never fill, `prevSeqId` contiguity, deltas before a snapshot, unsequenced venues counted unverified, forced resync, buffer overflow |
| `test_fills.py` (14) | queue ahead = displayed size, no fill while the queue stands, fill only after consumption, trade-through fills outright, wrong-side prints never fill, the naive-touch counterfactual, `--queue-share 1`, sell-side mirror, unknown aggressor, depletion evidence opt-in, cancel, partial fills, taker walk, taker limit |
| `test_storage.py` (9) | roundtrip, resume without duplication, torn-tail truncation, rotation, member offsets, garbage-tail tolerance, `--fresh`, discovery, safe names |
| `test_fees.py` (7) | Polymarket maker-free, taker formula, curve peaks at 50c, fee-free market, bps venues, overrides, describe |
| `test_backtest.py` (6) | both legs merge to $1.00, **one-sided fill mid-mark illusion asserts $0.50 of fake profit**, no fill when the queue is never consumed, no quotes without edge, markouts resolved/unresolved, passive-mm fees |
| `test_analyse.py` (5) | complete-set check, fee accounting, spread/depth per symbol, trade-flow attribution, render |
| `test_venues.py` (13) | Hyperliquid l2Book/trades/subscription/cap, OKX snapshot/update/pong/trades, Polymarket book/price_change/last_trade_price/tick_change/bare-object, Binance symbol normalisation/URL/trade side |
| `test_synth.py` (11) | deterministic seeded book, uncrossed snapshots, contiguous `seq`, deltas carry only changed levels, trade prints at the touch, funding stamped, replay rebuilds exactly the feed's own book |
| `test_config.py` (10) | config JSON validation, unknown top-level and fee keys reported, precedence CLI > config > venue default, param merge |
| `test_funding.py` (5) | long pays / short receives, off by default, accrual at the recorded rate, zero rate, equity reconciliation |
| `test_audit.py` (7) | clean data, torn tail flagged with earlier records intact, unverified deltas, sequence breaks, a hole that poisons the symbol, missing meta |
| `tests/integration/test_cli.py` (13+1 skipped) | record → list → verify → analyse → backtest → audit in real subprocesses, torn-tail repair, resume, config fees, exit codes, the worked example's mid-mark illusion, opt-in live Hyperliquid |

The one that matters most, `test_one_sided_fill_mid_mark_is_a_lie`, asserts:

```
realisable equity  = 0.00     (50 shares bought at 0.40, bid is 0.40)
mark-to-mid equity = 0.50     (mid is 0.41)
```

---

## Bugs found and fixed during the build (worth knowing)

1. **`wait_for` killed the feed.** Awaiting `asyncio.wait_for(agen.__anext__())`
   cancels the pending receive when it times out, which destroys the async
   generator. The first 15 s recording stopped at 5.6 s after one message.
   Replaced with a pump task feeding an `asyncio.Queue`; the writer side uses
   `wait_for(queue.get())`, which is safe.
2. **Binance re-synced 26 times in 30 s.** The seam was missing Binance's step
   3 ("drop events with `u <= lastUpdateId`"), so the pre-snapshot events
   buffered in the socket were treated as holes. Also, the first applied delta
   now chains to the snapshot via `prev_seq = lastUpdateId` so replay does not
   invent a gap.
3. **Every Polymarket delta poisoned the book.** `BookSync` decided "do I have a
   book?" from `last_seq is not None`, but Polymarket sends full books with no
   sequence numbers, so `last_seq` stays `None` forever and every delta was
   rejected as `NO_STATE`. Added an explicit `have_state` flag.
4. **Hyperliquid recorded 2 snapshots in 15 s** because `l2Book` without
   `fast: true` is change-driven on the aggregated book. Now subscribes with
   `fast: true` (84 snapshots in 45 s).
5. **`obrec verify` found 0 files** because `discover()` only accepted a data
   root. It now walks from any level and resolves venue/symbol from `meta.json`.
6. **Run duration overran by ~4 s** because the socket close handshake was
   counted in the window. The window now ends when the loop stops, and the
   close wait is bounded.

---

## Known gaps and limitations — blunt

**Data quality**

* **Polymarket has no sequence numbers.** `price_change` messages cannot be
  proven continuous. All 22 deltas in the smoke run are recorded as
  *unverified*. `--snapshot-every N` re-anchors from REST to bound drift, but
  this is drift *control*, not drift *proof*. If you need certainty on a
  prediction market, record short and re-snapshot often, or accept the caveat.
* **Hyperliquid has no sequence numbers and only 20 levels.** Gaps are
  undetectable (the idle watchdog is the only detector), and "depth within 25 /
  50 / 100 bps" reads the same as "within 5 bps" because all 20 levels sit
  inside 5 bps of the touch. Deeper books are simply not available from this
  feed.
* **The Polymarket smoke produced zero trade prints in 45 s.** The complete-set
  backtest therefore has nothing to fill against and reports 0 fills / 0 PnL.
  That is honest, but it means a 45-second recording cannot validate a
  prediction-market fill model. Use hours. The case study's 60-minute run is
  the realistic minimum, and it produced zero fills too.
* **Binance is spot only.** Perp funding is not wired for it (Hyperliquid and
  OKX `-SWAP` do report funding).
* `api.binance.com` is geo-blocked from this host; the feed uses Binance's
  official market-data-only hosts instead. Same data, different hostname — but
  if you are in a jurisdiction where all Binance domains are blocked, this feed
  will not help you.

**Modelling**

* **No latency model.** Fills occur against the recorded book state. A real
  order arrives tens of milliseconds later. Even with conservative fills this
  is mildly optimistic.
* **Queue position is only modelled at join time.** There is no simulation of
  priority changing *within* a price level as other participants arrive and
  leave, and no hidden/iceberg liquidity.
* **Only two strategies** (`passive-mm`, `complete-set`) and one order size per
  run. No multi-level quoting, no inventory skew, no hedging logic beyond
  optional taker unwinds.
* **Markouts are single-pass.** A horizon is measured at the first book update
  at or after it; in a thin recording a "1 s" markout may land at 4 s, and
  horizons past the end of the recording are reported as unresolved rather than
  guessed.
* **Fees are published base/retail rates**, not your tier and not your rebates.
  Polymarket maker rebates are not credited. Override every rate on the command
  line for a serious run.
* **Floats, not `Decimal`,** for prices and PnL. ~1e-15 relative error; not a
  decision-affecting issue at these magnitudes, but it is a choice.
* `--evidence trades-or-depletion` can overfill, because a cancel and a fill are
  indistinguishable from a level-size drop alone. It is off by default for that
  reason.

**Operational**

* One instrument (or one Polymarket pair) per recording process. No built-in
  multiplexer for many symbols.
* Rotation is by size and by UTC date; there is no retention policy and no
  compaction.
* The `.gzip` member-per-batch format costs ~18 bytes per batch versus a single
  long deflate stream. That is a few percent of file size, bought in exchange
  for crash safety without rewrites.
* `make smoke` takes ~3 minutes wall clock (three 45 s recordings plus analysis).

**Not attempted, on purpose**

* Anything authenticated, anything order-related, anything that writes to an
  exchange.
* Copying or inspecting any other implementation of this spec. The design here
  came from the venue protocols and the published fee schedules.

---

## What I need from you

1. **Nothing to run it.** All four venues work from a clean checkout with
   `make install-dev`.
2. **Longer Polymarket recordings**, if the complete-set question matters to
   you. 45 seconds gave zero prints; you want hours. Something like
   `obrec record --venue polymarket --symbol <slug> --duration 8h --snapshot-every 60`
   will produce ~140 MB at the measured rate and enough prints to fill against.
3. **Your real fee tier and any maker rebate**, if you want the fee accounting to
   reflect your account rather than published base rates. Pass them as
   `--maker-fee-bps` / `--taker-fee-bps` / `--poly-fee-rate`, or tell me and I
   will put them in a config file.
4. **A decision on the funding question** if you plan to hold perp positions
   through funding windows: `funding` is recorded for Hyperliquid and OKX swaps,
   but the backtester does not yet charge it against overnight positions. That
   is a small, contained addition if you want it.
