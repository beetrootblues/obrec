"""Audit: integrity, record mix and the issues it must surface."""

from __future__ import annotations

import json

from obrec.audit import audit, render

from .helpers import T0, rec, write_meta, write_partition


def _clean(tmp_path):
    recs = [
        rec("snapshot", T0, bids=[[100.0, 1.0]], asks=[[101.0, 1.0]], seq=1),
        rec("delta", T0 + 100, bids=[[100.0, 2.0]], seq=2, prev_seq=1),
        rec("trade", T0 + 200, last=100.0,
            trades=[{"ts": T0 + 200, "px": 100.0, "sz": 1.0, "side": "sell"}]),
    ]
    sdir = write_partition(tmp_path, "binance", "SYM", recs)
    write_meta(sdir, venue="binance", symbol="SYM")
    return sdir


def test_clean_recording_has_no_issues(tmp_path):
    p = _clean(tmp_path)
    result = audit(str(p))
    assert result["ok"] is True
    assert result["issues"] == []
    assert result["totals"] == {
        "partitions": 1, "files": 1, "records": 3, "bytes": result["totals"]["bytes"],
        "torn_files": 0, "torn_bytes": 0,
    }
    assert result["signals"]["snapshots"] == 1
    assert result["signals"]["deltas"] == 1
    assert result["signals"]["trades"] == 1
    assert result["partitions"][0]["meta"] is True


def test_torn_tail_is_flagged_but_earlier_records_count(tmp_path):
    p = _clean(tmp_path)
    part = sorted(p.rglob("part-*.jsonl.gz"))[-1]
    with open(part, "ab") as f:
        f.write(b"\x1f\x8b\x08\x00not-a-complete-member")
    result = audit(str(p))
    assert result["ok"] is False
    assert result["totals"]["torn_files"] == 1
    assert result["totals"]["torn_bytes"] > 0
    assert any("torn" in issue for issue in result["issues"])
    assert result["totals"]["records"] == 3, "records before the tear are readable"


def test_unverified_deltas_are_counted(tmp_path):
    recs = [
        rec("snapshot", T0, bids=[[100.0, 1.0]], asks=[[101.0, 1.0]]),
        rec("delta", T0 + 100, bids=[[100.0, 2.0]]),   # no seq at all
    ]
    sdir = write_partition(tmp_path, "polymarket", "SYM", recs)
    write_meta(sdir, venue="polymarket", symbol="SYM")
    result = audit(str(sdir))
    assert result["signals"]["unverified_deltas"] == 1
    assert any("unverified" in issue.lower() for issue in result["issues"])


def test_early_update_is_a_sequence_break(tmp_path):
    recs = [
        rec("snapshot", T0, bids=[[100.0, 1.0]], asks=[[101.0, 1.0]], seq=1),
        rec("delta", T0 + 100, bids=[[100.0, 2.0]], seq=3, prev_seq=2),
    ]
    sdir = write_partition(tmp_path, "okx", "SYM", recs)
    write_meta(sdir, venue="okx", symbol="SYM")
    result = audit(str(sdir))
    assert result["signals"]["sequence_breaks"] >= 1
    assert any("sequence" in issue for issue in result["issues"])


def test_unresolved_gap_poisons_the_symbol(tmp_path):
    from obrec.book import BookSync

    recs = [rec("snapshot", T0, bids=[[100.0, 1.0]], asks=[[101.0, 1.0]], seq=1)]
    for i in range(BookSync.PATIENCE + 2):
        recs.append(rec("delta", T0 + 100 * (i + 1), bids=[[100.0, 2.0 + i]],
                        seq=100 + i, prev_seq=99 + i))
    sdir = write_partition(tmp_path, "okx", "SYM", recs)
    write_meta(sdir, venue="okx", symbol="SYM")
    result = audit(str(sdir))
    assert result["signals"]["gaps"] >= 1
    assert result["signals"]["stale_symbols"] == ["SYM"]
    assert any("gap" in issue for issue in result["issues"])


def test_missing_meta_is_an_issue(tmp_path):
    sdir = write_partition(tmp_path, "binance", "SYM",
                           [rec("snapshot", T0, bids=[[1.0, 1.0]], asks=[[2.0, 1.0]])])
    result = audit(str(sdir))
    assert result["partitions"][0]["meta"] is False
    assert any("meta.json" in issue for issue in result["issues"])


def test_render_and_json_are_consistent(tmp_path):
    p = _clean(tmp_path)
    result = audit(str(p))
    text = render(result)
    assert "AUDIT" in text
    assert "DATA QUALITY" in text
    json.dumps(result)  # must be serialisable for --json
