"""Tests for keyed ``GET /cache/entries`` inventory and digest backfill.

Covers the firmware-CI pre-check contract:

  * query size + SHA-256 for an explicit key set without scanning the root;
  * missing keys are listed; no keys keeps the original listing format;
  * receipts / inventory digests equal the downloaded bytes;
  * new builds publish size+digest with the artifact;
  * old volumes without digests get one coalesced per-key backfill shared by
    concurrent inventory and compile hits;
  * backfill write failures name the key, downloads keep working, retry works;
  * a slow backfill for one key does not delay digested keys;
  * saved digests are reused without reading object bodies, including across
    fresh CompileCache instances (restart simulation).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import time

import httpx
import pytest

from cc_cache import config
from cc_cache.app import create_app
from cc_cache.cache import CompileCache, sha256_file
from cc_cache.models import CompileRequest, HeaderFile


def make_request(value: int = 1, name: str = "h.h") -> CompileRequest:
    return CompileRequest(
        common_headers=[HeaderFile(name=name, content=f"#define X {value}\n")]
    )


def body_for(value: int = 1, name: str = "h.h") -> dict:
    return {
        "common_headers": [{"name": name, "content": f"#define X {value}\n"}],
        "board_headers": [],
    }


def strip_published_digest(cache_root: pathlib.Path, key: str) -> None:
    """Rewrite meta.json as an old-volume record without digest fields."""
    meta_path = cache_root / key / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.pop("object_size", None)
    meta.pop("object_sha256", None)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


def direct_digest(cache_root: pathlib.Path, key: str) -> tuple[int, str]:
    return sha256_file(cache_root / key / "firmware_target.o")


# --------------------------------------------------------------------------- #
# Keyed query basics
# --------------------------------------------------------------------------- #
async def test_keyed_entries_match_compile_receipt_and_download(client):
    r = await client.post("/compile", json=body_for(101))
    assert r.status_code == 200, r.text
    receipt = r.json()
    key = receipt["cache_key"]

    resp = await client.get("/cache/entries", params={"keys": key})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["missing_keys"] == []
    assert data["errors"] == []
    assert data["count"] == 1
    entry = data["entries"][0]
    assert set(entry.keys()) == {"cache_key", "object_size", "object_sha256"}
    assert entry["cache_key"] == key

    download = await client.get(f"/objects/{key}/download")
    assert download.status_code == 200
    blob = download.content
    assert entry["object_size"] == len(blob)
    assert entry["object_sha256"] == hashlib.sha256(blob).hexdigest()
    # Compile receipt, inventory and downloaded bytes all agree.
    assert receipt["object_size"] == entry["object_size"]
    assert receipt["object_sha256"] == entry["object_sha256"]


async def test_keyed_query_lists_missing_keys_in_order_and_dedupes(client):
    built = (await client.post("/compile", json=body_for(202))).json()
    present = built["cache_key"]
    missing_a = "a" * 64
    missing_b = "b" * 64  # valid lowercase hex, never built

    resp = await client.get(
        "/cache/entries",
        params=[("keys", present), ("keys", missing_a), ("keys", present), ("keys", missing_b)],
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["missing_keys"] == [missing_a, missing_b]
    assert [e["cache_key"] for e in data["entries"]] == [present]
    assert data["count"] == 1
    assert data["errors"] == []

    only_missing = await client.get("/cache/entries", params={"keys": missing_a})
    md = only_missing.json()
    assert md["count"] == 0
    assert md["entries"] == []
    assert md["missing_keys"] == [missing_a]


MISSING_ZERO = "0" * 64


@pytest.mark.parametrize(
    "url_template,expected_missing",
    [
        ("/cache/entries?keys={k}", []),
        (f"/cache/entries?keys={{k}},{MISSING_ZERO}", [MISSING_ZERO]),
        ("/cache/entries?cache_keys={k}", []),
        ("/cache/entries?cache_key={k}", []),
        ("/cache/entries?key={k}", []),
        ("/cache/entries?keys={k}&keys={k}", []),
    ],
)
async def test_key_parameter_shapes_all_accepted(client, url_template, expected_missing):
    key = (await client.post("/compile", json=body_for(303))).json()["cache_key"]
    resp = await client.get(url_template.format(k=key))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert [e["cache_key"] for e in data["entries"]] == [key]
    assert data["missing_keys"] == expected_missing


async def test_post_keyed_entries_accepts_json_body(client):
    key = (await client.post("/compile", json=body_for(404))).json()["cache_key"]
    missing = "c" * 64

    r1 = await client.post("/cache/entries", json={"keys": [key, missing]})
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert [e["cache_key"] for e in d1["entries"]] == [key]
    assert d1["missing_keys"] == [missing]

    r2 = await client.post("/cache/entries", json={"cache_keys": [key]})
    assert r2.status_code == 200 and r2.json()["entries"][0]["cache_key"] == key

    r3 = await client.post("/cache/entries", json=[key])
    assert r3.status_code == 200 and r3.json()["entries"][0]["cache_key"] == key


async def test_malformed_key_is_400(client):
    resp = await client.get("/cache/entries?keys=xyz")
    assert resp.status_code == 400
    # A well-formed key mixed with a bad one is rejected before FS access.
    resp2 = await client.get("/cache/entries?keys=" + "d" * 64 + "&keys=nope")
    assert resp2.status_code == 400


async def test_unkeyed_listing_keeps_original_format(client):
    key = (await client.post("/compile", json=body_for(505))).json()["cache_key"]
    resp = await client.get("/cache/entries")
    assert resp.status_code == 200
    data = resp.json()
    assert set(data.keys()) == {"count", "entries"}
    assert data["count"] == len(data["entries"]) == 1
    entry = data["entries"][0]
    assert set(entry.keys()) == {"cache_key", "object_size", "object_sha256"}
    assert entry["cache_key"] == key
    assert len(entry["object_sha256"]) == 64
    assert entry["object_size"] > 0


async def test_keyed_query_never_iterates_cache_root(client, cache_env, monkeypatch):
    cache_root, _ = cache_env
    key = (await client.post("/compile", json=body_for(606))).json()["cache_key"]
    # An unrelated child that a full directory scan would enumerate.
    (cache_root / "unrelated-directory").mkdir()

    real_iterdir = pathlib.Path.iterdir
    root_scans: list[pathlib.Path] = []

    def spy_iterdir(self):
        if self == cache_root:
            root_scans.append(self)
        return real_iterdir(self)

    monkeypatch.setattr(pathlib.Path, "iterdir", spy_iterdir)

    resp = await client.get("/cache/entries", params={"keys": key})
    assert resp.status_code == 200, resp.text
    assert resp.json()["entries"][0]["cache_key"] == key
    assert root_scans == []  # keyed lookup uses direct paths only

    # The unkeyed listing still scans the root (that is its job).
    listing = await client.get("/cache/entries")
    assert listing.status_code == 200
    assert root_scans == [cache_root]


# --------------------------------------------------------------------------- #
# Old-volume backfill + persistence / restart
# --------------------------------------------------------------------------- #
async def test_old_volume_backfill_persists_digest_and_survives_restart(
    cache_env, monkeypatch
):
    cache_root, _ = cache_env
    c1 = CompileCache()
    out = await c1.get_or_build(make_request(7))
    assert out.ok
    key = out.cache_key
    expected_size, expected_sha = direct_digest(cache_root, key)

    # Simulate a volume written by the old service: meta.json has no digest.
    strip_published_digest(cache_root, key)
    assert "object_sha256" not in json.loads((cache_root / key / "meta.json").read_text())

    digest = await c1.resolve_digest(key)
    assert digest.source == "backfilled"
    assert digest.persisted is True
    assert digest.object_size == expected_size
    assert digest.object_sha256 == expected_sha

    saved_meta = json.loads((cache_root / key / "meta.json").read_text())
    assert saved_meta["object_size"] == expected_size
    assert saved_meta["object_sha256"] == expected_sha
    # Old build record metadata is preserved by the merge write.
    assert saved_meta["cache_key"] == key
    assert "gcc_command" in saved_meta

    # Simulate a process restart: a brand-new cache object + app, and any
    # attempt to hash the object body is a test failure.
    c2 = CompileCache()

    def forbid_body_hash(self, obj_path):
        raise AssertionError(f"object body re-read after digest saved: {obj_path}")

    monkeypatch.setattr(CompileCache, "_hash_object", forbid_body_hash)

    restarted = await c2.resolve_digest(key)
    assert restarted.source == "meta"
    assert restarted.object_sha256 == expected_sha

    records = await c2.list_entries()
    assert records == [
        {"cache_key": key, "object_size": expected_size, "object_sha256": expected_sha}
    ]

    # The HTTP compile receipt for the same request also uses the saved
    # digest without touching the object body.
    app = create_app(c2)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://cc-cache") as ac:
        r = await ac.post("/compile", json=body_for(7))
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["cache_key"] == key
        assert j["cache_status"] == "hit"
        assert j["object_size"] == expected_size
        assert j["object_sha256"] == expected_sha


async def test_corrupt_meta_triggers_backfill_and_repair(client, cache_env):
    cache_root, _ = cache_env
    key = (await client.post("/compile", json=body_for(707))).json()["cache_key"]
    meta_path = cache_root / key / "meta.json"
    meta_path.write_text("{this is not json", encoding="utf-8")

    resp = await client.get("/cache/entries", params={"keys": key})
    assert resp.status_code == 200, resp.text
    entry = resp.json()["entries"][0]
    expected_size, expected_sha = direct_digest(cache_root, key)
    assert entry["object_size"] == expected_size
    assert entry["object_sha256"] == expected_sha

    repaired = json.loads(meta_path.read_text(encoding="utf-8"))
    assert repaired["object_sha256"] == expected_sha


# --------------------------------------------------------------------------- #
# Coalescing under concurrency
# --------------------------------------------------------------------------- #
async def test_concurrent_inventory_and_compile_hit_share_one_backfill(
    client, cache_env, monkeypatch
):
    cache_root, _ = cache_env
    payload = body_for(808)
    built = await client.post("/compile", json=payload)
    assert built.status_code == 200, built.text
    key = built.json()["cache_key"]
    strip_published_digest(cache_root, key)
    expected_size, expected_sha = direct_digest(cache_root, key)

    calls = {"hash": 0}
    original_hash = CompileCache._hash_object

    def slow_counting_hash(self, obj_path):
        calls["hash"] += 1
        time.sleep(0.5)  # widen the coalescing window
        return original_hash(self, obj_path)

    monkeypatch.setattr(CompileCache, "_hash_object", slow_counting_hash)

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    entries_task = asyncio.create_task(
        client.get("/cache/entries", params=[("keys", key)])
    )
    compile_task = asyncio.create_task(client.post("/compile", json=payload))
    entries_resp, compile_resp = await asyncio.gather(entries_task, compile_task)
    elapsed = loop.time() - t0

    assert entries_resp.status_code == 200, entries_resp.text
    edata = entries_resp.json()
    assert edata["missing_keys"] == [] and edata["errors"] == []
    assert edata["entries"][0] == {
        "cache_key": key,
        "object_size": expected_size,
        "object_sha256": expected_sha,
    }

    assert compile_resp.status_code == 200, compile_resp.text
    cj = compile_resp.json()
    assert cj["cache_key"] == key
    assert cj["cache_status"] == "hit"
    assert cj["object_size"] == expected_size
    assert cj["object_sha256"] == expected_sha

    # Exactly one body hash / backfill shared by both callers.
    assert calls["hash"] == 1
    assert elapsed >= 0.45  # the shared slow backfill actually ran


async def test_concurrent_resolve_digest_shares_one_backfill(comp_cache, monkeypatch):
    out = await comp_cache.get_or_build(make_request(9))
    key = out.cache_key
    strip_published_digest(config.CACHE_ROOT, key)

    calls = {"hash": 0}
    original_hash = CompileCache._hash_object

    def counting_hash(self, obj_path):
        calls["hash"] += 1
        time.sleep(0.3)
        return original_hash(self, obj_path)

    monkeypatch.setattr(CompileCache, "_hash_object", counting_hash)

    digests = await asyncio.gather(
        comp_cache.resolve_digest(key),
        comp_cache.resolve_digest(key),
        comp_cache.resolve_digest(key),
    )
    assert calls["hash"] == 1
    assert len({d.object_sha256 for d in digests}) == 1
    assert all(d.source == "backfilled" and d.persisted for d in digests)


# --------------------------------------------------------------------------- #
# Backfill write failures
# --------------------------------------------------------------------------- #
async def test_backfill_write_failure_names_key_download_ok_and_retries(
    client, cache_env, monkeypatch
):
    cache_root, _ = cache_env
    key = (await client.post("/compile", json=body_for(909))).json()["cache_key"]
    strip_published_digest(cache_root, key)
    expected_size, expected_sha = direct_digest(cache_root, key)

    state = {"fail_write": True}
    original_write = CompileCache._write_digest_meta

    def flaky_write_meta(self, cache_key, size, sha):
        if state["fail_write"]:
            raise OSError("simulated meta.json write failure")
        return original_write(self, cache_key, size, sha)

    monkeypatch.setattr(CompileCache, "_write_digest_meta", flaky_write_meta)

    # First inventory: the key is pointed out via errors; the computed digest
    # is still returned and the object remains downloadable.
    r1 = await client.get("/cache/entries", params={"keys": key})
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["missing_keys"] == []
    assert d1["entries"][0]["object_sha256"] == expected_sha
    error = next(e for e in d1["errors"] if e["cache_key"] == key)
    assert error["error"] == "digest_backfill_write_failed"
    assert "simulated meta.json write failure" in error["detail"]

    download = await client.get(f"/objects/{key}/download")
    assert download.status_code == 200
    assert len(download.content) == expected_size
    assert hashlib.sha256(download.content).hexdigest() == expected_sha

    # Nothing was persisted, so the old record still lacks a digest.
    meta = json.loads((cache_root / key / "meta.json").read_text())
    assert "object_sha256" not in meta

    # Recover the write path and retry: backfill succeeds and is saved.
    state["fail_write"] = False
    r2 = await client.get("/cache/entries", params={"keys": key})
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["errors"] == []
    assert d2["entries"][0] == {
        "cache_key": key,
        "object_size": expected_size,
        "object_sha256": expected_sha,
    }
    saved = json.loads((cache_root / key / "meta.json").read_text())
    assert saved["object_sha256"] == expected_sha

    # A following compile hit reports the same receipt without re-hashing.
    rc = await client.post("/compile", json=body_for(909))
    assert rc.status_code == 200, rc.text
    assert rc.json()["object_sha256"] == expected_sha


async def test_backfill_disk_permission_failure_then_retry(client, cache_env):
    cache_root, _ = cache_env
    key = (await client.post("/compile", json=body_for(1001))).json()["cache_key"]
    strip_published_digest(cache_root, key)
    expected_sha = direct_digest(cache_root, key)[1]
    entry_dir = cache_root / key

    os.chmod(entry_dir, 0o555)  # read/execute only: meta write must fail
    try:
        r1 = await client.get("/cache/entries", params={"keys": key})
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        assert any(e["cache_key"] == key for e in d1["errors"])

        download = await client.get(f"/objects/{key}/download")
        assert download.status_code == 200
        assert hashlib.sha256(download.content).hexdigest() == expected_sha
    finally:
        os.chmod(entry_dir, 0o755)  # always restore so tmp cleanup works

    r2 = await client.get("/cache/entries", params={"keys": key})
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["errors"] == []
    assert d2["entries"][0]["object_sha256"] == expected_sha
    assert json.loads((entry_dir / "meta.json").read_text())["object_sha256"] == expected_sha


# --------------------------------------------------------------------------- #
# Slow backfill isolation
# --------------------------------------------------------------------------- #
async def test_slow_backfill_for_one_key_does_not_block_digested_keys(
    client, cache_env, monkeypatch
):
    cache_root, _ = cache_env
    slow_body = body_for(1111, name="slow.h")
    fast_body = body_for(2222, name="fast.h")

    slow_key = (await client.post("/compile", json=slow_body)).json()["cache_key"]
    fast_key = (await client.post("/compile", json=fast_body)).json()["cache_key"]
    strip_published_digest(cache_root, slow_key)
    # fast_key keeps its published meta digest.

    original_hash = CompileCache._hash_object

    def slow_hash(self, obj_path):
        time.sleep(1.0)  # simulate a slow backfill for the old key
        return original_hash(self, obj_path)

    monkeypatch.setattr(CompileCache, "_hash_object", slow_hash)

    loop = asyncio.get_running_loop()
    t_start = loop.time()
    slow_task = asyncio.create_task(
        client.get("/cache/entries", params={"keys": slow_key})
    )
    await asyncio.sleep(0.15)  # let the slow backfill enter its worker thread

    t0 = loop.time()
    fast_entries = await client.get("/cache/entries", params={"keys": fast_key})
    fast_inventory_elapsed = loop.time() - t0

    t0 = loop.time()
    fast_compile = await client.post("/compile", json=fast_body)
    fast_compile_elapsed = loop.time() - t0

    slow_resp = await slow_task
    slow_elapsed = loop.time() - t_start

    assert fast_entries.status_code == 200, fast_entries.text
    assert fast_entries.json()["entries"][0]["cache_key"] == fast_key
    assert fast_compile.status_code == 200, fast_compile.text
    assert fast_compile.json()["cache_status"] == "hit"
    # Digested keys must answer while the other key's backfill is still running.
    assert fast_inventory_elapsed < 0.6, fast_inventory_elapsed
    assert fast_compile_elapsed < 0.6, fast_compile_elapsed

    assert slow_resp.status_code == 200, slow_resp.text
    slow_data = slow_resp.json()
    assert slow_data["entries"][0]["cache_key"] == slow_key
    assert slow_data["errors"] == []
    assert slow_elapsed >= 0.9  # the slowed backfill really took its time
