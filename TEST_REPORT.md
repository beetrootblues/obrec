# obrec — test summary

**Run:** 2026-12-08 · Python 3 · pytest 8.2.0 · offline (no sockets, no credentials)

```
$ python3 -m pytest -q
113 passed, 1 skipped in 16.4s
```

114 collected: **100 functional tests** and **14 integration tests** (13 CLI end-to-end, 1 live
test skipped by default). The suite is deterministic: the synthetic feed is seeded, the
CLI tests drive real subprocesses against real files in a temp directory, and nothing in
the default run touches the network.

Regenerate this summary at any time with `make test-report` (runs the suite and prints the
same table) or `make test` (functional + integration).

---

## Functional tests (100)

Logic-level tests over the book, fill model, storage, fees, parsers, config, audit and
funding. No subprocesses, no I/O beyond temp files.

| file | tests | time | what it proves |
|---|---:|---:|---|
| `test_book.py` | 14 | 0.00s | snapshot sort/drop-zero, delta apply and removal, lazy trim, crossed detection, depth bands, contiguous apply, duplicate vs stale, out-of-order buffering then in-order drain, holes that never fill, `prevSeqId` contiguity, deltas before a snapshot, unsequenced venues counted unverified, forced resync, buffer overflow |
| `test_fills.py` | 14 | 0.00s | queue-ahead = displayed size, no fill while the queue stands, fill only after consumption, trade-through, wrong-side prints never fill, the naive-touch counterfactual, `--queue-share 1`, sell-side mirror, unknown aggressor, depletion evidence opt-in, cancel, partial fills, taker walk, taker limit |
| `test_storage.py` | 9 | 0.04s | roundtrip, resume without duplication, torn-tail truncation, rotation, member offsets, garbage-tail tolerance, `--fresh`, discovery, safe names |
| `test_fees.py` | 7 | 0.00s | Polymarket maker-free, taker formula, curve peak at 50c, fee-free market, bps venues, overrides, description |
| `test_backtest.py` | 6 | 0.06s | both legs merge to $1.00, the one-sided mid-mark illusion asserts $0.50 of fake profit, no fill without queue consumption, no quotes without edge, resolved/unresolved markouts, passive-mm fees |
| `test_analyse.py` | 5 | 0.03s | complete-set check, fee accounting, spread/depth per symbol, trade-flow attribution, rendering |
| `test_venues.py` | 13 | 0.00s | Hyperliquid l2Book/trades/subscription/cap, OKX snapshot/update/pong/trades, Polymarket book/price_change/last_trade_price/tick_change/bare-object, Binance symbol normalisation/URL/trade side |
| `test_synth.py` | 11 | 0.05s | first record is a valid uncrossed snapshot, same seed is byte-identical (timestamps excluded), different seed moves the book, per-symbol paths, contiguous `seq`/`prev_seq`, deltas carry only changed levels, trade prints inside the book, funding stamped, periodic snapshots, depth respected, **replay rebuilds exactly the generator's own book** |
| `test_config.py` | 10 | 0.01s | missing/invalid config errors, fee values must be numeric, unknown top-level **and fee** keys reported, precedence CLI > config > venue default, param merge where `None` does not clobber the config |
| `test_funding.py` | 5 | 0.01s | long pays / short receives sign convention, funding off by default, accrual on open positions at the recorded rate, zero rate charges nothing, realisable equity still reconciles |
| `test_audit.py` | 7 | 0.02s | clean recording has no issues, torn tail flagged while earlier records still count, unverified deltas, early/out-of-order updates, an unresolved hole poisons the symbol, missing meta.json, JSON-serialisable output |

## Integration tests (14, 13 run by default)

Real `python -m obrec` subprocesses, real files on disk, the deterministic `synth` feed.
No mocks of the code under test.

