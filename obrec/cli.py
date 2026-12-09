"""``obrec`` command line entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from pathlib import Path

from . import __version__
from .analyse import DEFAULT_BANDS, analyse, render as render_analysis, write_json
from .audit import audit, render as render_audit
from .backtest import STRATEGIES, render as render_backtest, run_backtest
from .config import fee_default, load_config, merge_params
from .fees import VENUE_FEES
from .recorder import parse_duration, record
from .replay import build_sources, display_name
from .storage import (
    MANIFEST,
    Manifest,
    count_records,
    discover,
    iter_records,
    scan_gz_file,
)
from .venues import FEEDS, VENUE_INFO


# --------------------------------------------------------------------------- #
# record
# --------------------------------------------------------------------------- #


def cmd_record(args) -> int:
    duration = parse_duration(args.duration, 60.0)
    try:
        stats, _ = asyncio.run(_record_async(args, duration))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    print(stats.render())
    return 0


async def _record_async(args, duration):
    return await record(
        args.venue,
        args.symbol,
        depth=args.depth,
        duration=duration,
        out=args.out,
        mode=args.mode,
        trades=not args.no_trades,
        poll_interval=args.poll_interval,
        rotate_mb=args.rotate_mb,
        heartbeat_s=args.heartbeat,
        stats_every=args.stats_every,
        summary_json=args.summary_json,
        fresh=args.fresh,
        quiet=args.quiet,
        snapshot_every=args.snapshot_every,
    )


# --------------------------------------------------------------------------- #
# analyse
# --------------------------------------------------------------------------- #


def cmd_analyse(args) -> int:
    cfg = load_config(args.config)
    _warn_unknown(cfg)
    bands = tuple(float(b) for b in args.bands.split(",")) if args.bands else DEFAULT_BANDS
    result = analyse(
        args.path,
        depth=args.depth,
        bands=bands,
        maker_bps=fee_default(args.maker_fee_bps, cfg, "maker_bps"),
        taker_bps=fee_default(args.taker_fee_bps, cfg, "taker_bps"),
        poly_rate=fee_default(args.poly_fee_rate, cfg, "poly_rate"),
        top_levels=args.top_levels,
    )
    print(render_analysis(result))
    if args.json:
        write_json(result, args.json)
        print(f"json written to {args.json}")
    return 0


# --------------------------------------------------------------------------- #
# backtest
# --------------------------------------------------------------------------- #


def cmd_backtest(args) -> int:
    cfg = load_config(args.config)
    _warn_unknown(cfg)
    params = {
        "size": args.size,
        "improve_ticks": args.improve_ticks,
        "edge_floor": args.edge_floor,
        "max_inventory": args.max_inventory,
        "max_sets": args.max_sets,
    }
    if args.params:
        for item in args.params.split(","):
            if not item.strip():
                continue
            k, _, v = item.partition("=")
            try:
                params[k.strip()] = float(v) if "." in v else int(v)
            except ValueError:
                params[k.strip()] = v.strip()
    params = merge_params(cfg, params)
    strategy = args.strategy or cfg["strategy"] or "complete-set"

    result = run_backtest(
        args.path,
        strategy_name=strategy,
        params=params,
        maker_bps=fee_default(args.maker_fee_bps, cfg, "maker_bps"),
        taker_bps=fee_default(args.taker_fee_bps, cfg, "taker_bps"),
        poly_rate=fee_default(args.poly_fee_rate, cfg, "poly_rate"),
        depth=args.depth,
        evidence=args.evidence,
        queue_share=args.queue_share,
        funding_interval_s=parse_duration(args.funding_interval, 0.0),
    )
    print(render_backtest(result))
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(_result_dict(result), indent=2))
        print(f"json written to {args.json}")
    return 0


def _result_dict(r) -> dict:
    return {
        "venue": r.venue,
        "symbols": r.symbols,
        "strategy": r.strategy,
        "params": r.params,
        "duration_s": r.duration_s,
        "fills": len(r.fills),
        "cash": r.portfolio.cash,
        "fees_paid": r.portfolio.fees_paid,
        "funding_paid": r.funding_paid,
        "funding_events": r.funding_events,
        "funding_interval_s": r.funding_interval_s,
        "realised": r.portfolio.realised,
        "equity_realisable": r.equity_realisable,
        "equity_walk": r.equity_walk,
        "equity_mid": r.equity_mid,
        "mid_minus_realisable": r.equity_mid - r.equity_realisable,
        "max_drawdown": r.max_drawdown,
        "positions": [
            {"symbol": m.symbol, "qty": m.qty, "avg": m.avg, "bid": m.bid,
             "ask": m.ask, "realisable": m.realisable, "mid_value": m.mid_value,
             "walk_realisable": m.walk_realisable, "depth_short": m.depth_short}
            for m in r.marks
        ],
        "markouts": {str(h): {"n": m.n, "mean_bps": m.mean_bps,
                              "median_bps": m.median_bps,
                              "pct_adverse": m.pct_adverse}
                     for h, m in r.markouts.items()},
        "diagnostics": r.diagnostics,
        "strategy_notes": r.strategy_notes,
        "data_quality": r.data_quality,
        "unresolved_markouts": r.unresolved_markouts,
        "fees": r.fee_description,
    }


# --------------------------------------------------------------------------- #
# venues / info / verify
# --------------------------------------------------------------------------- #


def cmd_venues(args) -> int:
    print("\n  supported venues (public read-only market data only)\n")
    for name, cls in FEEDS.items():
        info = VENUE_INFO[name]
        print(f"  {name}")
        for k, v in info.items():
            print(f"      {k:<14}{v}")
        print(f"      {'default fees':<14}"
              f"maker {VENUE_FEES.get(name, {}).get('maker_bps', 0):g} bps, "
              f"taker {VENUE_FEES.get(name, {}).get('taker_bps', 0):g} bps"
              + ("  (Polymarket: price-shaped taker fee, makers free)"
                 if name == "polymarket" else ""))
        print()
    print("  strategies: " + ", ".join(STRATEGIES))
    print()
    return 0


def cmd_verify(args) -> int:
    """Check that every recorded partition is readable and count torn tails.

    ``--repair`` truncates a torn tail back to the last complete gzip member
    and records the loss in the partition manifest. Resuming a recording only
    truncates parts it is allowed to append to (unsealed ones), so a sealed
    part damaged later needs this.

    Exit codes: 0 = all clean (or repaired), 1 = at least one torn tail,
    2 = nothing found.
    """
    total_files = total_records = total_bytes = bad = repaired = 0
    rows = []
    for part in discover(args.path):
        for f in part.files:
            good, members = scan_gz_file(f)
            size = f.stat().st_size
            torn = size - good
            if torn and args.repair:
                with open(f, "r+b") as fh:
                    fh.truncate(good)
                _note_repair(part, f.name, good, torn)
                repaired += 1
                size = good
                torn = 0
            n = sum(1 for _ in iter_records(f))
            total_files += 1
            total_records += n
            total_bytes += good
            if torn:
                bad += 1
            rows.append((str(f), n, size, torn))

    if not total_files:
        print(f"  no recorded partitions found under {args.path!r}", file=sys.stderr)
        return 2

    print(f"\n  {total_files} file(s), {total_records:,} records,"
          f" {total_bytes / 1e6:.2f} MB, {bad} with a torn tail\n")
    for path, n, size, torn in rows:
        flag = (f"  TORN {torn} bytes (records before it are intact;"
                f" --repair truncates it)") if torn else ""
        print(f"    {path:<72} {n:>8,} rec {size:>12,} B{flag}")
    print()

    if repaired:
        print(f"  repaired {repaired} file(s): torn bytes truncated, loss recorded"
              " in the manifest\n")
    if bad:
        print(f"  FAIL: {bad} of {total_files} part file(s) end in an incomplete gzip"
              " member.\n  Records before the truncation are readable; the tail was"
              " lost. Re-run with --repair to truncate it.\n", file=sys.stderr)
        return 1

    print("  OK: every part file is a complete sequence of gzip members.\n")
    return 0


def _note_repair(part, filename: str, good: int, torn: int) -> None:
    """Record a manual repair in the partition manifest."""
    mpath = part.dir / MANIFEST
    manifest = Manifest.load(mpath, part.venue, part.symbol, part.date)
    for info in manifest.parts:
        if info.file == filename:
            info.bytes = good
            info.records = count_records(part.dir / filename)
            info.sealed = True
    manifest.recoveries += 1
    manifest.torn_bytes_dropped += torn
    mpath.write_text(json.dumps(manifest.as_dict(), indent=1))


def cmd_audit(args) -> int:
    """Data-quality summary: record mix, coverage, gaps, unverified deltas.

    Exit codes: 0 = readable and nothing torn, 1 = at least one torn tail,
    2 = nothing found. Gaps and unverified deltas are reported but do not
    change the code: they are properties of the data, not corruption.
    """
    result = audit(args.path)
    print(render_audit(result))
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(result, indent=2))
        print(f"json written to {args.json}")
    if not result["partitions"]:
        return 2
    return 1 if result["totals"]["torn_files"] else 0


def cmd_list(args) -> int:
    parts = discover(args.path)
    if not parts:
        print(f"nothing under {args.path}")
        return 0
    print(f"\n  {'venue':<14}{'symbol':<24}{'date':<12}{'files':>6}{'bytes':>14}")
    for p in parts:
        size = sum(f.stat().st_size for f in p.files)
        print(f"  {p.venue:<14}{display_name(p.symbol):<24}{p.date:<12}"
              f"{len(p.files):>6}{size:>14,}")
    print()
    return 0


# --------------------------------------------------------------------------- #
# parser
# --------------------------------------------------------------------------- #


def _warn_unknown(cfg: dict) -> None:
    if cfg.get("unknown"):
        print(f"  config note: ignored unknown key(s) "
              f"{', '.join(cfg['unknown'])}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="obrec",
        description="Record, analyse and honestly backtest public order books.",
        epilog="No credentials, no API keys, no orders. Public market data only.",
    )
    p.add_argument("--version", action="version", version=f"obrec {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("record", help="record an order book to append-only JSONL.gz")
    r.add_argument("--venue", required=True, choices=sorted(FEEDS))
    r.add_argument("--symbol", required=True,
                   help="BTC / BTCUSDT / BTC-USDT / <token_id> / <yes>,<no> / <market slug>")
    r.add_argument("--depth", type=int, default=50, help="levels per side (default 50)")
    r.add_argument("--duration", default="60",
                   help="90, 90s, 5m, 1h (default 60s)")
    r.add_argument("--out", default="data", help="output root (default ./data)")
    r.add_argument("--mode", choices=["ws", "poll"], default="ws",
                   help="ws = snapshot+diff stream (default). poll = labelled REST fallback")
    r.add_argument("--poll-interval", type=float, default=1.0)
    r.add_argument("--no-trades", action="store_true", help="skip the trade-print stream")
    r.add_argument("--rotate-mb", type=int, default=256)
    r.add_argument("--heartbeat", type=float, default=10.0,
                   help="seconds between heartbeat records")
    r.add_argument("--stats-every", type=float, default=30.0)
    r.add_argument("--snapshot-every", type=float, default=0.0,
                   help="seconds between forced REST book re-anchors (0 = off; "
                        "Polymarket only, where it is safe)")
    r.add_argument("--summary-json", default=None)
    r.add_argument("--fresh", action="store_true", help="start a new part file instead of resuming")
    r.add_argument("--quiet", action="store_true")
    r.set_defaults(func=cmd_record)

    a = sub.add_parser("analyse", help="spread, depth, imbalance, trade flow, complete-set check")
    a.add_argument("--path", required=True)
    a.add_argument("--depth", type=int, default=50)
    a.add_argument("--bands", default=None, help="comma separated bps bands (default 5,10,25,50,100)")
    a.add_argument("--top-levels", type=int, default=5, help="levels used for imbalance")
    a.add_argument("--maker-fee-bps", type=float, default=None)
    a.add_argument("--taker-fee-bps", type=float, default=None)
    a.add_argument("--poly-fee-rate", type=float, default=None,
                   help="Polymarket taker fee rate coefficient (e.g. 0.04 for politics)")
    a.add_argument("--config", default=None, help="JSON file with fee defaults")
    a.add_argument("--json", default=None)
    a.set_defaults(func=cmd_analyse)

    b = sub.add_parser("backtest", help="replay with conservative fills; realisable vs mid PnL")
    b.add_argument("--path", required=True)
    b.add_argument("--strategy", default=None, choices=sorted(STRATEGIES),
                   help="strategy (default complete-set, or the config file's choice)")
    b.add_argument("--size", type=float, default=None, help="order size (units/shares)")
    b.add_argument("--improve-ticks", type=int, default=None)
    b.add_argument("--edge-floor", type=float, default=None,
                   help="complete-set: minimum net edge per set to quote")
    b.add_argument("--max-inventory", type=float, default=None)
    b.add_argument("--max-sets", type=float, default=None)
    b.add_argument("--evidence", choices=["trades", "trades-or-depletion"], default="trades")
    b.add_argument("--queue-share", type=float, default=0.0,
                   help="0 = last in queue (default), 1 = front of queue")
    b.add_argument("--maker-fee-bps", type=float, default=None)
    b.add_argument("--taker-fee-bps", type=float, default=None)
    b.add_argument("--poly-fee-rate", type=float, default=None)
    b.add_argument("--funding-interval", default="0",
                   help="charge funding every N (e.g. 8h) on open positions; "
                        "0 = not modelled (default)")
    b.add_argument("--config", default=None, help="JSON file with fee/param defaults")
    b.add_argument("--depth", type=int, default=50)
    b.add_argument("--params", default=None, help="extra strategy params, k=v,k=v")
    b.add_argument("--json", default=None)
    b.set_defaults(func=cmd_backtest)

    v = sub.add_parser("venues", help="what each venue feed provides")
    v.set_defaults(func=cmd_venues)

    l = sub.add_parser("list", help="list recorded partitions")
    l.add_argument("--path", default="data")
    l.set_defaults(func=cmd_list)

    vf = sub.add_parser("verify", help="check recordings for torn tails / unreadable data")
    vf.add_argument("--path", default="data")
    vf.add_argument("--repair", action="store_true",
                    help="truncate torn tails back to the last complete gzip member")
    vf.set_defaults(func=cmd_verify)

    au = sub.add_parser(
        "audit",
        help="data-quality summary: record mix, coverage, gaps",
        description="Data-quality summary. Exit 0 clean, 1 torn tail, 2 nothing found.",
    )
    au.add_argument("--path", default="data")
    au.add_argument("--json", default=None)
    au.set_defaults(func=cmd_audit)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "record":
        # Make Ctrl-C seal the partition instead of leaving an unsealed tail.
        signal.signal(signal.SIGTERM, _raise_interrupt)
    try:
        return args.func(args)
    except SystemExit as e:
        raise
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0


def _raise_interrupt(signum, frame):  # pragma: no cover
    raise KeyboardInterrupt


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
