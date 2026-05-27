#!/usr/bin/env bash
# OSError: Bad file descriptor (ZipFile.__del__) reproducer.
#
# Fires N parallel HTTP requests against the /heavy endpoint to force
# Cloudflare to spawn many cold Pyodide isolates. A small fraction will
# trip a finalizer race during cleanup, producing:
#
#   Exception ignored in: <function ZipFile.__del__ at ...>
#   Traceback (most recent call last):
#     File "/lib/python313.zip/zipfile/__init__.py", line 1980, in __del__
#     ...
#   OSError: [Errno 8] Bad file descriptor
#
# Requests themselves return 200; the error fires post-response during GC.
#
# Usage:
#   1. Deploy fresh:  uv run pywrangler deploy
#   2. Set URL env var or edit below to point at your deployed worker.
#   3. Run this:      ./repro-fanout.sh
#   4. Check CF observability for "Bad file descriptor" within ~5 minutes.
set -euo pipefail

URL="${URL:-https://YOUR-WORKER.workers.dev/heavy}"
N="${N:-500}"
PAR="${PAR:-500}"

echo "Firing $N requests at $URL with parallelism $PAR..."
echo

start=$(date +%s)
seq "$N" | xargs -n1 -P"$PAR" -I{} \
  curl -s -o /dev/null -w "%{http_code}\n" "$URL" \
  | sort | uniq -c
end=$(date +%s)

echo
echo "Done in $((end - start))s. Check CF observability for 'Bad file descriptor' errors."
