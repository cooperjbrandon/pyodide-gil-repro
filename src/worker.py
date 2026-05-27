"""
Minimal reproduction for Pyodide bugs on Cloudflare Python Workers.

Related issue: https://github.com/cloudflare/workerd/issues/6624

Two endpoints, two bugs:
  /__test_cron — heavy in-isolate workload (53 iterations of 3 parallel +
                 2 sequential SOAP calls against a real upstream).
                 Historically triggered NoGilError at preparePython /
                 initPyInstance during scheduled() invocations.
  /heavy       — single per-request workload (2 SOAP calls via
                 asyncio.gather). Triggers OSError: [Errno 8] Bad file
                 descriptor at ZipFile.__del__ during GC, at ~1/300 rate.

Both endpoints route through FastAPI/Starlette via asgi.fetch (see app.py)
to mirror a real production dispatch path.

Deploy:
  uv sync
  wrangler secret put UPSTREAM_USERNAME
  wrangler secret put UPSTREAM_PASSWORD
  uv run pywrangler deploy

Trigger:
  N=10 PAR=5 ./repro-cron.sh    # NoGilError test (heavy workload)
  N=500 PAR=500 ./repro-fanout.sh  # OSError test (cold-isolate fan-out)
"""

import asyncio
import time
import xml.etree.ElementTree as ET

import httpx

# --- IMPORT BLOAT ---
# Bug fires inside preparePython / initPyInstance — the path where Python
# imports run. A larger import tree (more entries loaded from
# /lib/python313.zip) seems to widen the vulnerable window.

import fastapi  # noqa: F401
import pydantic  # noqa: F401
import starlette  # noqa: F401
import starlette.applications  # noqa: F401
import starlette.routing  # noqa: F401
import starlette.responses  # noqa: F401

import base64  # noqa: F401
import collections  # noqa: F401
import collections.abc  # noqa: F401
import concurrent.futures  # noqa: F401
import contextlib  # noqa: F401
import csv  # noqa: F401
import dataclasses  # noqa: F401
import datetime  # noqa: F401
import decimal  # noqa: F401
import email.utils  # noqa: F401
import enum  # noqa: F401
import functools  # noqa: F401
import gzip  # noqa: F401
import hashlib  # noqa: F401
import heapq  # noqa: F401
import hmac  # noqa: F401
import html  # noqa: F401
import http  # noqa: F401
import http.client  # noqa: F401
import inspect  # noqa: F401
import io  # noqa: F401
import ipaddress  # noqa: F401
import itertools  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import mimetypes  # noqa: F401
import operator  # noqa: F401
import pathlib  # noqa: F401
import pickle  # noqa: F401
import pprint  # noqa: F401
import queue  # noqa: F401
import random  # noqa: F401
import re  # noqa: F401
import secrets  # noqa: F401
import shlex  # noqa: F401
import statistics  # noqa: F401
import string  # noqa: F401
import struct  # noqa: F401
import tempfile  # noqa: F401
import textwrap  # noqa: F401
import traceback  # noqa: F401
import types  # noqa: F401
import typing  # noqa: F401
import unicodedata  # noqa: F401
import urllib  # noqa: F401
import urllib.parse  # noqa: F401
import urllib.request  # noqa: F401
import uuid  # noqa: F401
import warnings  # noqa: F401
import weakref  # noqa: F401
import zipfile  # noqa: F401
import zlib  # noqa: F401

import asgi
from workers import WorkerEntrypoint

SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"

# --- Real upstream endpoint ---
# Point this at any real SOAP/HTTP+XML upstream that returns large (~100KB-1MB)
# responses. The bug rate is roughly proportional to cumulative real upstream
# calls processed by the worker — mock endpoints (httpbin, etc.) reproduce at
# ~10x lower rate, real upstreams reproduce at ~1/300 per SOAP call.
UPSTREAM_ENDPOINT = "https://YOUR-SOAP-UPSTREAM.example.com/path/to/endpoint"
UPSTREAM_NS = "http://example.com/upstream-namespace"

