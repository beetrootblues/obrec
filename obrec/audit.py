"""``obrec audit``: one pass that says how much to trust a recording.

``verify`` answers "is every gzip member complete?". ``audit`` answers the
next question: "what is actually inside, and what is missing?" — record mix,
time coverage, sequence gaps, unverified deltas, torn tails, and whether the
``meta.json`` needed by analyse/backtest is there.

Numbers are counted from the files; nothing here is estimated.
"""

from __future__ import annotations

from pathlib import Path

from .replay import Replayer, build_sources, display_name
from .storage import discover, iter_records, scan_gz_file


def audit(path: str) -> dict:
    """Walk a recording and return a JSON-serialisable quality summary."""
    parts = discover(path)
    rows: list[dict] = []
    totals = {
        "partitions": 0, "files": 0, "records": 0, "bytes": 0,
        "torn_files": 0, "torn_bytes": 0,
    }

    for part in parts:
        records = size = torn = torn_files = 0
        first_ts = last_ts = None
        for f in part.files:
            good, _members = scan_gz_file(f)
            fsize = f.stat().st_size
            size += fsize
            if good < fsize:
                torn += fsize - good
                torn_files += 1
            for rec in iter_records(f):
                records += 1
                ts = int(rec.get("ts_recv_ms") or 0)
                if ts:
                    first_ts = ts if first_ts is None else min(first_ts, ts)
                    last_ts = ts if last_ts is None else max(last_ts, ts)
        meta_path = Path(part.dir).parent / "meta.json"
        rows.append({
            "venue": part.venue,
            "symbol": part.symbol,
            "date": part.date,
            "files": len(part.files),
            "records": records,
            "bytes": size,
            "torn_bytes": torn,
            "torn_files": torn_files,
            "meta": meta_path.is_file(),
            "first_ts_ms": first_ts,
            "last_ts_ms": last_ts,
            "coverage_s": round((last_ts - first_ts) / 1000.0, 3)
            if first_ts and last_ts else 0.0,
        })
        totals["partitions"] += 1
        totals["files"] += len(part.files)
        totals["records"] += records
        totals["bytes"] += size
        totals["torn_files"] += torn_files
        totals["torn_bytes"] += torn

    signals = {
        "snapshots": 0, "deltas": 0, "trades": 0, "gaps": 0,
        "sequence_breaks": 0, "unverified_deltas": 0, "stale_symbols": [],
    }
    if parts:
        replayer = Replayer(build_sources(path), depth=50)
        for _ev in replayer.events():  # one forward pass, same code as backtest
            pass
        stats = replayer.stats
        signals.update({
            "snapshots": stats.snapshots,
            "deltas": stats.deltas,
            "trades": stats.trades,
            # gaps = holes that poisoned the book; sequence_breaks also counts
            # early/out-of-order updates that were buffered and later filled.
            "gaps": stats.gaps,
            "sequence_breaks": sum(
                d.get("gaps_total", 0) for d in stats.per_symbol.values()
            ),
            "unverified_deltas": stats.unverified_deltas,
            # replay marks a symbol stale on a hole and only a fresh snapshot
            # clears it, so this is "ended in an unproven state"
            "stale_symbols": sorted(
                sym for sym, flag in replayer.stale.items() if flag
            ),
        })

    issues: list[str] = []
    if totals["torn_files"]:
        issues.append(
            f"{totals['torn_files']} part file(s) end in a torn gzip member "
            f"({totals['torn_bytes']:,} bytes); the tail is lost, earlier "
            f"records are intact, and resuming truncates it"
        )
    missing_meta = [r for r in rows if not r["meta"]]
    if missing_meta:
        issues.append(
            f"{len(missing_meta)} partition(s) have no meta.json, so fee tier, "
            f"tick size and pair structure cannot be recovered"
        )
    if signals["gaps"]:
        issues.append(
            f"{signals['gaps']} unresolved sequence gap(s): replay marks those "
            f"symbols stale and the backtester cancels quotes on them"
        )
    elif signals["sequence_breaks"]:
        issues.append(
            f"{signals['sequence_breaks']} non-contiguous sequence update(s): "
            f"buffered as out-of-order, or forced a resync"
        )
    if signals["unverified_deltas"]:
        issues.append(
            f"{signals['unverified_deltas']} unverified delta(s) carry no "
            f"sequence number (continuity unproven, e.g. Polymarket)"
        )

    return {
        "path": str(path),
        "partitions": rows,
        "totals": totals,
        "signals": signals,
        "issues": issues,
        "ok": totals["torn_files"] == 0,
    }


def render(result: dict) -> str:
    L: list[str] = []
    add = L.append
    t = result["totals"]
    add("")
    add("=" * 78)
    add("  AUDIT  " + result["path"])
    add("=" * 78)
    if not result["partitions"]:
        add("  no recorded partitions found")
        add("")
        return "\n".join(L)

    add(f"  partitions   {t['partitions']:,}   files {t['files']:,}   "
        f"records {t['records']:,}   bytes {t['bytes']:,}")
    add(f"  torn tails   {t['torn_files']:,} file(s), {t['torn_bytes']:,} bytes")
    add("")
    add(f"  {'venue':<13}{'symbol':<22}{'date':<12}{'records':>9}{'cover':>9}"
        f"{'torn':>7}  meta")
    for r in result["partitions"]:
        add(f"  {r['venue']:<13}{display_name(r['symbol']):<22}{r['date']:<12}"
            f"{r['records']:>9,}{r['coverage_s']:>8.1f}s"
            f"{r['torn_bytes']:>7,}  {'yes' if r['meta'] else 'MISSING'}")
    add("")
    s = result["signals"]
    add("  DATA QUALITY")
    add(f"    snapshots            {s['snapshots']:,}")
    add(f"    deltas               {s['deltas']:,}"
        f"   (unverified: {s['unverified_deltas']:,})")
    add(f"    trade prints         {s['trades']:,}")
    add(f"    sequence gaps        {s['gaps']:,}"
        f"   (non-contiguous updates: {s['sequence_breaks']:,})")
    if s["stale_symbols"]:
        add(f"    stale at end         {', '.join(display_name(x) for x in s['stale_symbols'])}")
    add("")
    if result["issues"]:
        add("  ISSUES")
        for issue in result["issues"]:
            add(f"    - {issue}")
    else:
        add("  ISSUES              none")
    add("")
    add("  OK: nothing torn" if result["ok"] else "  FAIL: torn data present")
    add("=" * 78)
    add("")
    return "\n".join(L)
