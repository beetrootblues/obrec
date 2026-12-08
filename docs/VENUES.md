# Venue notes

All endpoints below are **public and read-only**. No key, token, signature or
account is used anywhere in this project, and no code path sends an order.

## Hyperliquid

* WS `wss://api.hyperliquid.xyz/ws`
* Subscribe `{"type":"l2Book","coin":"BTC","fast":true}` and
  `{"type":"trades","coin":"BTC"}`.
* **`fast: true` is required.** Without it Hyperliquid pushes `l2Book` only when
  the *aggregated* top of book changes: measured at 1 message in 10 s on BTC.
  With `fast: true` we measured 20 messages in 10 s, which is a usable feed.
* Each `l2Book` message is a **complete 20-level snapshot**. There are no diffs
  and no sequence numbers, so `seq` is absent and gaps cannot be detected; the
  idle watchdog is the only failure detector. Records are `type: "snapshot"`.
* Levels arrive as `{"px": "...", "sz": "...", "n": ...}`; `models.sort_book`
  accepts both dicts and arrays.
* Trades: `side` is the aggressor side, `"B"` = buy.
* Funding: REST `POST /info {"type":"metaAndAssetCtxs"}`, polled every 60 s and
  stamped onto records as `funding`.
* Depth is capped at 20; requesting more is reported in the run summary.

## Binance (spot)

* REST `https://data-api.binance.vision`, WS `wss://data-stream.binance.vision`.
  These are the official market-data-only hosts. `api.binance.com` was
  geo-restricted from the development host; these were not, and they serve the
  same public data.
* Streams: `<symbol>@depth@100ms` and `<symbol>@trade` in one combined stream.
* The diff stream must be seamed to a REST snapshot:

  ```
  U  first update id in this event
  u  final update id in this event
  lastUpdateId  from GET /api/v3/depth
  ```

  1. drop events with `u <= lastUpdateId` (they predate the snapshot);
  2. the first surviving event must satisfy `U <= lastUpdateId + 1 <= u`;
  3. afterwards `U == previous_u + 1`;
  4. any violation re-snapshots and is counted as a gap.
* The first applied delta is emitted with `prev_seq = lastUpdateId` so replay
  chains it to the snapshot instead of seeing a phantom hole.
* Trades: `m` (isBuyerMaker) `true` means the buyer was the maker, so the
  **aggressor sold**.
* Spot only, so no funding.

## OKX

* WS `wss://ws.okx.com:443/ws/v5/public` (port 8443 is being retired by OKX).
* Subscribe `books` (400-level snapshot then `update`s) and `trades`.
* `seqId` / `prevSeqId` give hard continuity. `prevSeqId == -1` on the snapshot
  means "no previous", and is stored as `null`.
* Level arrays are 4-tuples `[px, sz, deprecated, n]`; only the first two are
  used. A `sz` of `0` removes the level.
* The connection must be kept warm: a text `"ping"` every 20 s, answered with
  `"pong"` (which is not JSON and is ignored).
* Trades: `side` is the **taker** side.
* Funding for `-SWAP` instruments from
  `GET /api/v5/public/funding-rate?instId=...`.

## Polymarket

* WS `wss://ws-subscriptions-clob.polymarket.com/ws/market`
* Subscribe `{"assets_ids":["<token>","<token>"],"type":"market"}` — one
  connection covers both legs of a market.
* Message types:
  * `book` — full snapshot. **Bids arrive worst-first**; they are re-sorted.
  * `price_change` — a list of level changes, each with `asset_id`, `price`,
    `size`, `side` (`BUY` = bid level, `SELL` = ask level, `size 0` = remove).
    Split per asset into separate delta records.
  * `last_trade_price` — a print. Sparse on quiet markets.
  * `tick_size_change` — stored as a `status` record.
* **No sequence numbers.** Continuity cannot be proven; deltas are applied and
  counted as *unverified*.
* `--snapshot-every N` fetches a REST book for each token every N seconds and
  writes it as a snapshot with `note: "periodic_resnapshot(rest)"`. This is safe
  here precisely because there is no diff seam to break, and it bounds drift.
* Resolution: `--symbol` accepts a token id, a `yes,no` pair, or a market slug
  (resolved via the Gamma API). Fees, tick size and outcome labels are read from
  the CLOB market object into `meta.json`.
* Fees: `fee = shares × rate × p × (1−p)`, **takers only, makers never**.
  The market's `maker_base_fee` / `taker_base_fee` are read at record time;
  override with `--poly-fee-rate`.

---

## Adding a venue

Create `obrec/venues/<name>.py`:

```python
from ..models import Record, now_ms, px
from .base import Feed

class MyVenueFeed(Feed):
    venue = "myvenue"
    supports_trades = True
    has_sequence = True          # pass seq= / prev_seq= if the venue has them
    max_depth = 200              # None if the venue streams the full book
    idle_timeout = 20.0
    has_funding = False

    def __init__(self, symbols, depth=50, *, trades=True, poll_interval=1.0, meta=None):
        super().__init__(symbols, depth, trades=trades,
                         poll_interval=poll_interval, meta=meta)

    async def _session(self):
        async with websockets.connect(URL, ping_interval=20) as ws:
            await ws.send(json.dumps(self._subscribe()))
            while True:
                msg = json.loads(await ws.recv())
                if msg["t"] == "snapshot":
                    yield self.snapshot(msg["bids"], msg["asks"],
                                        seq=msg["seq"], ts_exchange_ms=msg["ts"])
                elif msg["t"] == "delta":
                    yield self.delta(msg["bids"], msg["asks"],
                                     seq=msg["seq"], prev_seq=msg["prev"])
                elif msg["t"] == "trade":
                    yield self.trade(px(msg["px"]), px(msg["sz"]), msg["side"],
                                     ts_exchange_ms=msg["ts"])
```

Then register it:

```python
# obrec/venues/__init__.py
FEEDS = {..., "myvenue": MyVenueFeed}
VENUE_INFO = {..., "myvenue": {...}}   # shown by `obrec venues`
```

The base class supplies reconnects with backoff, idle watchdogs, funding polls,
status records and the record constructors. If your venue has sequence numbers,
`BookSync` gives you gap detection and out-of-order buffering for free; if it
does not, leave `seq=None` and the deltas will be counted as unverified rather
than silently trusted.
