# obrec

**Record real order books, analyse them, and backtest against them without
lying to yourself.**

`obrec` is a small, dependency-light Python 3 tool that records public
order-book feeds to disk, measures what is actually in them, and replays them
through a fill model that refuses to fill an order just because the price came
near it.

It reads public market data only. **No API keys, no accounts, no authentication,
no orders, no writes of any kind against any exchange.**

---

## Why this exists

A common way to fool yourself with a backtest:

1. record a book for a couple of minutes in a quiet period;
2. assume your resting order fills whenever the mid touches your price;
3. mark the resulting position to the midpoint.

You get a beautiful equity curve. Then a real 60-minute run produces a small
fraction of the fills, and the "profit" turns out to be an open position priced
at a midpoint nobody would trade with you at.

`obrec` is built so that the backtester cannot make that mistake:

* a resting order fills only when **trade prints** consume the size that was
  ahead of it, or when a print goes **through** its price;
* open positions are valued at the **bid you could sell into** (or the ask you
  would pay to cover), and the mid-mark is printed next to it, always, so the
  difference is visible;
* a sequence gap **poisons the book**: quoting stops until a fresh snapshot
  re-seats it;
* every fill is charged a maker or taker fee from an explicit schedule.

See [docs/BACKTEST_RULES.md](docs/BACKTEST_RULES.md) for the exact rules.

---

## Install

```bash
git clone <this repo> && cd obrec
python3 -m venv .venv && . .venv/bin/activate     # optional but tidy
make install-dev                                   # deps + editable install
obrec --help
```

Requires Python 3.10+. Two runtime dependencies, pinned in
[requirements.txt](requirements.txt): `websockets` and `aiohttp`.

---

## Quickstart

```bash
# 0. No network, no credentials: the deterministic synthetic feed (tests, demos)
obrec record --venue synth --symbol TEST --duration 5 --depth 20 --out data

# 1. Record 60 seconds of Hyperliquid BTC perp (20 levels, WS snapshot feed)
obrec record --venue hyperliquid --symbol BTC --depth 20 --duration 60 --out data

# 2. Record Binance spot BTCUSDT (50 levels, WS diff feed + REST snapshot seam)
obrec record --venue binance --symbol BTCUSDT --depth 50 --duration 60 --out data

# 3. Record OKX BTC-USDT (400-level snapshot + sequenced updates)
obrec record --venue okx --symbol BTC-USDT --depth 50 --duration 60 --out data

# 4. Record both sides of a Polymarket market by slug (YES + NO token ids)
obrec record --venue polymarket \
    --symbol will-the-us-invade-iran-before-2027 \
    --depth 20 --duration 60 --out data --snapshot-every 30

# ...or pin the token ids directly (YES,NO or NO,YES)
obrec record --venue polymarket --symbol 55115…,19108… --out data
```

Then look at what you got:

```bash
obrec list   --path data            # what is on disk
obrec verify --path data            # every file readable? any torn tails?
obrec analyse  --path data/hyperliquid/BTC
obrec analyse  --path data/polymarket
obrec backtest --path data/polymarket --strategy complete-set --size 100
obrec backtest --path data/binance/BTCUSDT --strategy passive-mm --size 0.01
```

`obrec venues` prints what each feed actually provides.

---

## How recording works

### Transport: websocket first, polling only on request

Every venue is recorded through its **public websocket snapshot + incremental
diff** stream. That is the only mode that can see queue changes.

`--mode poll` exists as an explicitly labelled fallback for when a websocket is
blocked. Records written in poll mode carry `"mode": "poll"`, the run summary
says so, and `obrec analyse` prints a warning, because REST polling samples the
book and therefore **cannot see the queue changes that decide whether you would
have been filled**.

