"""Append-only JSONL.gz storage partitioned by venue / symbol / UTC date.

Why the file is a sequence of *complete gzip members* rather than one long
deflate stream:

* a crash can only ever tear the **last** member, and a torn member is
  detectable with ``zlib`` and truncated away;
* appending after a restart needs no rewrite of the partition, so we can
  never duplicate records that were already on disk;
* ``gzip`` / ``zcat`` / Python's ``gzip`` module all read concatenated
  members natively, so the files stay boring to consume.

Batching several records into each member keeps compression reasonable
(member headers cost ~18 bytes each). At the message rates these venues
produce, the overhead is well under 1% of the file.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

MANIFEST = "manifest.json"
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(s: str) -> str:
    """Filesystem-safe, collision-resistant symbol directory name."""
    s = str(s)
    cleaned = _SAFE.sub("-", s).strip(".-") or "unnamed"
    if len(cleaned) > 96:
        digest = hashlib.sha1(s.encode()).hexdigest()[:10]
        cleaned = cleaned[:80] + "-" + digest
    return cleaned


def utc_date(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def partition_dir(root: str | os.PathLike, venue: str, symbol: str, date: str) -> Path:
    return Path(root) / safe_name(venue) / safe_name(symbol) / date


# --------------------------------------------------------------------------- #
# gzip member handling
# --------------------------------------------------------------------------- #


def scan_gz_file(path: str | os.PathLike, chunk: int = 1 << 20) -> tuple[int, int]:
    """Return ``(good_offset, member_count)`` for a possibly-torn .gz file.

    ``good_offset`` is the file offset just after the last complete gzip
    member. Everything after it is an interrupted write and must be
    discarded before appending.
    """
    good = 0
    members = 0
    base = 0  # file offset of buf[0]
    buf = b""
    with open(path, "rb") as f:
        eof = False
        while True:
            if not eof:
                data = f.read(chunk)
                if data:
                    buf += data
                else:
                    eof = True
            while buf:
                d = zlib.decompressobj(16 + zlib.MAX_WBITS)
                try:
                    d.decompress(buf)
                except zlib.error:
                    return good, members
                if not d.eof:
                    break
                consumed = len(buf) - len(d.unused_data)
                base += consumed
                good = base
                buf = d.unused_data
                members += 1
            if eof:
                return good, members


def iter_records(path: str | os.PathLike) -> Iterator[dict]:
    """Yield records from one .jsonl.gz file, tolerating a torn tail."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    # A single bad line should not kill an analysis run.
                    continue
    except (EOFError, zlib.error, gzip.BadGzipFile, OSError, UnicodeDecodeError):
        # Truncated final member (or a torn member whose bytes decode to
        # garbage): everything already yielded is valid.
        return


def count_records(path: str | os.PathLike) -> int:
    return sum(1 for _ in iter_records(path))


# --------------------------------------------------------------------------- #
# manifest
# --------------------------------------------------------------------------- #


@dataclass
class PartInfo:
    file: str
    records: int = 0
    bytes: int = 0
    sealed: bool = False
    first_ts_ms: int | None = None
    last_ts_ms: int | None = None


@dataclass
class Manifest:
    venue: str
    symbol: str
    date: str
    parts: list[PartInfo] = field(default_factory=list)
    resumes: int = 0
    recoveries: int = 0
    torn_bytes_dropped: int = 0

    def as_dict(self) -> dict:
        return {
            "version": 1,
            "venue": self.venue,
            "symbol": self.symbol,
            "date": self.date,
            "parts": [p.__dict__ for p in self.parts],
            "resumes": self.resumes,
            "recoveries": self.recoveries,
            "torn_bytes_dropped": self.torn_bytes_dropped,
        }

    @classmethod
    def load(cls, path: Path, venue: str, symbol: str, date: str) -> "Manifest":
        if path.exists():
            try:
                raw = json.loads(path.read_text())
                parts = [PartInfo(**{k: v for k, v in p.items() if k in PartInfo.__dataclass_fields__})
                         for p in raw.get("parts", [])]
                return cls(venue, symbol, date, parts,
                           raw.get("resumes", 0), raw.get("recoveries", 0),
                           raw.get("torn_bytes_dropped", 0))
            except (json.JSONDecodeError, OSError, TypeError):
                pass
        return cls(venue, symbol, date)


