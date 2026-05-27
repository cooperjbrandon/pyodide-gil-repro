# Pyodide GIL/lifecycle reproducer for Cloudflare Python Workers

Minimal reproducer for two sibling bugs in Pyodide-on-Workers, observed in
production over April–May 2026:

- **NoGilError** at `preparePython` / `initPyInstance` — interpreter
  bootstrap race. Historical trigger fired at ~30-40% per invocation;
  removed from our production code on 2026-04-24 and this minimal repro
  no longer fires it across 22+ heavy invocations. See
  [cloudflare/workerd#6624](https://github.com/cloudflare/workerd/issues/6624).
- **OSError: [Errno 8] Bad file descriptor** at
  `ZipFile.__del__` (`/lib/python313.zip/zipfile/__init__.py` line 1980 →
  2002 → 2102) — GC finalizer race during isolate cleanup. Actively
  firing in this reproducer at ~1/300 cumulative real upstream SOAP calls.
  Request always returns 200 — error is cosmetic but pollutes
  observability with 6 error-level log lines per occurrence.

## Setup

```bash
# 1. Install deps (matches a production worker's import surface).
uv sync

# 2. Point at any real SOAP/HTTP+XML upstream that returns large
#    (~100KB-1MB) XML responses. Edit src/worker.py UPSTREAM_ENDPOINT
#    and UPSTREAM_NS. Mock endpoints (httpbin, etc.) also reproduce
#    OSError but at ~10x lower rate.

# 3. Set upstream credentials (or replace _soap_call to use whatever
#    auth scheme your upstream needs).
wrangler secret put UPSTREAM_USERNAME
wrangler secret put UPSTREAM_PASSWORD

# 4. Deploy.
uv run pywrangler deploy

# 5. Point URL env var in the scripts at your deployed worker.
export URL=https://YOUR-WORKER.workers.dev
```

## Reproducing OSError

```bash
URL=$URL/heavy N=500 PAR=500 ./repro-fanout.sh
```

Expected: ~3-5 occurrences of `OSError: [Errno 8] Bad file descriptor`
from `ZipFile.__del__` in the worker's observability logs within ~5
minutes. Stack trace:

```
Exception ignored in: <function ZipFile.__del__ at ...>
Traceback (most recent call last):
  File "/lib/python313.zip/zipfile/__init__.py", line 1980, in __del__
  File "/lib/python313.zip/zipfile/__init__.py", line 2002, in close
  File "/lib/python313.zip/zipfile/__init__.py", line 2102, in _fpclose
OSError: [Errno 8] Bad file descriptor
```

The rate is roughly per-SOAP-call rather than per-isolate — see
[per-call rate measurement](#per-call-rate-measurement) below.

## Reproducing NoGilError

```bash
URL=$URL/__test_cron N=10 PAR=5 ./repro-cron.sh
```

In our environment this **does not fire NoGilError** despite matching
the historical trigger pattern (53 locations × asyncio.gather over 3
real SOAP calls + 2 sequential, via FastAPI/Starlette/ASGI dispatch,
heavy import tree, KV writes). Across 22+ cumulative invocations,
zero fires. Either a fix landed in the runtime since April or the
trigger lives below userland (specific isolate scheduling, etc.).

## Per-call rate measurement

From our testing in May 2026 against this exact reproducer:

| Pattern                                      | SOAP calls | OSError | Rate    |
|----------------------------------------------|------------|---------|---------|
| `/heavy` × 391 cold isolates (2 SOAP/req)    | ~782       | 2       | ~1/391  |
| `/__test_cron` × 22 invocations (~265 SOAP)  | ~5,830     | ~13     | ~1/450  |
| Production fan-out (different worker)        | —          | ~12/day | ~1/300  |

So the trigger appears to be cumulative real upstream-response processing
volume, **not** cold-isolate fan-out density. Mock upstream endpoints
(httpbin) reproduce at ~10× lower rate; real upstream response size /
TLS chain / chunked-response handling all seem to contribute.

## Files

- `src/worker.py` — Worker entrypoint + shared helpers. Routes through
  `asgi.fetch(_fastapi_app, ...)` to mirror a production dispatch path.
- `src/app.py` — FastAPI app defining `/heavy` and `/__test_cron`.
- `pyproject.toml` — `httpx`, `fastapi`, `pydantic` deps.
- `wrangler.toml` — `compatibility_date = "2026-03-17"`,
  `compatibility_flags = ["python_workers"]`. Cron disabled by default.
- `repro-fanout.sh` — fires N parallel curls at `/heavy` to trigger OSError.
- `repro-cron.sh` — fires N sequential or parallel curls at `/__test_cron`
  to attempt NoGilError reproduction.

## Configuration assumed in our testing

- `compatibility_date = "2026-03-17"`
- `compatibility_flags = ["python_workers"]`
- `pywrangler` from the `workers-py` SDK
- Python 3.13 (Pyodide's bundled version)
- Real upstream SOAP service returning DataSet-style XML (100KB-1MB
  responses, ~1-2s latency, TLS)