| venue | transport | sequence numbers | depth | trades | funding |
|---|---|---|---|---|---|
| Hyperliquid | WS `l2Book` (full 20-level snapshot, `fast: true`) + `trades` | none (venue sends full books) | 20 | yes | yes (perp, REST) |
| Binance (spot) | WS `depth@100ms` diffs seamed to a REST snapshot + `trade` | `U` / `u` (hard) | 1000 | yes | no |
| OKX | WS `books` (400-level snapshot + updates) + `trades` | `seqId` / `prevSeqId` (hard) | 400 | yes | on `-SWAP` |
| Polymarket | WS market channel (`book` snapshot + `price_change`) + `last_trade_price` | none (hashes only) | full | yes | no |

Binance is recorded through `data-api.binance.vision` / `data-stream.binance.vision`,
the official market-data-only endpoints. They serve the same public data as the
main domain and remain reachable from hosts where `api.binance.com` is
geo-restricted (which is what happened during development).

### Snapshots and deltas

Writing the whole book on every message is how a recorder produces gigabytes an
hour. Instead each record has a `type`:

* `snapshot` — the full book, truncated to `--depth`, best level first;
* `delta` — **only the levels that changed** (size 0 removes a level);
* `trade` — a print (price, size, aggressor side);
* `status` — connect / reconnect / resync markers with a human-readable note;
* `heartbeat` — liveness plus the live counters, every `--heartbeat` seconds.

Every line still carries the fields the schema promises (`ts_recv_ms`,
`ts_exchange_ms`, `venue`, `symbol`, `bids`, `asks`, `last`, `funding`), so a
consumer that only wants snapshots can filter on `type == "snapshot"`.
Full details in [docs/SCHEMA.md](docs/SCHEMA.md).

Replay rebuilds the book from snapshot + deltas and does not care which venue
it came from.

### Sequence gaps, reconnects, heartbeats

* **Gaps.** Binance and OKX give hard sequence numbers. A hole is detected,
  counted in the run summary, and the venue re-snapshots. On replay, a gap
  marks the symbol **stale**: no book events are emitted until a snapshot
  arrives, and the backtester cancels every quote on that symbol.
* **Reconnects.** Exponential backoff from 0.5 s to 30 s with jitter, reset
  after a session that lasted more than 10 s. Each reconnect is a `status`
  record, so the count in the summary is auditable and not inferred.
* **Heartbeats.** Protocol pings plus app-level keepalives for OKX and
  Polymarket; an idle watchdog reconnects a silent socket (15 s Hyperliquid,
  25 s Binance/OKX, 150 s Polymarket, because prediction books go quiet).

### Rotation, resume, crash safety

Partitions are `data/<venue>/<symbol>/<UTC date>/part-NNNNNN.jsonl.gz`, rotated
by size (`--rotate-mb`, default 256 MB).

A partition file is a sequence of **complete gzip members**, batched a few
hundred records at a time. That gives three properties:

* a crash can only tear the **last** member, which is detected with `zlib` and
  truncated away;
* resuming **appends** to the unsealed part, so nothing already on disk is ever
  rewritten or duplicated;
* `gzip`, `zcat` and Python's `gzip` module all read the files natively.

Each partition directory carries a `manifest.json` with per-part record counts,
byte counts and seal state. Each symbol directory carries a `meta.json` with the
venue, instrument, outcome labels, sibling token, tick size and fee schedule, so
`analyse` and `backtest` need no network. `obrec verify` walks everything and
reports torn tails.

---

## Sizing disk

Compressed bytes per day, for one instrument:

```
bytes/day  ≈  86400 × (  f_snap · S(d) / C_snap
                       + f_diff · D(m) / C_diff
                       + f_trade · T   / C_trade )
```

