"""Run statistics: counted as they happen, never estimated afterwards."""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field


@dataclass
class RunStats:
    venue: str
    symbols: list[str]
    depth: int
    mode: str
    trades_enabled: bool
    started_ms: int
    silence_threshold_ms: int = 5_000

    ended_ms: int | None = None
    messages: int = 0
    by_type: Counter = field(default_factory=Counter)
    by_symbol: Counter = field(default_factory=Counter)
    by_stream: Counter = field(default_factory=Counter)

    seq_gaps: int = 0
    resyncs: int = 0
    unverified_deltas: int = 0
    seq_breaks: int = 0
    reconnects: int = 0
    silences: int = 0
    longest_silence_ms: int = 0

    bytes_written: int = 0
    records_written: int = 0
    parts: int = 0
    recoveries: int = 0
    torn_bytes_dropped: int = 0
    resumed: bool = False
    run_dir: str | None = None

    notes: list[str] = field(default_factory=list)

    # -- derived ----------------------------------------------------------- #

    @property
    def duration_s(self) -> float:
        """Elapsed seconds; live while running, final once ``ended_ms`` is set."""
        end = self.ended_ms if self.ended_ms is not None else int(time.time() * 1000)
        return max(0.0, (end - self.started_ms) / 1000.0)

    def summary(self) -> dict:
        d = max(self.duration_s, 1e-9)
        return {
            "venue": self.venue,
            "symbols": self.symbols,
            "depth": self.depth,
            "mode": self.mode,
            "trades": self.trades_enabled,
            "started_ms": self.started_ms,
            "ended_ms": self.ended_ms,
            "duration_s": round(self.duration_s, 3),
            "messages": self.messages,
            "by_type": dict(self.by_type),
            "by_symbol": dict(self.by_symbol),
            "seq_gaps": self.seq_gaps,
            "resyncs": self.resyncs,
            "seq_breaks": self.seq_breaks,
            "unverified_deltas": self.unverified_deltas,
            "reconnects": self.reconnects,
            "silences_gt_threshold": self.silences,
            "silence_threshold_ms": self.silence_threshold_ms,
            "longest_silence_ms": self.longest_silence_ms,
            "records_written": self.records_written,
            "bytes_written": self.bytes_written,
            "parts": self.parts,
            "recoveries": self.recoveries,
            "torn_bytes_dropped": self.torn_bytes_dropped,
            "resumed": self.resumed,
            "msg_per_s": round(self.messages / d, 3),
            "bytes_per_s": round(self.bytes_written / d, 1),
            "bytes_per_day_estimate": int(self.bytes_written / d * 86400),
            "run_dir": self.run_dir,
            "notes": self.notes,
        }

    def render(self) -> str:
        s = self.summary()
        lines = [
            "",
            f"  venue            {s['venue']}  ({s['mode']} mode"
            f"{'' if s['trades'] else ', trades off'})",
            f"  symbols          {', '.join(s['symbols'])}",
            f"  depth            {s['depth']} levels",
            f"  duration         {s['duration_s']:.1f} s",
            f"  messages         {s['messages']:,}"
            f"   ({s['msg_per_s']:.1f}/s)",
            f"  records written  {s['records_written']:,}   in {s['parts']} part file(s)",
            f"  bytes written    {s['bytes_written']:,}"
            f"   ({s['bytes_per_s']:.0f} B/s -> {s['bytes_per_day_estimate'] / 1e6:.1f} MB/day at this rate)",
            f"  sequence gaps    {s['seq_gaps']}   resyncs {s['resyncs']}"
            f"   unverified deltas {s['unverified_deltas']}",
            f"  reconnects       {s['reconnects']}",
            f"  silences         {s['silences_gt_threshold']}"
            f" over {s['silence_threshold_ms']} ms (longest {s['longest_silence_ms']} ms)",
        ]
        if s["recoveries"]:
            lines.append(f"  recovery         {s['recoveries']} torn tail(s),"
                         f" {s['torn_bytes_dropped']} bytes dropped, resumed={s['resumed']}")
        if s["by_type"]:
            lines.append(f"  by type          {s['by_type']}")
        for n in s["notes"]:
            lines.append(f"  note             {n}")
        lines.append("")
        return "\n".join(lines)
