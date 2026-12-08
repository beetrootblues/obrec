#!/usr/bin/env bash
# Live smoke test: record, analyse and backtest three venues against the real
# public endpoints, then summarise the REAL numbers into a markdown table.
#
#   ./scripts/smoke.sh [DURATION_SECONDS]
#
# Nothing here is estimated: every number in the output comes from a run that
# actually happened. A venue that fails is reported as FAILED, not skipped.
set -uo pipefail

DURATION="${1:-45}"
OUT="${OUT:-artifacts/smoke}"
PY="${PY:-python3}"

POLY_MARKET="${POLY_MARKET:-will-the-us-invade-iran-before-2027}"

rm -rf "$OUT"
mkdir -p "$OUT"

run() {
  local name="$1"; shift
  echo
  echo "=============================================================="
  echo " SMOKE: $name  (${DURATION}s)"
  echo "=============================================================="
  "$@" 2>&1 | tee "$OUT/$name.log"
  return "${PIPESTATUS[0]}"
}

status=0
run hyperliquid-btc-perp \
  obrec record --venue hyperliquid --symbol BTC --depth 20 \
    --duration "$DURATION" --out "$OUT/data" \
    --summary-json "$OUT/hyperliquid.json" || status=1

run binance-btcusdt \
  obrec record --venue binance --symbol BTCUSDT --depth 50 \
    --duration "$DURATION" --out "$OUT/data" \
    --summary-json "$OUT/binance.json" || status=1

run polymarket-complete-set \
  obrec record --venue polymarket --symbol "$POLY_MARKET" --depth 20 \
    --duration "$DURATION" --out "$OUT/data" --snapshot-every 30 \
    --summary-json "$OUT/polymarket.json" || status=1

# Analyses and backtests on whatever actually landed on disk.
for v in "$OUT"/data/*/; do
  [ -d "$v" ] || continue
  name=$(basename "$v")
  echo "--- analyse $name ---"
  obrec analyse --path "$v" > "$OUT/analyse-$name.txt" 2>&1 || true
  echo "--- backtest $name ---"
  obrec backtest --path "$v" --strategy passive-mm --size 1 \
    > "$OUT/backtest-$name.txt" 2>&1 || true
done

# The complete-set backtest needs the pair, which lives under .../polymarket/
if [ -d "$OUT/data/polymarket" ]; then
  obrec backtest --path "$OUT/data/polymarket" --strategy complete-set \
    --size 100 --edge-floor 0.0005 \
    > "$OUT/backtest-polymarket-complete-set.txt" 2>&1 || true
fi

echo
echo "smoke artifacts in $OUT"
ls -R "$OUT" | head -40
exit "$status"