| symbol | meaning | typical value |
|---|---|---|
| `f_snap` | full snapshots per second | `1/30` if you re-anchor, else `1/interval` |
| `d` | levels per side (`--depth`) | 20–400 |
| `S(d)` | raw JSON bytes of a `d`-level snapshot | `≈ 26 + 17·d` |
| `C_snap` | gzip ratio on snapshots | 8–12 |
| `f_diff` | diffs per second | 4–20 |
| `m` | levels touched per diff | 1–40 |
| `D(m)` | raw JSON bytes of a diff | `≈ 55 + 26·m` |
| `C_diff` | gzip ratio on diffs | 3–5 |
| `f_trade` | trade prints per second | 0–100 |
| `T` | raw JSON bytes of a trade record | `≈ 90` |
| `C_trade` | gzip ratio on trades | 2.5–3.5 |

**Worked example — Binance BTCUSDT, `--depth 50`, with trades:**

```
snapshots:  1/30 per s × (26 + 17×50) / 10   = 2.9 B/s
diffs:      7 per s    × (55 + 26×6)  / 4    = 369 B/s
trades:     50 per s   × 90          / 3     = 1500 B/s
                                    total    ≈ 1872 B/s
                                    per day  ≈ 162 MB/day
```

`obrec record` prints the measured rate and a `bytes_per_day_estimate` for every
run, which beats any formula. Measured anchors from the smoke test (see
[REPORT.md](REPORT.md)):

| run | depth | rate | measured |
|---|---|---|---|
| Binance BTCUSDT | 50 | 64 msg/s | 227 MB/day |
| OKX BTC-USDT | 50 | 14 msg/s | 284 MB/day |
| Hyperliquid BTC | 20 | 5.7 msg/s | 43 MB/day |
| Polymarket pair | 20 | 0.6 msg/s | 18 MB/day |

Two practical notes: `f_trade` dominates on a busy spot pair, and
`--no-trades` cuts a recording by roughly 40–60% if you only need the book.
Trade prints are also what fills your orders, so they are worth keeping if you
intend to backtest.

---

## Analysis

`obrec analyse --path <dir|file>` reports, per symbol:

* spread (time-weighted, absolute and bps) and inferred tick size;
* mid drift over the window;
* book imbalance over the top N levels (+1 all bid, −1 all ask) and microprice;
* depth within 5 / 10 / 25 / 50 / 100 bps bands of the mid, both sides;
* trade flow: count, volume, notional, aggressor split, effective spread, and
  how many prints landed above/below the mid;
* record/integrity counts: snapshots, deltas, unverified deltas, gaps.

`--json` writes the whole thing as machine-readable JSON.

### The Polymarket complete-set check

A binary Polymarket market has two tokens. One YES plus one NO redeems for
exactly **$1.00**. So a passive maker who gets both bids filled for
`p_yes + p_no` earns `1 − p_yes − p_no` per set — and the question is always
whether that is more than zero after fees and after the tick.

`analyse` prints the sum of best bids and best asks across both tokens, the
gross and net passive edge per set, what crossing would cost, the fraction of
time a complete set is actually cheap, and the fraction of time you could
*improve both legs by one tick* and still have edge left. That last number is
the one that matters, and on a liquid market it is usually zero.

Fee accounting uses Polymarket's real schedule: `fee = shares × rate × p × (1−p)`
on **takers only, never makers**, plus one-off tick and depth checks. Use
`--poly-fee-rate` to apply a market's category rate (0.01–0.07); the market's
own `maker_base_fee` / `taker_base_fee` are read into `meta.json` at record time.

---

## Backtest

```bash
obrec backtest --path data/binance/BTCUSDT --strategy passive-mm  --size 0.01
obrec backtest --path data/polymarket       --strategy complete-set --size 100
```

Both strategies are passive-only:

* **passive-mm** — quotes both sides of one book, joining the touch by default
  (`--improve-ticks 0`), with an inventory cap.
* **complete-set** — quotes a bid on YES and a bid on NO, only while
  `1 − bid_yes − bid_no − maker_fees ≥ --edge-floor`, and merges matched pairs
  into $1.00.

Every run reports:

* order and fill counts, split by fill reason;
* the number of orders a **naive touch-fill model would have filled** — printed
  as a counterfactual and never counted in PnL;
