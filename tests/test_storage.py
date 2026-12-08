"""Storage roundtrip, rotation, resume and crash recovery."""

from __future__ import annotations

import json

from obrec.storage import (
    PartitionWriter,
    discover,
    iter_records,
    scan_gz_file,
    safe_name,
    utc_date,
)

from .helpers import T0, rec, write_partition


def _files(root):
    return sorted((root / "testvenue" / "SYM" / utc_date(T0)).glob("part-*.jsonl.gz"))


def test_roundtrip_preserves_records(tmp_path):
    recs = [
        rec("snapshot", T0 + i, bids=[[100.0, 1.0 + i]], asks=[[101.0, 2.0]], last=100.0)
        for i in range(5)
    ]
    sym_dir = write_partition(tmp_path, "testvenue", "SYM", recs)
    assert sym_dir.name == "SYM"
    files = _files(tmp_path)
    assert len(files) == 1
    got = list(iter_records(files[0]))
    assert len(got) == 5
    assert [r["ts_recv_ms"] for r in got] == [T0 + i for i in range(5)]
    assert got[0]["bids"] == [[100.0, 1.0]]
    assert got[0]["venue"] == "testvenue"


def test_resume_after_clean_shutdown_never_duplicates(tmp_path):
    w1 = PartitionWriter(tmp_path, "testvenue", "SYM")
    for i in range(3):
        w1.write(rec("snapshot", T0 + i))
    w1.seal()

    w2 = PartitionWriter(tmp_path, "testvenue", "SYM")
    for i in range(2):
        w2.write(rec("snapshot", T0 + 10 + i))
    w2.seal()

    files = _files(tmp_path)
    got = [r for f in files for r in iter_records(f)]
    assert len(got) == 5
    timestamps = [r["ts_recv_ms"] for r in got]
    assert len(set(timestamps)) == 5, "a resumed run must not duplicate records"

    manifest = json.loads((tmp_path / "testvenue" / "SYM" / utc_date(T0) / "manifest.json").read_text())
    assert sum(p["records"] for p in manifest["parts"]) == 5
    assert all(p["sealed"] for p in manifest["parts"])


def test_torn_tail_is_truncated_and_not_duplicated(tmp_path):
    w = PartitionWriter(tmp_path, "testvenue", "SYM")
    for i in range(3):
        w.write(rec("snapshot", T0 + i))
    w.flush()                       # members are on disk...
    path = w._dir / "part-000000.jsonl.gz"   # noqa: SLF001
    w._fh.close()                   # ...but simulate a hard crash (no seal) noqa: SLF001
    clean_size = path.stat().st_size

    # a half-written gzip member at the tail
    with open(path, "ab") as f:
        f.write(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03partial-garbage")
    torn = path.stat().st_size - clean_size
    assert torn > 0

    w2 = PartitionWriter(tmp_path, "testvenue", "SYM")
    w2.write(rec("snapshot", T0 + 99))     # the partition is opened here
    assert w2.recoveries == 1
    assert w2.torn_bytes_dropped == torn
    w2.seal()

    got = [r for f in _files(tmp_path) for r in iter_records(f)]
    assert len(got) == 4
    assert [r["ts_recv_ms"] for r in got] == [T0, T0 + 1, T0 + 2, T0 + 99]


def test_rotation_creates_multiple_parts(tmp_path):
    w = PartitionWriter(tmp_path, "testvenue", "SYM", rotate_bytes=1, batch_records=1)
    for i in range(4):
        w.write(rec("snapshot", T0 + i))
    w.seal()
    files = _files(tmp_path)
    assert len(files) == 4
    got = [r for f in files for r in iter_records(f)]
    assert len(got) == 4


def test_scan_gz_file_reports_good_offset(tmp_path):
    write_partition(tmp_path, "testvenue", "SYM",
                    [rec("snapshot", T0 + i) for i in range(3)])
    f = _files(tmp_path)[0]
    size = f.stat().st_size
    good, members = scan_gz_file(f)
    assert good == size
    assert members == 1                # records were batched into one member

    with open(f, "ab") as fh:
        fh.write(b"junk")
    good2, members2 = scan_gz_file(f)
    assert good2 == size
    assert members2 == 1


def test_iter_records_survives_a_garbage_tail(tmp_path):
    write_partition(tmp_path, "testvenue", "SYM",
                    [rec("snapshot", T0 + i) for i in range(3)])
    f = _files(tmp_path)[0]
    with open(f, "ab") as fh:
        fh.write(b"\x1f\x8b\x08\x00truncated")
    got = list(iter_records(f))
    assert len(got) == 3


def test_fresh_forces_a_new_part(tmp_path):
    write_partition(tmp_path, "testvenue", "SYM", [rec("snapshot", T0)])
    w = PartitionWriter(tmp_path, "testvenue", "SYM", fresh=True)
    w.write(rec("snapshot", T0 + 1))
    w.seal()
    assert len(_files(tmp_path)) == 2


def test_partition_paths_and_discovery(tmp_path):
    write_partition(tmp_path, "testvenue", "SYM", [rec("snapshot", T0)])
    write_partition(tmp_path, "testvenue", "OTHER", [rec("snapshot", T0)])
    parts = discover(tmp_path)
    assert {(p.venue, p.symbol) for p in parts} == {("testvenue", "SYM"),
                                                    ("testvenue", "OTHER")}


def test_safe_name_handles_token_ids_and_unsafe_chars():
    assert safe_name("BTC-USDT") == "BTC-USDT"
    assert safe_name("a/b") == "a-b"
    long_token = "9" * 77
    assert safe_name(long_token) == long_token
    assert len(safe_name("x" * 200)) <= 96
