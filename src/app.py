"""Tiny FastAPI app — routes both reproducer endpoints through full
FastAPI/Starlette/ASGI dispatch so the path matches a production worker."""

import asyncio
import random

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from worker import (
    LOCATION_CODES,
    _soap_call,
)

app = FastAPI()


def _env(request: Request):
    """Cloudflare Worker env (KV/secrets/etc.) is stashed on scope by
    workers.asgi.fetch."""
    return request.scope.get("env")


@app.get("/heavy")
async def heavy(request: Request) -> PlainTextResponse:
    """OSError reproducer — single per-request workload. Pick a random
    location, fire 2 SOAP calls in parallel via asyncio.gather.

    Fire ~300+ in parallel via repro-fanout.sh to spawn many cold isolates.
    Each cold isolate's first request makes 2 real upstream SOAP calls;
    at ~1/300 cumulative SOAP-call rate, OSError fires in ZipFile.__del__
    during GC. Request returns 200 regardless — the error fires in a
    finalizer, post-response."""
    env = _env(request)
    location = random.choice(LOCATION_CODES)
    a, b = await asyncio.gather(
        _soap_call(env, location, "GetItemPriceList"),
        _soap_call(env, location, "GetDiscounts"),
    )
    print(f"[REPRO] /heavy {location}: a={len(a)} b={len(b)}")
    return PlainTextResponse("OK")


@app.get("/__test_cron")
async def test_cron(request: Request) -> PlainTextResponse:
    """NoGilError reproducer — heavy in-isolate workload through full
    FastAPI/ASGI dispatch. Mirrors the historical killer cron pattern that
    fired NoGilError at ~30-40% per tick: 53 locations × (3 parallel + 2
    sequential SOAP calls)."""
    import time

    env = _env(request)
    cache = getattr(env, "REPRO_CACHE", None)
    total_start = time.time()

    for i, location in enumerate(LOCATION_CODES):
        start = time.time()
        try:
            await asyncio.gather(
                _soap_call(env, location, "GetItems"),
                _soap_call(env, location, "GetItemPriceList"),
                _soap_call(env, location, "GetDiscounts"),
            )
            await _soap_call(env, location, "GetItems")
            await _soap_call(env, location, "GetCoverages")
        except Exception as e:
            print(f"[REPRO] {location} failed: {type(e).__name__}: {e}")

        if cache is not None:
            try:
                await cache.put(f"repro:{location}", str(time.time()))
            except Exception as e:
                print(f"[REPRO] KV put failed (ignoring): {e}")

        elapsed = time.time() - start
        print(f"[REPRO] Location {i+1}/{len(LOCATION_CODES)} ({location}): {elapsed:.1f}s")

    total = time.time() - total_start
    print(f"[REPRO] All {len(LOCATION_CODES)} locations completed in {total:.1f}s")
    return PlainTextResponse("OK — completed all iterations")


@app.get("/")
async def root() -> PlainTextResponse:
    return PlainTextResponse(
        "Reproducer for cloudflare/workerd#6624.\n"
        "Use /__test_cron for NoGilError (heavy workload).\n"
        "Use /heavy for OSError (fan-out trigger)."
    )
