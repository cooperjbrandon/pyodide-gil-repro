#!/usr/bin/env bash
# NoGilError reproducer — runs /__test_cron N times.
#
# /__test_cron does a heavy in-isolate workload (53 locations × 5 real
# upstream SOAP calls each, ~3 min/run). Historically fired NoGilError
# at ~30-40% per invocation; a single run is too small a sample.
#
# Usage:
#   ./repro-cron.sh              # 10 sequential runs
#   N=20 ./repro-cron.sh         # 20 sequential runs
#   N=10 PAR=5 ./repro-cron.sh   # 10 runs total, 5 in parallel at a time
#
# Set URL env var or edit below to point at your deployed worker.
# Check CF observability for `NoGilError` after the script finishes.
set -uo pipefail

URL="${URL:-https://YOUR-WORKER.workers.dev/__test_cron}"
N="${N:-10}"
PAR="${PAR:-1}"

echo "Firing $N /__test_cron requests at $URL (parallelism $PAR)..."
echo "Each run takes ~2-3 min (53 locations × 5 real upstream SOAP calls each)."
echo

start=$(date +%s)
seq "$N" | xargs -n1 -P"$PAR" -I{} sh -c '
  i="$1"
  url="$2"
  t0=$(date +%s)
  body=$(curl -s --max-time 600 -w "\n%{http_code}" "$url" || echo "CURL_FAILED")
  t1=$(date +%s)
  status=$(printf "%s" "$body" | tail -n1)
  msg=$(printf "%s" "$body" | sed "\$d")
  echo "  run $i: HTTP $status in $((t1 - t0))s — ${msg:0:60}"
' _ {} "$URL"
end=$(date +%s)

echo
echo "Done in $((end - start))s. Check CF observability for 'NoGilError' or other errors."
