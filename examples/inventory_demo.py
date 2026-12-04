#!/usr/bin/env python3
"""Runnable inventory example for the keyed ``GET /cache/entries`` API.

The firmware CI use case: before a pipeline runs, hand the service the set of
cache keys it expects to use and ask for size + SHA-256 of each artifact.
The lookup touches only ``<cache_root>/<key>/firmware_target.o`` and
``meta.json`` per key -- it never scans the whole cache directory -- and the
response lists the keys that are missing.

Start the service first, either with Docker Compose::

    docker compose up --build

or locally::

    pip install -r requirements.txt
    PYTHONPATH=src CC_CACHE_ROOT=./.data/cache CC_WORK_ROOT=./.data/work \\
        python -m cc_cache

Then run this example::

    python examples/inventory_demo.py                 # compile a sample key,
                                                      # then inventory it + a
                                                      # deliberately missing key
    python examples/inventory_demo.py <key> [<key>…] # check explicit keys
    CC_BASE_URL=http://127.0.0.1:8000 python examples/inventory_demo.py …

The script is pure standard library. For every returned entry it downloads the
object and re-computes size/SHA-256, proving the inventory record matches the
bytes the download endpoint serves.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = os.environ.get("CC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
# Well-formed 64-hex key that has never been built: used to show missing_keys.
MISSING_KEY = "0" * 64

SAMPLE_BODY = {
    "request_id": "inventory-demo-1",
    "common_headers": [
        {
            "name": "platform.h",
            "content": "#define PLATFORM_BASE_CLK 100000000\n",
        }
    ],
    "board_headers": [
        {"name": "board.h", "content": "#define BOARD_ID (uint16_t)7\n"}
    ],
}


def _request(method: str, path: str, body: dict | None = None, timeout: int = 30):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8"))
        except ValueError:
            return exc.code, {"raw": raw.decode("utf-8", "replace")}
    except urllib.error.URLError as exc:
        raise SystemExit(
            f"cannot reach {BASE}: {exc.reason}\n"
            "Start the service first: `docker compose up --build` "
            "or `PYTHONPATH=src python -m cc_cache`."
        ) from exc


def _download(path: str) -> bytes:
    with urllib.request.urlopen(BASE + path, timeout=60) as resp:
        return resp.read()


def _keyed_url(keys: list[str]) -> str:
    query = urllib.parse.urlencode([("keys", key) for key in keys])
    return f"/cache/entries?{query}"


def main(argv: list[str]) -> int:
    print(f"# Inventory demo against {BASE}")

    status, health = _request("GET", "/health")
    print(f"health: HTTP {status} -> {health}")
    if status != 200 or health.get("status") != "ok":
        print("service is not healthy; aborting.")
        return 1

    explicit_keys = argv[1:]
    receipt = None
    if explicit_keys:
        keys = explicit_keys
        print(f"Checking {len(keys)} caller-supplied key(s).")
    else:
        # Prefer the shipped example request so the demo compiles exactly the
        # payload documented in examples/request.json.
        request_file = Path(__file__).with_name("request.json")
        body = json.loads(request_file.read_text(encoding="utf-8")) if request_file.exists() else SAMPLE_BODY
        status, receipt = _request("POST", "/compile", body)
        print(f"sample compile: HTTP {status} -> cache_status={receipt.get('cache_status')}")
        if status != 200:
            print(json.dumps(receipt, indent=2, ensure_ascii=False))
            return 1
        keys = [receipt["cache_key"], MISSING_KEY]

    # 1) Keyed inventory: direct per-key lookups, no cache-directory scan.
    status, inventory = _request("GET", _keyed_url(keys))
    print(f"\n=== GET {_keyed_url(keys)} (HTTP {status}) ===")
    print(json.dumps(inventory, indent=2, ensure_ascii=False))
    if status != 200:
        print("keyed inventory request failed.")
        return 1

    entries = inventory.get("entries", [])
    missing = inventory.get("missing_keys", [])
    errors = inventory.get("errors", [])

    # 2) Verify every reported digest against the downloadable bytes.
    print("\n=== digest verification against /objects/.../download ===")
    all_match = True
    for entry in entries:
        key = entry["cache_key"]
        blob = _download(f"/objects/{key}/download")
        actual_size = len(blob)
        actual_sha = hashlib.sha256(blob).hexdigest()
        size_ok = actual_size == entry["object_size"]
        sha_ok = actual_sha == entry["object_sha256"]
        match = size_ok and sha_ok
        all_match = all_match and match
        print(
            f"{'OK ' if match else 'MISMATCH'} {key[:16]}… "
            f"size={entry['object_size']} (downloaded {actual_size}) "
            f"sha256={entry['object_sha256'][:16]}…"
        )
        if receipt is not None and key == receipt.get("cache_key"):
            receipt_ok = (
                receipt["object_size"] == entry["object_size"]
                and receipt["object_sha256"] == entry["object_sha256"]
                and receipt["object_sha256"] == actual_sha
            )
            all_match = all_match and receipt_ok
            print(f"    compile receipt agrees: {receipt_ok}")

    if not explicit_keys:
        if MISSING_KEY not in missing:
            print(f"expected the synthetic missing key {MISSING_KEY[:16]}… in missing_keys")
            all_match = False
        else:
            print(f"missing_keys correctly reports the absent key: {MISSING_KEY[:16]}…")

    if errors:
        print(f"backfill/inventory errors reported: {json.dumps(errors, ensure_ascii=False)}")
        all_match = False

    # 3) The legacy no-argument listing still returns the original format.
    status, listing = _request("GET", "/cache/entries")
    print(f"\n=== legacy full listing (HTTP {status}, count={listing.get('count')}) ===")
    for item in listing.get("entries", [])[:5]:
        print(f"  {item['cache_key'][:16]}… {item['object_size']:>6} {item['object_sha256'][:16]}…")
    if listing.get("count", 0) > 5:
        print(f"  … and {listing['count'] - 5} more")
    if set(listing.keys()) != {"count", "entries"}:
        print("legacy listing shape changed unexpectedly.")
        all_match = False

    print("\nInventory demo checks passed." if all_match else "\nInventory demo FAILED checks.")
    return 0 if all_match else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
