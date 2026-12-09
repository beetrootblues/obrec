"""End-to-end CLI tests: real subprocess, real files, no network.

Every test drives ``python -m obrec`` exactly as a user would. The only feed
used is the deterministic ``synth`` venue, so the suite is reproducible and
safe to run in CI with no credentials and no sockets.

The live test at the bottom is skipped unless ``OBREC_LIVE=1``; run it with
``make test-live`` when you want real venue endpoints exercised.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BASE_ENV = {
    **os.environ,
    "OBREC_SYNTH_INTERVAL": "0.005",
    "OBREC_SYNTH_SEED": "5",
    "PYTHONPATH": str(ROOT),
}


def run(*args, expect: int = 0, timeout: int = 120):
    proc = subprocess.run(
        [sys.executable, "-m", "obrec", *map(str, args)],
        capture_output=True, text=True, env=BASE_ENV,
        cwd=ROOT, timeout=timeout,
    )
    assert proc.returncode == expect, (
        f"exit {proc.returncode} (expected {expect}) for {args}\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return proc


def run_script(script: str, *args, expect: int = 0):
    proc = subprocess.run(
        [sys.executable, script, *map(str, args)],
        capture_output=True, text=True, env=BASE_ENV, cwd=ROOT, timeout=120,
    )
    assert proc.returncode == expect, f"{script} failed:\n{proc.stdout}\n{proc.stderr}"
    return proc


@pytest.fixture(scope="module")
def recorded(tmp_path_factory):
    out = tmp_path_factory.mktemp("recorded")
    summary = out / "run-summary.json"
    run("record", "--venue", "synth", "--symbol", "TEST", "--duration", "1.2",
        "--depth", "10", "--out", out, "--heartbeat", "0.4",
        "--summary-json", summary)
    return out, summary


# --------------------------------------------------------------------------- #
# record / storage
# --------------------------------------------------------------------------- #


def test_record_writes_partitions_meta_and_summary(recorded):
    out, summary = recorded
    parts = sorted(out.rglob("part-*.jsonl.gz"))
    assert parts, "no part file written"
    meta = out / "synth" / "TEST" / "meta.json"
    assert meta.is_file()
    assert json.loads(meta.read_text())["synthetic"] is True
    assert summary.is_file()
    payload = json.loads(summary.read_text())
    assert isinstance(payload, dict) and payload
    assert "synth" in json.dumps(payload)


def test_list_shows_the_partition(recorded):
    out, _ = recorded
    text = run("list", "--path", out).stdout
    assert "synth" in text and "TEST" in text


def test_verify_clean_recording_exits_zero(recorded):
    out, _ = recorded
    proc = run("verify", "--path", out)
    assert "OK" in proc.stdout


# --------------------------------------------------------------------------- #
# analyse / backtest / audit
# --------------------------------------------------------------------------- #


def test_analyse_json_has_measurements(recorded, tmp_path):
    out, _ = recorded
    dest = tmp_path / "analyse.json"
    run("analyse", "--path", out, "--json", dest)
    data = json.loads(dest.read_text())
    assert data["venue"] == "synth"
    assert data["complete_set"] is None
    sym = data["per_symbol"]["TEST"]
    assert sym["samples"] > 10
    assert sym["spread_tw"] is not None and sym["spread_tw"] > 0
    assert sym["depth"]
    assert data["replay"]["snapshots"] > 0
    assert data["replay"]["deltas"] > 0


def test_backtest_json_reports_both_valuations(recorded, tmp_path):
    out, _ = recorded
    dest = tmp_path / "bt.json"
    run("backtest", "--path", out, "--strategy", "passive-mm", "--size", "1",
        "--json", dest)
    d = json.loads(dest.read_text())
    for key in ("equity_realisable", "equity_walk", "equity_mid",
                "mid_minus_realisable", "fills", "positions", "markouts",
                "funding_paid", "fees", "data_quality"):
        assert key in d, f"missing {key}"
    assert d["mid_minus_realisable"] == pytest.approx(
        d["equity_mid"] - d["equity_realisable"])
    assert d["funding_paid"] == 0.0
    assert d["data_quality"]["records"] > 0


def test_audit_json_shape(recorded, tmp_path):
    out, _ = recorded
    dest = tmp_path / "audit.json"
    run("audit", "--path", out, "--json", dest)
    d = json.loads(dest.read_text())
    assert d["ok"] is True
    assert d["totals"]["partitions"] == 1
    assert d["totals"]["records"] > 100
    assert d["signals"]["gaps"] == 0
    assert d["signals"]["trades"] > 0


# --------------------------------------------------------------------------- #
# crash / resume
# --------------------------------------------------------------------------- #


def test_torn_tail_is_detected_then_repaired(tmp_path):
    out = tmp_path / "crash"
    run("record", "--venue", "synth", "--symbol", "TEST", "--duration", "0.5",
        "--depth", "5", "--out", out)

    part = sorted(out.rglob("part-*.jsonl.gz"))[-1]
    before = part.stat().st_size
    with open(part, "ab") as f:
        f.write(b"\x1f\x8b\x08\x00torn-tail")
    assert part.stat().st_size > before

    verify = run("verify", "--path", out, expect=1)
    assert "TORN" in verify.stdout + verify.stderr
    torn_audit = run("audit", "--path", out, expect=1)
    assert "torn" in (torn_audit.stdout + torn_audit.stderr).lower()

    repaired = run("verify", "--path", out, "--repair")
    assert "repaired 1 file" in repaired.stdout
    assert part.stat().st_size == before

    proc = run("verify", "--path", out)
    assert "OK" in proc.stdout

    dest = tmp_path / "audit.json"
    run("audit", "--path", out, "--json", dest)
    audit = json.loads(dest.read_text())
    assert audit["totals"]["torn_bytes"] == 0
    assert audit["totals"]["records"] > 0


def test_resume_appends_to_a_new_part_after_a_sealed_run(tmp_path):
    """Two runs into the same directory keep every record and add a part."""
    out = tmp_path / "resume"
    run("record", "--venue", "synth", "--symbol", "TEST", "--duration", "0.3",
        "--depth", "5", "--out", out)
    first = len(sorted(out.rglob("part-*.jsonl.gz")))
    run("record", "--venue", "synth", "--symbol", "TEST", "--duration", "0.3",
        "--depth", "5", "--out", out)
    parts = sorted(out.rglob("part-*.jsonl.gz"))
    assert len(parts) > first
    dest = tmp_path / "audit.json"
    run("audit", "--path", out, "--json", dest)
    audit = json.loads(dest.read_text())
    assert audit["totals"]["records"] > 100
    assert audit["signals"]["gaps"] == 0


# --------------------------------------------------------------------------- #
# config file
# --------------------------------------------------------------------------- #


def test_config_file_changes_the_fee_schedule(recorded, tmp_path):
    out, _ = recorded
    default = tmp_path / "default.json"
    run("backtest", "--path", out, "--strategy", "passive-mm", "--size", "1",
        "--json", default)
    assert "maker 0 bps" in json.loads(default.read_text())["fees"]

    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"fees": {"maker_bps": 2.0, "taker_bps": 4.0},
                               "params": {"size": 1}}))
    custom = tmp_path / "custom.json"
    run("backtest", "--path", out, "--strategy", "passive-mm",
        "--config", cfg, "--json", custom)
    fees = json.loads(custom.read_text())["fees"]
    assert "maker 2 bps" in fees and "taker 4 bps" in fees


def test_broken_config_fails_loudly(tmp_path):
    cfg = tmp_path / "bad.json"
    cfg.write_text("{nope")
    proc = run("backtest", "--path", "does-not-exist", "--config", cfg, expect=1)
    assert "not valid JSON" in proc.stderr


# --------------------------------------------------------------------------- #
# empty / missing data
# --------------------------------------------------------------------------- #


def test_missing_data_exit_codes(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    run("verify", "--path", empty, expect=2)
    run("audit", "--path", empty, expect=2)


# --------------------------------------------------------------------------- #
# the headline claim, end to end
# --------------------------------------------------------------------------- #


def test_worked_example_shows_the_mid_mark_illusion(tmp_path):
    out = tmp_path / "fixture"
    run_script("examples/make_complete_set_fixture.py",
               "--out", out, "--seconds", "20", "--stop-no-prints-at", "5")
    dest = tmp_path / "bt.json"
    run("backtest", "--path", out, "--strategy", "complete-set", "--size", "100",
        "--edge-floor", "0.0005", "--json", dest)
    d = json.loads(dest.read_text())
    assert d["positions"], "the one-sided run must end with a YES position"
    assert d["mid_minus_realisable"] > 0, "mid mark must flatter the realisable PnL"
    assert d["equity_realisable"] < d["equity_mid"]


# --------------------------------------------------------------------------- #
# opt-in live test
# --------------------------------------------------------------------------- #


@pytest.mark.live
@pytest.mark.skipif(os.environ.get("OBREC_LIVE") != "1",
                    reason="set OBREC_LIVE=1 (make test-live) to hit real venues")
def test_live_hyperliquid_records_and_verifies(tmp_path):
    run("record", "--venue", "hyperliquid", "--symbol", "BTC", "--depth", "20",
        "--duration", "6", "--out", tmp_path, timeout=60)
    proc = run("verify", "--path", tmp_path)
    assert "OK" in proc.stdout
    dest = tmp_path / "audit.json"
    run("audit", "--path", tmp_path, "--json", dest)
    d = json.loads(dest.read_text())
    assert d["signals"]["snapshots"] > 0
    assert d["totals"]["torn_files"] == 0