* positions marked **both ways**: realisable (top of book and full depth walk)
  and mark-to-mid, with the difference in dollars and percent;
* realised PnL from closed trades and merged sets, cash, fees;
* adverse-selection markouts at 1 s / 10 s / 60 s (mid move after each fill,
  signed so that negative means the price moved against you);
* max drawdown measured on realisable equity;
* the fee schedule and data-quality counts that produced all of it.

`--json` emits the same numbers.

### Backtest honesty rules (short version)

1. A resting order fills **only** if trade prints at its price consume the size
   that was ahead of it in the queue, or a print goes **through** its price.
2. At join, the queue ahead of you is the **entire displayed size** at that
   price (`--queue-share 0`). `--queue-share 1` claims the front of the queue
   and is not conservative.
3. Fills derived from a shrinking price level (rather than prints) are **off by
   default**; `--evidence trades-or-depletion` enables them and is labelled as
   an inference, because a cancel and a fill look identical in a level size.
4. A sequence gap cancels every quote on that symbol until a fresh snapshot.
5. Open positions are marked at the **bid** (long) or **ask** (short), never at
   mid. The mid mark is shown beside it, always.
6. Fees are charged on every fill, maker and taker priced separately.
7. If the recording is too short to resolve a markout horizon, it is reported
   as unresolved, not guessed.

Full detail, including the exact algebra, in
[docs/BACKTEST_RULES.md](docs/BACKTEST_RULES.md).

---

## Worked example

```bash
./examples/run_worked_example.sh
```

Generates a **synthetic** YES/NO pair (clearly labelled `"synthetic": true`),
then runs the analyser and two complete-set backtests: one where both legs fill
and the maker ends flat, and one where the NO side stops printing so the maker
is left long YES. The second run is the point of the tool: realisable PnL and
mark-to-mid PnL differ, and the difference is exactly the number that a
mid-marked backtest would have reported as profit.

The fixture exists because a 60-second recording of a quiet prediction market
usually contains **zero trade prints**, so a conservative fill model correctly
fills nothing. Do not mistake the fixture's numbers for market data.

---

## Adding a pair or a venue

**A new pair on an existing venue** is just a different `--symbol`:

```bash
obrec record --venue okx       --symbol ETH-USDT   --depth 50  --duration 60
obrec record --venue binance   --symbol ETHUSDT    --depth 100 --duration 60
obrec record --venue hyperliquid --symbol ETH      --depth 20  --duration 60
obrec record --venue polymarket --symbol <yes>,<no> --duration 60
```

**A new venue** is one file, `obrec/venues/<name>.py`:

1. subclass `obrec.venues.base.Feed`;
2. set `venue`, `supports_trades`, `has_sequence`, `max_depth`, `idle_timeout`,
   `has_funding`;
3. implement `async def _session(self)` yielding records via
   `self.snapshot(...)`, `self.delta(...)`, `self.trade(...)`, `self._status(...)`
   (the base class handles reconnects, backoff and records);
4. optionally implement `fetch_funding()` and `_session_poll()` for
   `--mode poll`;
5. register it in `obrec/venues/__init__.py` (`FEEDS` and `VENUE_INFO`).

If your venue has sequence numbers, pass them as `seq=` / `prev_seq=` and
`obrec.book.BookSync` will do gap detection and out-of-order buffering for you.
If it does not, leave them `None` and the recorder will count those deltas as
*unverified* rather than pretending they are continuous.

[docs/VENUES.md](docs/VENUES.md) has the per-venue protocol notes and a
filled-in template.

---

## Tests and smoke

```bash
make test             # 113 tests: 100 functional + 13 end-to-end CLI, no network
make test-unit        # functional only
make test-integration # real subprocesses over the synthetic feed
make test-report      # run everything and print a Markdown summary
make test-live        # opt-in: 6 s of real Hyperliquid BTC
make smoke            # live 45s recording on 3 venues -> artifacts/smoke/
```

