"""Optional JSON config for fee schedules and strategy parameters.

The point is that a real fee tier should not have to be retyped on every
command line. Precedence, highest first:

1. an explicit command-line flag (``--maker-fee-bps`` etc.);
2. the config file passed with ``--config``;
3. the published venue default in :mod:`obrec.fees`.

Unknown top-level keys are ignored but reported, so a typo in a config file
does not silently do nothing.

Example::

    {
      "fees": {"maker_bps": 1.0, "taker_bps": 3.0, "poly_rate": 0.04},
      "params": {"size": 0.01, "improve_ticks": 1},
      "strategy": "passive-mm"
    }
"""

from __future__ import annotations

import json
from pathlib import Path

ALLOWED = frozenset({"fees", "params", "strategy"})
NUMERIC_FEES = ("maker_bps", "taker_bps", "poly_rate")


def load_config(path: str | None) -> dict:
    """Load and validate a config file. Returns a normalised dict."""
    empty = {"fees": {}, "params": {}, "strategy": None, "path": None, "unknown": []}
    if not path:
        return empty

    p = Path(path)
    if not p.is_file():
        raise SystemExit(f"config file not found: {path}")
    try:
        raw = json.loads(p.read_text())
    except json.JSONDecodeError as exc:
        raise SystemExit(f"config {path} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit(f"config {path} must be a JSON object")

    fees = raw.get("fees")
    params = raw.get("params")
    fees = {} if fees is None else fees
    params = {} if params is None else params
    if not isinstance(fees, dict):
        raise SystemExit(f"config {path}: 'fees' must be an object")
    if not isinstance(params, dict):
        raise SystemExit(f"config {path}: 'params' must be an object")

    for key, value in fees.items():
        if key not in NUMERIC_FEES:
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise SystemExit(f"config {path}: fees.{key} must be a number")

    strategy = raw.get("strategy")
    if strategy is not None and not isinstance(strategy, str):
        raise SystemExit(f"config {path}: 'strategy' must be a string")

    # A typo inside "fees" would otherwise be silently ignored, which is the
    # one failure mode a config file must not have. Keep only known fee keys
    # and report the rest by name.
    unknown = sorted(set(raw) - ALLOWED)
    unknown += [f"fees.{k}" for k in sorted(set(fees) - set(NUMERIC_FEES))]
    known_fees = {k: v for k, v in fees.items() if k in NUMERIC_FEES}

    return {
        "fees": known_fees,
        "params": dict(params),
        "strategy": strategy,
        "path": str(p),
        "unknown": unknown,
    }


def fee_default(cli_value, config: dict, key: str):
    """CLI wins, then config, then None (which means: venue default)."""
    if cli_value is not None:
        return cli_value
    value = config.get("fees", {}).get(key)
    return value


def merge_params(config: dict, cli_params: dict | None) -> dict:
    """Config params underneath explicit CLI params."""
    merged = dict(config.get("params") or {})
    for k, v in (cli_params or {}).items():
        if v is not None:
            merged[k] = v
    return merged