def _atomic_write_json(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1))
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# writer
# --------------------------------------------------------------------------- #


class PartitionWriter:
    """Append-only writer with rotation, sealing and crash-safe resume."""

    def __init__(
        self,
        root: str | os.PathLike,
        venue: str,
        symbol: str,
        *,
        rotate_bytes: int = 256 * 1024 * 1024,
        batch_records: int = 400,
        batch_seconds: float = 0.5,
        compresslevel: int = 6,
        fresh: bool = False,
    ) -> None:
        self.root = Path(root)
        self.venue = venue
        self.symbol = symbol
        self.rotate_bytes = rotate_bytes
        self.batch_records = batch_records
        self.batch_seconds = batch_seconds
        self.compresslevel = compresslevel
        self.fresh = fresh

        self._date: str | None = None
        self._dir: Path | None = None
        self._manifest: Manifest | None = None
        self._fh = None
        self._buf: list[bytes] = []
        self._buf_since = time.monotonic()
        self._part_index = 0
        self._part_bytes = 0
        self._part: PartInfo | None = None
        self._resumed = False

        self.records_written = 0
        self.bytes_written = 0
        self.parts_opened = 0
        self.recoveries = 0
        self.torn_bytes_dropped = 0
        self.first_ts_ms: int | None = None
        self.last_ts_ms: int | None = None

    # -- lifecycle --------------------------------------------------------- #

    def write(self, rec: dict) -> None:
        ts = int(rec.get("ts_recv_ms") or time.time() * 1000)
        self._ensure_partition(ts)
        assert self._part is not None
        line = json.dumps(rec, separators=(",", ":"), ensure_ascii=False).encode()
        self._buf.append(line)
        self.records_written += 1
        self._part.records += 1
        if self.first_ts_ms is None:
            self.first_ts_ms = ts
        self.last_ts_ms = ts
        self._part.first_ts_ms = self._part.first_ts_ms or ts
        self._part.last_ts_ms = ts
        if len(self._buf) >= self.batch_records or (
            time.monotonic() - self._buf_since >= self.batch_seconds
        ):
            self.flush()

    def flush(self) -> None:
        if not self._buf or self._fh is None:
            return
        payload = b"\n".join(self._buf) + b"\n"
        member = gzip.compress(payload, compresslevel=self.compresslevel, mtime=0)
        self._fh.write(member)
        self._fh.flush()
        n = len(member)
        self.bytes_written += n
        self._part_bytes += n
        assert self._part is not None
        self._part.bytes = self._part_bytes
        self._buf.clear()
        self._buf_since = time.monotonic()
        if self._part_bytes >= self.rotate_bytes:
            self._rotate()

    def seal(self) -> None:
        """Flush and mark the current part complete. Safe to call twice."""
        self.flush()
        if self._fh is not None:
            try:
                os.fsync(self._fh.fileno())
            except OSError:
                pass
            self._fh.close()
            self._fh = None
        if self._part is not None:
            self._part.sealed = True
        self._save_manifest()

    #: alias so `with PartitionWriter(...) as w:` works
    close = seal

    def __enter__(self) -> "PartitionWriter":
        return self

    def __exit__(self, *exc) -> None:
        self.seal()

    # -- partitions -------------------------------------------------------- #

    def _ensure_partition(self, ts_ms: int) -> None:
        date = utc_date(ts_ms)
        if self._date == date and self._fh is not None:
            return
        if self._fh is not None:
            self.seal()
        self._date = date
        self._dir = partition_dir(self.root, self.venue, self.symbol, date)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._manifest = Manifest.load(self._dir / MANIFEST, self.venue, self.symbol, date)
        self._open_partition()

    def _open_partition(self) -> None:
        assert self._dir is not None and self._manifest is not None
        files = sorted(self._dir.glob("part-*.jsonl.gz"))
        known = {p.file: p for p in self._manifest.parts}
        sealed = {p.file for p in self._manifest.parts if p.sealed}

        # Which part should we append to?
        if self.fresh and self._manifest.parts:
            start_new = True
            self.fresh = False
        else:
            start_new = False

        target: Path | None = None
        if not start_new and files:
            last = files[-1]
            if last.name not in sealed:
                target = last

        if target is not None:
            self._resumed = True
            self._manifest.resumes += 1
            good, members = scan_gz_file(target)
            size = target.stat().st_size
            if good < size:
                dropped = size - good
                with open(target, "r+b") as f:
                    f.truncate(good)
                self.recoveries += 1
                self._manifest.recoveries += 1
                self._manifest.torn_bytes_dropped += dropped
                self.torn_bytes_dropped += dropped
            self._part_index = int(re.search(r"part-(\d+)", target.name).group(1))
            info = known.get(target.name) or PartInfo(target.name)
            info.records = count_records(target)
            info.bytes = good
            info.sealed = False
            self._part = info
            self._part_bytes = good
            self._replace_part(info)
            self._fh = open(target, "ab")
            if not any(p.file == info.file for p in self._manifest.parts):
                self._manifest.parts.append(info)
            self.parts_opened += 1
            self._save_manifest()
            return

        # Start a fresh part.
        if files:
            self._part_index = int(re.search(r"part-(\d+)", files[-1].name).group(1)) + 1
        else:
            self._part_index = 0
        name = f"part-{self._part_index:06d}.jsonl.gz"
        path = self._dir / name
        info = PartInfo(name, sealed=False)
        self._part = info
        self._manifest.parts.append(info)
        self._part_bytes = 0
        self._fh = open(path, "ab")
        self.parts_opened += 1
        self._resumed = False

    def _replace_part(self, info: PartInfo) -> None:
        assert self._manifest is not None
        for i, p in enumerate(self._manifest.parts):
            if p.file == info.file:
                self._manifest.parts[i] = info
                return
        self._manifest.parts.append(info)

    def _rotate(self) -> None:
        """Seal the current part and let the next write open the next one.

        Rotating lazily avoids leaving an empty trailing part file when the
        recording stops right at a rotation boundary.
        """
        self.seal()
        self._fh = None

    def _save_manifest(self) -> None:
        if self._dir is None or self._manifest is None:
            return
        _atomic_write_json(self._dir / MANIFEST, self._manifest.as_dict())