The functional suite covers book apply (out-of-order updates, duplicates, stale
updates, gap detection, snapshot resync), the fill model (queue consumption,
trade-through, wrong-side prints, partial fills, taker walks, the touch-fill
counterfactual), storage roundtrip, rotation, resume, torn-tail recovery and
repair, the Polymarket fee formula, venue message parsers, config precedence,
audit aggregation, funding accrual, and the backtest invariants including the
one-sided-position mid-mark illusion.

The integration suite drives `python -m obrec` as a user would: record → list →
verify → analyse → backtest → audit, plus torn-tail repair, resume into a used
directory, config-driven fees, exit codes, and the shipped worked example. It
uses the **`synth` venue**, a seeded local book with sequence numbers, trade
prints and a funding rate — so the whole pipeline is exercised without a socket.
[TEST_REPORT.md](TEST_REPORT.md) has the per-file breakdown and the list of
bugs these tests found.

The smoke test hits real endpoints and writes real numbers to
`artifacts/smoke/`. The results of the last run, including what did not work,
are in [REPORT.md](REPORT.md).

---

## CLI reference

```
obrec record   --venue --symbol [--depth 50] [--duration 60]
               [--out data] [--mode ws|poll] [--poll-interval 1.0]
               [--no-trades] [--rotate-mb 256] [--heartbeat 10]
               [--stats-every 30] [--snapshot-every 0] [--fresh]
               [--summary-json PATH] [--quiet]
obrec analyse  --path PATH [--depth 50] [--bands 5,10,25,50,100]
               [--top-levels 5] [--maker-fee-bps N] [--taker-fee-bps N]
               [--poly-fee-rate R] [--config FILE] [--json PATH]
obrec backtest --path PATH [--strategy complete-set|passive-mm] [--size N]
               [--improve-ticks 0] [--edge-floor 0.002]
               [--max-inventory 5] [--max-sets 50]
               [--evidence trades|trades-or-depletion] [--queue-share 0.0]
               [--funding-interval 0|8h] [--maker-fee-bps N]
               [--taker-fee-bps N] [--poly-fee-rate R] [--config FILE]
               [--depth 50] [--params k=v,...] [--json PATH]
obrec venues | list | verify [--repair] | audit [--json PATH]

# exit codes: verify/audit 0 = clean, 1 = torn tail, 2 = nothing found
```

---

## Known limitations

Blunt list; see REPORT.md for the live-test caveats.

* **Hyperliquid** publishes a 20-level book with no sequence numbers. Gaps
  cannot be detected, and nothing below level 20 exists. Records are marked
  accordingly and the recorder says "20 levels" in its summary.
* **Polymarket** `price_change` messages carry no sequence numbers, so
  continuity cannot be proven. Every delta is applied and counted as
  *unverified*. `--snapshot-every N` re-anchors the book from REST to bound
  drift, at the cost of mixing a REST snapshot into a WS stream (flagged in
  the record's `note`).
* **Polymarket** fee rates are read from the CLOB market object at record time;
  for category-only markets, pass `--poly-fee-rate` explicitly. The default is
  0, which is correct for geopolitics and wrong for crypto/sports.
* **Binance** is recorded as **spot**. Perp funding is not implemented for it;
  point it at the futures endpoints if you need perps (not enabled by default).
* **Markouts** are measured on the first book update at or after each horizon.
  In a thin recording a "1 s" markout may be measured at 4 s. The report says
  how many fills could not be resolved.
* **No latency model.** Fills happen at the recorded book state; a real order
  reaches the venue tens of milliseconds later. This makes results slightly
  optimistic even with conservative fills — but it is a far smaller error than
  the fill model itself.
* Floats, not `Decimal`, are used for prices and PnL. At these magnitudes the
  error is ~1e-15 relative and does not affect any decision the tool is making.
* The backtester replays **one** strategy per run and does not model order
  priority changes inside a price level beyond "you are behind everything
  displayed at join time".

---

## Licence

MIT — see [LICENSE](LICENSE).
