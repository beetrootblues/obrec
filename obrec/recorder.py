"""The recorder: run a feed for a fixed duration and append to disk.

The feed runs in a pump task and drops records into a queue; the writer side
pulls from the queue with a timeout, which is what makes heartbeats and the
deadline possible without ever cancelling the feed's ``async for`` (cancelling
an async generator's ``__anext__`` destroys the generator, so a naive
``wait_for(agen.__anext__())`` would silently end the recording).
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from .models import (
    TYPE_DELTA,
    TYPE_HEARTBEAT,
    TYPE_SNAPSHOT,
    TYPE_STATUS,
    TYPE_TRADE,
    now_ms,
)
from .stats import RunStats
from .storage import PartitionWriter, safe_name
from .venues import build_feed


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def parse_duration(text: str | float | int | None, default: float = 60.0) -> float:
    """Accept ``90``, ``90s``, ``5m``, ``1h30m``, ``0.5h``."""
    if text is None:
        return default
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).strip().lower().replace(" ", "")
    if not s:
        return default
    try:
        return float(s)
    except ValueError:
        pass
    total, num = 0.0, ""
    for ch in s:
        if ch.isdigit() or ch == ".":
            num += ch
        elif ch in "smh":
            if not num:
                raise ValueError(f"bad duration {text!r}")
            total += float(num) * {"s": 1, "m": 60, "h": 3600}[ch]
            num = ""
        else:
            raise ValueError(f"bad duration {text!r}")
    if num:
        total += float(num)          # a bare trailing number means seconds
    return total or default


# --------------------------------------------------------------------------- #
# main loop
# --------------------------------------------------------------------------- #


async def record(
    venue: str,
    symbol: str,
    *,
    depth: int = 50,
    duration: float = 60.0,
    out: str = "data",
    mode: str = "ws",
    trades: bool = True,
    poll_interval: float = 1.0,
    rotate_mb: int = 256,
    heartbeat_s: float = 10.0,
    stats_every: float = 30.0,
    summary_json: str | None = None,
    fresh: bool = False,
    quiet: bool = False,
    snapshot_every: float = 0.0,
) -> tuple[RunStats, dict[str, PartitionWriter]]:
    feed = await build_feed(
        venue, symbol, depth, mode=mode, trades=trades, poll_interval=poll_interval
    )

    started_ms = now_ms()
    stats = RunStats(
        venue=feed.venue,
        symbols=list(feed.symbols),
        depth=feed.depth,
        mode=mode,
        trades_enabled=trades,
        started_ms=started_ms,
    )
    if feed.max_depth is not None and depth > feed.max_depth:
        stats.notes.append(f"requested depth {depth} capped to {feed.max_depth} by the venue")
    if mode == "poll":
        stats.notes.append(
            "POLL MODE: REST snapshots miss intra-interval queue changes; "
            "fill modelling built on this data is optimistic by construction"
        )

    # Instrument metadata next to the data, so analyse/backtest recover the fee
    # schedule, tick size and pair structure without touching the network.
    meta = dict(feed.describe())
    meta.update({
        "created_ms": started_ms,
        "mode": mode,
        "fees": feed.meta.get("fees") or {},
        "tick_size": feed.meta.get("tick_size"),
        "slug": feed.meta.get("slug"),
        "question": feed.meta.get("question"),
        "condition_id": feed.meta.get("market"),
        "outcomes": feed.meta.get("outcomes") or {},
        "pairs": feed.meta.get("pairs") or {},
        "neg_risk": feed.meta.get("neg_risk"),
    })

    writers: dict[str, PartitionWriter] = {}
    for sym in feed.symbols:
        writers[sym] = PartitionWriter(
            out, feed.venue, sym, rotate_bytes=rotate_mb * 1024 * 1024, fresh=fresh
        )
        sdir = Path(out) / safe_name(feed.venue) / safe_name(sym)
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "meta.json").write_text(json.dumps(dict(meta, symbol=sym), indent=2))

    queue: asyncio.Queue = asyncio.Queue(maxsize=50_000)

    async def pump() -> None:
        try:
            async for rec in feed.stream():
                await queue.put(rec)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced as a status record
            await queue.put(("pump-error", exc))

    def heartbeat() -> None:
        hb = {
            "type": TYPE_HEARTBEAT,
            "ts_recv_ms": now_ms(),
            "venue": feed.venue,
            "symbol": "",
            "bids": [],
            "asks": [],
            "last": None,
            "funding": feed._funding,
            "stats": {
                "messages": stats.messages,
                "seq_gaps": stats.seq_gaps,
                "resyncs": stats.resyncs,
                "bytes": sum(w.bytes_written for w in writers.values()),
                "reconnects": feed.reconnects,
            },
        }
        for sym, w in writers.items():
            w.write(dict(hb, symbol=sym))

    end = time.monotonic() + duration
    last_recv_ms = now_ms()
    next_hb = time.monotonic() + heartbeat_s
    next_stats = time.monotonic() + stats_every if not quiet else float("inf")
    next_snap = time.monotonic() + snapshot_every if snapshot_every > 0 else float("inf")

    task = asyncio.create_task(pump(), name="obrec-pump")
    loop_end_ms: int | None = None
    try:
        while True:
            now = time.monotonic()
            if now >= end:
                loop_end_ms = now_ms()
                break
            timeout = min(end - now, max(0.05, next_hb - now),
                          max(0.05, next_snap - now),
                          max(0.05, next_stats - now))
            try:
                item = await asyncio.wait_for(queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                now = time.monotonic()
                if now >= next_snap:
                    next_snap = now + snapshot_every
                    try:
                        async for fresh_rec in feed.resnapshot():
                            stats.messages += 1
                            stats.by_type[fresh_rec.type] += 1
                            stats.by_symbol[fresh_rec.symbol] += 1
                            writers[fresh_rec.symbol].write(fresh_rec.to_dict())
                    except Exception as exc:  # noqa: BLE001 - refresh is best effort
                        stats.notes.append(f"resnapshot failed: {type(exc).__name__}: {exc}")
                if time.monotonic() >= next_hb:
                    heartbeat()
                    next_hb = time.monotonic() + heartbeat_s
                if time.monotonic() >= next_stats:
                    _progress(stats, writers)
                    next_stats = time.monotonic() + stats_every
                continue

            if isinstance(item, tuple) and item and item[0] == "pump-error":
                stats.notes.append(f"feed stopped: {item[1]!r}")
                loop_end_ms = now_ms()
                break

            rec = item
            stats.messages += 1
            stats.by_type[rec.type] += 1
            stats.by_symbol[rec.symbol] += 1

            if rec.type == TYPE_DELTA:
                if rec.seq is None:
                    stats.unverified_deltas += 1
                if rec.seq_break:
                    stats.seq_breaks += 1
            elif rec.type == TYPE_STATUS:
                note = rec.note or ""
                if note.startswith("reconnect"):
                    stats.reconnects = feed.reconnects
                elif note.startswith("resync"):
                    stats.resyncs += 1

            delta_ms = rec.ts_recv_ms - last_recv_ms
            if delta_ms > stats.silence_threshold_ms:
                stats.silences += 1
                stats.longest_silence_ms = max(stats.longest_silence_ms, delta_ms)
            last_recv_ms = rec.ts_recv_ms

            w = writers.get(rec.symbol)
            if w is not None:
                w.write(rec.to_dict())

            now = time.monotonic()
            if now >= next_snap:
                next_snap = now + snapshot_every
                try:
                    async for fresh_rec in feed.resnapshot():
                        stats.messages += 1
                        stats.by_type[fresh_rec.type] += 1
                        stats.by_symbol[fresh_rec.symbol] += 1
                        writers[fresh_rec.symbol].write(fresh_rec.to_dict())
                except Exception as exc:  # noqa: BLE001
                    stats.notes.append(f"resnapshot failed: {type(exc).__name__}: {exc}")
            if now >= next_hb:
                heartbeat()
                next_hb = now + heartbeat_s
            if now >= next_stats:
                _progress(stats, writers)
                next_stats = now + stats_every
    finally:
        task.cancel()
        try:
            # Never let a wedged socket close stall the end of a recording.
            await asyncio.wait({task}, timeout=1.0)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):  # noqa: BLE001
            pass
        heartbeat()
        for w in writers.values():
            w.seal()

    # The recording window ends when the loop stops, not when the socket
    # finally finishes closing.
    stats.ended_ms = loop_end_ms or now_ms()
    stats.records_written = sum(w.records_written for w in writers.values())
    stats.bytes_written = sum(w.bytes_written for w in writers.values())
    stats.parts = sum(w.parts_opened for w in writers.values())
    stats.recoveries = sum(w.recoveries for w in writers.values())
    stats.torn_bytes_dropped = sum(w.torn_bytes_dropped for w in writers.values())
    stats.resumed = any(w._resumed for w in writers.values())

    summary = stats.summary()
    run_dir = Path(out) / safe_name(feed.venue) / "_runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    run_file = run_dir / f"run-{started_ms}.json"
    run_file.write_text(json.dumps(summary, indent=2))
    stats.run_dir = str(run_file)
    if summary_json:
        Path(summary_json).parent.mkdir(parents=True, exist_ok=True)
        Path(summary_json).write_text(json.dumps(summary, indent=2))

    return stats, writers


def _progress(stats: RunStats, writers: dict[str, PartitionWriter]) -> None:
    written = sum(w.bytes_written for w in writers.values())
    records = sum(w.records_written for w in writers.values())
    print(
        f"[{time.strftime('%H:%M:%S')}] {stats.duration_s:6.1f}s  "
        f"msgs={stats.messages:>7,}  gaps={stats.seq_gaps:<3} "
        f"rec={records:>7,}  disk={written / 1024:8.1f} KiB",
        flush=True,
    )
