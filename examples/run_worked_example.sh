#!/usr/bin/env bash
# The worked complete-set market-making example, end to end.
#
#   1. generate a SYNTHETIC YES/NO pair recording (clearly labelled as such),
#   2. analyse it (spread, depth, complete-set check),
#   3. backtest a passive complete-set maker with conservative fills,
#   4. backtest the same thing where the NO side stops printing, so the maker
#      is left long YES and you can see the mark-to-mid difference.
set -euo pipefail

OUT="${OUT:-artifacts/worked-example}"
PY="${PY:-python3}"
DUR="${DUR:-60}"

rm -rf "$OUT"

"$PY" examples/make_complete_set_fixture.py --out "$OUT" --seconds "$DUR"
echo
echo "############ ANALYSE ############"
obrec analyse --path "$OUT"
echo
echo "############ BACKTEST: both legs fill ############"
obrec backtest --path "$OUT" --strategy complete-set --size 100 --edge-floor 0.0005
echo
echo "############ BACKTEST: NO side stops printing after 10s ############"
"$PY" examples/make_complete_set_fixture.py --out "$OUT-one-sided" --seconds "$DUR" \
  --stop-no-prints-at 10 > /dev/null
obrec backtest --path "$OUT-one-sided" --strategy complete-set --size 100 \
  --edge-floor 0.0005
