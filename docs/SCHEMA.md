# On-disk schema

## Layout

```
data/
  <venue>/                         e.g. polymarket, binance, okx, hyperliquid
    meta.json                      instrument metadata (written once per run)
    _runs/run-<epoch_ms>.json      one run summary per recording
    <symbol>/                      BTC, BTCUSDT, BTC-USDT, or a Polymarket token id
      meta.json                    outcome label, sibling token, tick, fees
      <YYYY-MM-DD>/                UTC date partition
        manifest.json              per-part record/byte counts, seal state
        part-000000.jsonl.gz       append-only
        part-000001.jsonl.gz
```

`meta.json` is written next to the symbol directory, and the run summaries live
under `<venue>/_runs/`. `obrec list` prints the whole tree; `obrec verify`
checks every part file for a torn tail.

## Record fields

Every line is one JSON object. These keys are always present:

| key | type | meaning |
|---|---|---|
| `type` | string | `snapshot` / `delta` / `trade` / `status` / `heartbeat` |
| `ts_recv_ms` | int | local clock when the message was parsed (ms since epoch) |
| `ts_exchange_ms` | int \| null | venue timestamp, when the venue provides one |
| `venue` | string | `polymarket`, `binance`, `okx`, `hyperliquid` |
| `symbol` | string | instrument or token id |
| `bids` | `[[price, size], ...]` | see semantics below |
| `asks` | `[[price, size], ...]` | see semantics below |
| `last` | float \| null | last trade price known at write time |
| `funding` | float \| null | funding rate, only on venues/instruments that have one |

Optional keys, present only when they carry information:

| key | on | meaning |
|---|---|---|
| `mode` | `poll` only | `poll` marks a REST-sampled record. Absent means websocket. |
| `depth` | snapshot/delta | levels per side that were kept |
| `seq` | snapshot/delta | venue sequence (update id / seqId), if any |
| `prev_seq` | delta | the sequence this update chains from |
| `seq_break` | delta | the writer detected a break while emitting this record |
| `market` | Polymarket | condition id |
| `outcome` | Polymarket | `Yes` / `No` label for this token |
| `pair_token` | Polymarket | the sibling token id |
| `trades` | trade | `[{ts, px, sz, side}]`, `side` is the **aggressor** |
| `note` | status | human-readable reason (connect / reconnect / resync) |
| `stats` | heartbeat | live counters |

## `bids` / `asks` semantics per record type

* **`snapshot`** — the whole book, **best level first**, truncated to `--depth`.
  Bids descending, asks ascending.
* **`delta`** — **only the levels that changed**. A `size` of `0` means *remove
  this level*. Deltas may reference levels outside `--depth`; replay applies
  them and then trims to the top `depth`, which is safe because a level outside
  the top `depth` can never change the top `depth`.
* **`trade`** — both arrays empty; the prints live in `trades`.
* **`status` / `heartbeat`** — both arrays empty.

## Example lines

A snapshot from OKX (abridged):

```json
{"type":"snapshot","ts_recv_ms":1796736817614,"ts_exchange_ms":1796736817500,
 "venue":"okx","symbol":"BTC-USDT","bids":[[47423.0,0.284322]],
 "asks":[[47424.1,0.137]],"last":47423.5,"funding":null,"depth":50,"seq":86603195589}
```

A delta from Binance:

```json
{"type":"delta","ts_recv_ms":1796736817714,"ts_exchange_ms":1796736817614,
 "venue":"binance","symbol":"BTCUSDT","bids":[[47435.62,0.49612],[47434.94,0.0]],
 "asks":[[47435.63,1.2]],"last":47435.0,"funding":null,"depth":50,
 "seq":104889858803,"prev_seq":104889858766}
```

A Polymarket print:

```json
{"type":"trade","ts_recv_ms":1796736783548,"ts_exchange_ms":1796736783548,
 "venue":"polymarket","symbol":"551150…9123","bids":[],"asks":[],"last":0.035,
 "funding":null,"market":"0x5db9…6846","outcome":"Yes","pair_token":"191083…9241",
 "trades":[{"ts":1796736783548,"px":0.035,"sz":120.0,"side":"sell"}]}
```

## Compression and recovery

Each `part-*.jsonl.gz` is a sequence of **complete gzip members**, one per
flush (a few hundred records, or on rotation/seal). Concatenated members are
valid gzip, so `gzip -dc`, `zcat` and Python's `gzip` all read the file
normally.

Recovery on restart:

1. the newest part is opened only if it is **not sealed** in the manifest;
2. the file is walked member by member with `zlib`; `scan_gz_file` returns the
   byte offset just past the last *complete* member;
3. anything after that offset was an interrupted write and is truncated;
4. new members are appended at that offset.

So a crash can lose at most the records in the one in-flight batch. It can
never corrupt earlier data and can never duplicate a record. `manifest.json`
records `recoveries` and `torn_bytes_dropped` so the loss is measurable, and the
run summary reports both.

## Reading it back

```python
from obrec.storage import expand_paths, iter_records
for path in expand_paths("data/binance/BTCUSDT"):
    for rec in iter_records(path):      # tolerates a torn tail
        ...
```

Or let the tool do it, which is what `analyse` and `backtest` do:

```python
from obrec.replay import Replayer, build_sources
for ev in Replayer(build_sources("data/binance/BTCUSDT"), depth=50).events():
    print(ev.kind, ev.ts_ms, ev.book.best_bid, ev.book.best_ask)
```
