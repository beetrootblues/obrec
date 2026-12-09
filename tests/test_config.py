"""Config file loading, precedence and validation."""

from __future__ import annotations

import json

import pytest

from obrec.config import fee_default, load_config, merge_params


def write(tmp_path, payload) -> str:
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps(payload))
    return str(p)


def test_missing_config_is_empty():
    cfg = load_config(None)
    assert cfg == {"fees": {}, "params": {}, "strategy": None, "path": None, "unknown": []}


def test_reads_fees_params_and_strategy(tmp_path):
    cfg = load_config(write(tmp_path, {
        "fees": {"maker_bps": 1.0, "taker_bps": 3.0, "poly_rate": 0.04},
        "params": {"size": 0.01},
        "strategy": "passive-mm",
    }))
    assert cfg["fees"]["maker_bps"] == 1.0
    assert cfg["params"]["size"] == 0.01
    assert cfg["strategy"] == "passive-mm"
    assert cfg["unknown"] == []


def test_unknown_keys_are_reported_not_fatal(tmp_path):
    cfg = load_config(write(tmp_path, {"fees": {}, "param": {"size": 2}}))
    assert cfg["unknown"] == ["param"]


def test_unknown_fee_key_is_reported_and_ignored(tmp_path):
    cfg = load_config(write(tmp_path, {"fees": {"maker_bps": 1.0, "mker_bps": 9.0}}))
    assert cfg["fees"]["maker_bps"] == 1.0
    assert "mker_bps" not in cfg["fees"]
    assert cfg["unknown"] == ["fees.mker_bps"]


def test_missing_file_is_a_clear_error(tmp_path):
    with pytest.raises(SystemExit) as exc:
        load_config(str(tmp_path / "nope.json"))
    assert "not found" in str(exc.value)


def test_bad_json_is_a_clear_error(tmp_path):
    p = tmp_path / "cfg.json"
    p.write_text("{not json")
    with pytest.raises(SystemExit) as exc:
        load_config(str(p))
    assert "not valid JSON" in str(exc.value)


def test_non_object_and_wrong_sections_are_rejected(tmp_path):
    with pytest.raises(SystemExit):
        load_config(write(tmp_path, [1, 2, 3]))
    with pytest.raises(SystemExit):
        load_config(write(tmp_path, {"fees": []}))
    with pytest.raises(SystemExit):
        load_config(write(tmp_path, {"params": 3}))


def test_fee_values_must_be_numeric(tmp_path):
    with pytest.raises(SystemExit) as exc:
        load_config(write(tmp_path, {"fees": {"maker_bps": "cheap"}}))
    assert "maker_bps" in str(exc.value)


def test_fee_precedence_cli_then_config_then_venue(tmp_path):
    cfg = load_config(write(tmp_path, {"fees": {"maker_bps": 2.0}}))
    assert fee_default(7.0, cfg, "maker_bps") == 7.0        # CLI wins
    assert fee_default(None, cfg, "maker_bps") == 2.0       # then config
    assert fee_default(None, cfg, "taker_bps") is None      # then venue default


def test_merge_params_cli_wins_and_none_does_not_clobber(tmp_path):
    cfg = load_config(write(tmp_path, {"params": {"size": 0.5, "improve_ticks": 2}}))
    merged = merge_params(cfg, {"size": 0.01, "max_sets": None})
    assert merged["size"] == 0.01
    assert merged["improve_ticks"] == 2
    assert "max_sets" not in merged