| test | what it proves |
|---|---|
| `test_record_writes_partitions_meta_and_summary` | a recording produces part files, `meta.json` marked synthetic, and a run summary |
| `test_list_shows_the_partition` | discovery works from the data root |
| `test_verify_clean_recording_exits_zero` | exit 0 on clean data |
| `test_analyse_json_has_measurements` | analyse JSON has per-symbol spread/depth, replay counters, no complete-set block for a single book |
| `test_backtest_json_reports_both_valuations` | realisable, depth-walk and mid equity all present; `mid_minus_realisable` equals their difference; funding defaults to 0 |
| `test_audit_json_shape` | audit totals/signals on a fresh recording |
| `test_torn_tail_is_detected_then_repaired` | append junk to a sealed part → `verify` exits 1 with `TORN`; `verify --repair` truncates to the last complete member, records the loss, and the next `verify`/`audit` is clean |
| `test_resume_appends_to_a_new_part_after_a_sealed_run` | a second run into the same directory adds a part without corrupting the first |
| `test_config_file_changes_the_fee_schedule` | `--config` changes the fee schedule the backtest reports, and the default remains untouched |
| `test_broken_config_fails_loudly` | malformed config exits non-zero with an actionable message |
| `test_missing_data_exit_codes` | `verify` and `audit` return 2 when there is nothing to read |
| `test_worked_example_shows_the_mid_mark_illusion` | the shipped worked example ends long one leg and its mid mark is strictly better than realisable PnL — the headline honesty claim, end to end |
| `test_live_hyperliquid_records_and_verifies` | **skipped** unless `OBREC_LIVE=1`: records 6 s of real Hyperliquid BTC, then verifies and audits it |
| `test_record_...` fixture setup | module-scoped 1.2 s recording reused by four tests |

## What the suite protects

* **Fill honesty** — an order never fills without a print that consumes the queue ahead of
  it (or a print through the price), and the naive-touch counterfactual is counted but never
  used for PnL.
* **Valuation honesty** — positions are marked at the bid/ask you could trade with, and the
  mid mark is always printed beside it. The one-sided complete-set case asserts the exact
  dollar amount of the mid-mark illusion.
* **Gap behaviour** — a hole marks the symbol stale, replay stops emitting book events, and
  the backtester cancels quotes; the audit reports it.
* **Crash safety** — a torn gzip member is detected, can be repaired, and never takes earlier
  records with it. A torn tail that decodes to junk bytes is also handled.
* **Determinism** — the synthetic feed replays to the same book it generated, and identical
  seeds produce identical records.

## Bugs the new tests found (and fixed)

1. **`iter_records` crashed on a torn member that decoded to junk.** `gzip` raised
   `UnicodeDecodeError` while reading the truncated member, and the recovery path only
   caught `EOFError`/`zlib.error`/`OSError`. Every reader (`verify`, `audit`, `analyse`,
   `backtest`) would have died on that file instead of returning the records before the tear.
2. **`audit` reported no stale symbols.** It read `BookSync.stats.stale` (a count of dropped
   updates) instead of the replayer's own stale flag, so a symbol poisoned by a hole looked
   healthy.
3. **Config validation accepted `"fees": []`.** `raw.get("fees") or {}` turned an empty list
   into an empty dict, so a wrong-shaped config silently became "no overrides".
4. **`verify` claimed torn tails were "truncated on resume".** That is only true for unsealed
   parts; a sealed part damaged later is never reopened. `obrec verify --repair` now does it
   explicitly and records the loss in the manifest.
5. **A typo inside `"fees"` was ignored.** `{"fees": {"mker_bps": 9}}` looked valid and
   silently applied no fee override; unknown fee keys are now reported by name and dropped.
6. **`audit` exited 0 on torn data** while printing `FAIL`. It now returns 1 for a torn
   tail (0 clean, 2 nothing found), like `verify`.

## What is *not* covered

* **Real venues in the default run.** The live test is opt-in (`make test-live`), so CI never
  depends on an exchange being reachable. The four venue parsers are unit-tested against
  captured message shapes, not against a socket.
* **Kernel-level crashes.** Torn members are simulated by appending junk and by truncation;
  no `kill -9` during a write is exercised.
* **Latency and packet loss.** There is no network model, so nothing here validates the
  (already documented) fact that real orders arrive after the recorded book state.
* **Coverage percentage.** No `coverage.py` run is reported; the claims above are behavioural,
  not line-coverage claims.
* **Floats vs `Decimal`.** PnL is float; the suite asserts within `pytest.approx`, not exact
  decimal arithmetic.

## Reproducing

```bash
make install-dev      # deps + pytest
make test             # functional + integration (113 passed, 1 skipped)
make test-unit        # functional only
make test-integration # CLI end-to-end only
make test-report      # the table above, regenerated
OBREC_LIVE=1 make test-live   # 6 s of real Hyperliquid BTC
```