# --------------------------------------------------------------------------- #
# discovery helpers (used by analyse / backtest)
# --------------------------------------------------------------------------- #


@dataclass
class Partition:
    venue: str
    symbol: str
    date: str
    dir: Path
    files: list[Path]

    @property
    def ts_hint(self) -> str:
        return f"{self.venue}/{self.symbol}/{self.date}"


def discover(root: str | os.PathLike) -> list[Partition]:
    """Find every recorded partition at or under ``root``.

    Works whether ``root`` is the data root, a venue directory, a symbol
    directory, a date directory or a single part file. Venue and symbol are
    read from the sibling ``meta.json`` when present, and otherwise inferred
    from the path (``<venue>/<symbol>/<date>/part-*.jsonl.gz``).
    """
    root = Path(root)
    if not root.exists():
        return []

    by_dir: dict[Path, list[Path]] = {}
    if root.is_file():
        by_dir[root.parent] = [root]
    else:
        for f in root.rglob("part-*.jsonl.gz"):
            by_dir.setdefault(f.parent, []).append(f)

    out: list[Partition] = []
    for ddir in sorted(by_dir):
        files = sorted(by_dir[ddir])
        date = ddir.name
        symbol = ddir.parent.name
        venue = ddir.parent.parent.name if ddir.parent.parent != ddir.parent else "unknown"
        meta_path = ddir.parent / "meta.json"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text())
                venue = meta.get("venue") or venue
                symbol = meta.get("symbol") or symbol
            except (OSError, json.JSONDecodeError):
                pass
        out.append(Partition(venue, symbol, date, ddir, files))
    return out


def records_from(paths: Iterable[str | os.PathLike]) -> Iterator[dict]:
    for p in sorted(Path(x) for x in paths):
        yield from iter_records(p)


def expand_paths(path: str | os.PathLike) -> list[Path]:
    """Accept a file, a partition dir, a symbol dir, a venue dir or a root."""
    p = Path(path)
    if p.is_file():
        return [p]
    if not p.exists():
        return []
    files = sorted(p.glob("*.jsonl.gz"))
    if files:
        return files
    out: list[Path] = []
    for sub in sorted(p.rglob("*.jsonl.gz")):
        out.append(sub)
    return out