# 53 generic location identifiers — used to cycle a single heavy invocation
# across multiple targets so each request makes ~265 real upstream calls.
LOCATION_CODES = [f"loc-{i:03d}" for i in range(1, 54)]


def _envelope(method: str, params: dict) -> str:
    """SOAP envelope shaped like an ASMX endpoint expects."""
    body = ""
    for k, v in params.items():
        escaped = (str(v) if v is not None else "")
        escaped = (
            escaped.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace("'", "&apos;").replace('"', "&quot;")
        )
        body += f"<tem:{k}>{escaped}</tem:{k}>"
    return f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="{SOAP_NS}" xmlns:tem="{UPSTREAM_NS}">
  <soap:Body>
    <tem:{method}>
      {body}
    </tem:{method}>
  </soap:Body>
</soap:Envelope>"""


async def _soap_call(env, location_code: str, method: str, params: dict | None = None) -> list[dict]:
    """One real upstream SOAP call + XML parse."""
    auth = {
        "pLocationCode": location_code,
        "pUsername": getattr(env, "UPSTREAM_USERNAME", ""),
        "pPassword": getattr(env, "UPSTREAM_PASSWORD", ""),
    }
    envelope = _envelope(method, {**auth, **(params or {})})
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            UPSTREAM_ENDPOINT,
            content=envelope,
            headers={
                "Content-Type": "text/xml; charset=utf-8",
                "SOAPAction": f"{UPSTREAM_NS}/{method}",
            },
        )
    return _parse_response(resp.text)


def _parse_response(xml_text: str) -> list[dict]:
    """Parse SOAP DataSet-style XML into a list of dicts."""
    root = ET.fromstring(xml_text)
    body = root.find(f"{{{SOAP_NS}}}Body")
    if body is None:
        return []

    response_el = list(body)[0] if len(list(body)) > 0 else None
    if response_el is None:
        return []

    result_el = None
    for child in response_el:
        if "Result" in child.tag:
            result_el = child
            break
    if result_el is None:
        return []

    results = []
    for child in result_el:
        tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
        if tag == "diffgram":
            for dataset in child:
                for row in dataset:
                    record = {}
                    for field in row:
                        fn = field.tag.split("}")[-1] if "}" in field.tag else field.tag
                        record[fn] = field.text
                    results.append(record)
    return results


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        # All HTTP routes go through FastAPI/ASGI to mirror a production
        # dispatch path. /__test_cron and /heavy routes live in app.py.
        return await asgi.fetch(_fastapi_app, request.js_object, self.env)

    async def scheduled(self, event, env, ctx):
        """Cron trigger — bypasses ASGI (matches production cron behavior)."""
        await self._do_concurrent_work()

    async def _do_concurrent_work(self):
        """Heavy in-isolate workload that historically triggered NoGilError:
        - Iterate all 53 locations
        - Per location: 3 SOAP calls via asyncio.gather + 2 sequential calls
        - Optional KV write per location if REPRO_CACHE binding exists
        """
        cache = getattr(self.env, "REPRO_CACHE", None)
        total_start = time.time()

        for i, location in enumerate(LOCATION_CODES):
            start = time.time()
            try:
                await asyncio.gather(
                    _soap_call(self.env, location, "GetItems"),
                    _soap_call(self.env, location, "GetItemPriceList"),
                    _soap_call(self.env, location, "GetDiscounts"),
                )
                await _soap_call(self.env, location, "GetItems")
                await _soap_call(self.env, location, "GetCoverages")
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


# Import FastAPI app at module load (after helpers are defined). This forces
# the full FastAPI/Starlette/Pydantic tree to evaluate during preparePython /
# initPyInstance — exactly where NoGilError fires.
from app import app as _fastapi_app  # noqa: E402
