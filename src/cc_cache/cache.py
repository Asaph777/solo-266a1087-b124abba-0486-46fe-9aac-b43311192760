"""Compilation cache engine.

Cache identity
--------------
A cache key is derived from exactly what the preprocessor can observe:

  * the merged effective header setone record per surviving file name,
    tagged with its origin group (``board`` / ``common``), file name and
    full content; board headers override same-named common headers;
  * the fixed built-in target source;
  * the GCC binary name and flag vector.

Two submissions compile the same object iff all of the above are byte
identical. Adding a board header that shadows a common header changes the
record (group + content), so the stale common-only artifact can never hit.

Concurrency
-----------
Per-key asyncio locks coalesce equivalent concurrent misses into a single
GCC invocation; waiters observe ``cache_status=concurrent_dedup``. Different
keys use independent per-key locks and are built in parallel by a bounded
thread pool. Builds happen in private temp directories; artifacts are moved
into the content-addressed cache only after GCC exits successfully, so a
failed build never removes or corrupts existing artifacts.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import config
from .models import CompileRequest

logger = logging.getLogger("cc_cache")

# Cache keys and recorded object digests are lowercase SHA-256 hex.
_CACHE_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
_DIGEST_RE = _CACHE_KEY_RE


def is_cache_key(value: str) -> bool:
    """True for the 64-char lowercase hex form used as a cache directory name."""
    return bool(_CACHE_KEY_RE.match(value))


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> Tuple[int, str]:
    """Return ``(size_bytes, sha256_hex)`` for a file, streaming it once."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


@dataclass
class EffectiveHeader:
    group: str          # "board" | "common"
    name: str
    content: str

    def as_record(self) -> dict:
        return {"group": self.group, "name": self.name, "content": self.content}


@dataclass
class BuildOutcome:
    ok: bool
    cache_status: str                       # hit | miss | concurrent_dedup
    cache_key: str
    object_path: Optional[Path] = None
    diagnostics: Optional[str] = None
    gcc_command: List[str] = field(default_factory=list)
    effective: List[EffectiveHeader] = field(default_factory=list)
    # Size/digest of the committed artifact, published together with the file
    # in meta.json for freshly built entries. None for plain hits, which go
    # through CompileCache.resolve_digest (and may trigger a shared backfill).
    object_size: Optional[int] = None
    object_sha256: Optional[str] = None


@dataclass(frozen=True)
class ArtifactDigest:
    """Size and SHA-256 of one published ``firmware_target.o``."""

    cache_key: str
    object_size: int
    object_sha256: str
    source: str = "meta"          # "meta": read from the published record
                                  # "backfilled": computed from the object body
    persisted: bool = True        # False when the backfill computed the digest
                                  # but failed to write it into meta.json
    persist_error: Optional[str] = None


@dataclass
class EntryQueryResult:
    """Outcome of a keyed ``/cache/entries`` lookup."""

    entries: List[dict] = field(default_factory=list)
    missing_keys: List[str] = field(default_factory=list)
    errors: List[dict] = field(default_factory=list)


class CompileCache:
    def __init__(self) -> None:
        config.ensure_dirs()
        self._key_locks: Dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()
        self._pool = asyncio.BoundedSemaphore(config.MAX_PARALLEL_BUILDS)
        # Coalesced digest backfills: at most one body hash + meta write per
        # key at a time within this single service process. Concurrent
        # inventory queries and compile hits for the same old key await the
        # same task and share its result.
        self._digest_tasks: Dict[str, "asyncio.Task[ArtifactDigest]"] = {}

    # ------------------------------------------------------------------ #
    # Header merge + cache key
    # ------------------------------------------------------------------ #
    @staticmethod
    def merge_headers(req: CompileRequest) -> List[EffectiveHeader]:
        """Common headers first, board headers overriding same names."""
        merged: Dict[str, EffectiveHeader] = {}
        for hdr in req.common_headers:
            merged[hdr.name] = EffectiveHeader("common", hdr.name, hdr.content)
        for hdr in req.board_headers:
            merged[hdr.name] = EffectiveHeader("board", hdr.name, hdr.content)
        return [merged[name] for name in sorted(merged)]

    @staticmethod
    def compute_cache_key(effective: List[EffectiveHeader]) -> str:
        h = hashlib.sha256()
        target_bytes = config.TARGET_SOURCE.read_bytes()
        h.update(b"target|")
        h.update(str(len(target_bytes)).encode())
        h.update(b"|")
        h.update(target_bytes)

        h.update(b"gcc|")
        gcc_vec = ([config.GCC_BIN] + config.GCC_FLAGS)
        gcc_blob = "\x00".join(gcc_vec).encode()
        h.update(str(len(gcc_blob)).encode())
        h.update(b"|")
        h.update(gcc_blob)

        h.update(b"headers|")
        h.update(str(len(effective)).encode())
        for eh in effective:
            record = eh.as_record()
            for field_name in ("group", "name", "content"):
                blob = record[field_name].encode()
                h.update(b"|f|")
                h.update(str(len(blob)).encode())
                h.update(b"|")
                h.update(blob)
        return h.hexdigest()

    def artifact_path(self, cache_key: str) -> Path:
        return self._artifact_paths(cache_key)[0]

    def _display_gcc_command(self) -> List[str]:
        """Command vector reported for cache hits (no invocation happens)."""
        return [config.GCC_BIN] + config.GCC_FLAGS + [
            "-I<include-dir>",
            "firmware_target.c",
            "-o",
            "firmware_target.o",
        ]

    def _artifact_paths(self, cache_key: str) -> Tuple[Path, Path]:
        entry = config.CACHE_ROOT / cache_key
        return entry / "firmware_target.o", entry / "meta.json"

    # ------------------------------------------------------------------ #
    # Published digests + coalesced old-volume backfill
    # ------------------------------------------------------------------ #
    def _read_meta_dict(self, cache_key: str) -> Optional[dict]:
        _, meta_path = self._artifact_paths(cache_key)
        try:
            with open(meta_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            # Missing or corrupt meta.json: treat the entry as undigested.
            return None
        return data if isinstance(data, dict) else None

    def _saved_digest(self, cache_key: str) -> Optional[ArtifactDigest]:
        """Read the published size/digest from meta.json.

        Only a small JSON file and a ``stat`` are touched: the object body is
        never read once its digest has been published (and this remains true
        after a process restart). A size mismatch means the record is out of
        sync with the immutable artifact and triggers a backfill.
        """
        meta = self._read_meta_dict(cache_key)
        if meta is None:
            return None
        sha = meta.get("object_sha256")
        size = meta.get("object_size")
        if not (isinstance(sha, str) and _DIGEST_RE.match(sha)):
            return None
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return None
        obj_path = self.artifact_path(cache_key)
        try:
            if obj_path.stat().st_size != size:
                return None
        except OSError:
            return None
        return ArtifactDigest(cache_key, size, sha, source="meta")

    async def resolve_digest(self, cache_key: str) -> ArtifactDigest:
        """Return the artifact size/SHA-256, backfilling an old entry once.

        A recorded digest is served straight from meta.json. Otherwise the
        first caller starts one per-key backfill task; every concurrent
        caller (inventory or compile hit) awaits that same task, so the
        object body is hashed and the record written exactly once per
        backfill round.
        """
        saved = self._saved_digest(cache_key)
        if saved is not None:
            return saved

        task = self._digest_tasks.get(cache_key)
        if task is None or task.done():
            task = asyncio.create_task(self._backfill_digest(cache_key))
            self._digest_tasks[cache_key] = task
            task.add_done_callback(
                lambda finished, key=cache_key: self._discard_digest_task(key, finished)
            )
        return await task

    def _discard_digest_task(
        self, cache_key: str, task: "asyncio.Task[ArtifactDigest]"
    ) -> None:
        if self._digest_tasks.get(cache_key) is task:
            self._digest_tasks.pop(cache_key, None)

    async def _backfill_digest(self, cache_key: str) -> ArtifactDigest:
        # Hashing (and any test delay) runs in a worker thread so a slow
        # backfill for one key never blocks the event loop or other keys.
        return await asyncio.to_thread(self._backfill_digest_sync, cache_key)

    def _backfill_digest_sync(self, cache_key: str) -> ArtifactDigest:
        obj_path, _ = self._artifact_paths(cache_key)
        if config.DIGEST_BACKFILL_DELAY > 0:
            time.sleep(config.DIGEST_BACKFILL_DELAY)
        size, sha = self._hash_object(obj_path)

        persist_error: Optional[str] = None
        try:
            self._write_digest_meta(cache_key, size, sha)
        except OSError as exc:
            # The bytes were hashed successfully and the file is immutable;
            # only the digest record could not be persisted. Return the
            # digest together with the failure so callers can name the key,
            # while the download endpoint keeps serving the object. No
            # digest was saved, so the next query retries the backfill.
            persist_error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "digest backfill write failed key=%s: %s", cache_key, persist_error
            )
        return ArtifactDigest(
            cache_key=cache_key,
            object_size=size,
            object_sha256=sha,
            source="backfilled",
            persisted=persist_error is None,
            persist_error=persist_error,
        )

    def _hash_object(self, obj_path: Path) -> Tuple[int, str]:
        # Seam for tests/spies; the streaming implementation lives in sha256_file.
        return sha256_file(obj_path)

    def _write_digest_meta(self, cache_key: str, size: int, sha: str) -> None:
        """Merge the digest fields into meta.json via atomic temp+rename."""
        _, meta_path = self._artifact_paths(cache_key)
        meta = self._read_meta_dict(cache_key) or {}
        meta["cache_key"] = cache_key
        meta["object_size"] = size
        meta["object_sha256"] = sha

        entry_dir = meta_path.parent
        fd, tmp_name = tempfile.mkstemp(prefix=".meta-", suffix=".tmp", dir=entry_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(meta, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, meta_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    async def list_entries(self) -> List[dict]:
        """Full inventory in the historical order and record shape.

        Traversing the root is inherent to listing *all* keys; recorded
        digests are read from meta.json and only old entries are backfilled
        (concurrently, with per-key coalescing).
        """
        children = sorted(config.CACHE_ROOT.iterdir())
        candidate_keys = [
            child.name
            for child in children
            if child.is_dir() and (child / "firmware_target.o").is_file()
        ]
        digests = await asyncio.gather(
            *(self.resolve_digest(key) for key in candidate_keys)
        )
        return [
            {
                "cache_key": key,
                "object_size": digest.object_size,
                "object_sha256": digest.object_sha256,
            }
            for key, digest in zip(candidate_keys, digests)
        ]

    async def query_entries(self, keys: Sequence[str]) -> EntryQueryResult:
        """Resolve size/SHA-256 for an explicit key set.

        Only ``CACHE_ROOT/<key>`` paths are touched -- the cache directory is
        never scanned. Missing objects are reported in ``missing_keys``;
        per-key backfill/hash failures are reported in ``errors`` without
        affecting the other keys.
        """
        unique: List[str] = []
        seen = set()
        for key in keys:
            if key not in seen:
                seen.add(key)
                unique.append(key)

        async def resolve_one(key: str) -> Tuple[str, Optional[ArtifactDigest]]:
            if not self.artifact_path(key).is_file():
                return "missing", None
            return "ok", await self.resolve_digest(key)

        outcomes = await asyncio.gather(
            *(resolve_one(key) for key in unique), return_exceptions=True
        )

        result = EntryQueryResult()
        for key, outcome in zip(unique, outcomes):
            if isinstance(outcome, Exception):
                result.errors.append(
                    {
                        "cache_key": key,
                        "error": "digest_backfill_failed",
                        "detail": f"{type(outcome).__name__}: {outcome}",
                    }
                )
                continue
            state, digest = outcome
            if state == "missing":
                result.missing_keys.append(key)
                continue
            assert digest is not None
            result.entries.append(
                {
                    "cache_key": key,
                    "object_size": digest.object_size,
                    "object_sha256": digest.object_sha256,
                }
            )
            if not digest.persisted:
                result.errors.append(
                    {
                        "cache_key": key,
                        "error": "digest_backfill_write_failed",
                        "detail": digest.persist_error
                        or "failed to persist the digest record",
                    }
                )
        return result

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    async def get_or_build(self, req: CompileRequest) -> BuildOutcome:
        effective = self.merge_headers(req)
        cache_key = self.compute_cache_key(effective)
        obj_path, _ = self._artifact_paths(cache_key)

        if obj_path.is_file():
            return BuildOutcome(
                ok=True,
                cache_status="hit",
                cache_key=cache_key,
                object_path=obj_path,
                gcc_command=self._display_gcc_command(),
                effective=effective,
            )

        lock = await self._lock_for(cache_key)
        # Remember whether another coroutine already held this key's lock:
        # that marks us as a concurrent equivalent request (dedup waiter).
        was_contended = lock.locked()
        async with lock:
            if obj_path.is_file():
                return BuildOutcome(
                    ok=True,
                    cache_status="concurrent_dedup" if was_contended else "miss",
                    cache_key=cache_key,
                    object_path=obj_path,
                    gcc_command=self._display_gcc_command(),
                    effective=effective,
                )
            # Leader failed before us: we retry the build, but serialized on
            # the same key lock so only one GCC invocation runs at a time.
            return await self._build_locked(
                cache_key, effective, "concurrent_dedup" if was_contended else "miss"
            )

    async def _lock_for(self, cache_key: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._key_locks.get(cache_key)
            if lock is None:
                lock = asyncio.Lock()
                self._key_locks[cache_key] = lock
            return lock

    async def _build_locked(
        self,
        cache_key: str,
        effective: List[EffectiveHeader],
        status: str,
    ) -> BuildOutcome:
        async with self._pool:
            return await asyncio.to_thread(self._build_sync, cache_key, effective, status)

    # ------------------------------------------------------------------ #
    # Synchronous GCC invocation (runs in worker thread)
    # ------------------------------------------------------------------ #
    def _build_sync(
        self,
        cache_key: str,
        effective: List[EffectiveHeader],
        status: str,
    ) -> BuildOutcome:
        obj_cache_path, meta_path = self._artifact_paths(cache_key)
        gcc_cmd: List[str] = []

        tmp_dir = Path(tempfile.mkdtemp(prefix=f"build-{cache_key[:12]}-", dir=config.WORK_ROOT))
        try:
            include_dir = tmp_dir / "include"
            include_dir.mkdir()
            shutil.copyfile(
                config.TARGET_DIR / "_cc_inttypes.h",
                include_dir / "_cc_inttypes.h",
            )
            for eh in effective:
                (include_dir / eh.name).write_text(eh.content)

            # One umbrella header pulling in every surviving file.
            umbrella = include_dir / "_effective_headers.h"
            umbrella.write_text(
                "#pragma once\n"
                '#include "_cc_inttypes.h"\n'
                + "".join(f'#include "{eh.name}"\n' for eh in effective)
            )

            # Force every macro into the translation unit as an external
            # rodata symbol. External linkage survives -O2, so each macro
            # *value* is emitted into the object: two submissions with
            # different macro values necessarily produce different bytes,
            # and a macro that fails to compile aborts the build here.
            macro_names: List[str] = []
            for eh in effective:
                for line in eh.content.splitlines():
                    s = line.strip()
                    if s.startswith("#define"):
                        parts = s.split()
                        if len(parts) >= 2:
                            macro_names.append(parts[1])
            uniq = list(dict.fromkeys(macro_names))
            lines = ["#pragma once"]
            for n in uniq:
                # No extra cast around the expansion: values may themselves
                # be cast expressions, and casting a cast expression breaks
                # GCC parsing. long long covers every allowed integer macro.
                lines += [
                    "#ifdef " + n,
                    "extern const long long _cc_used_" + n + ";",
                    "const long long _cc_used_" + n + " = (long long)(" + n + ");",
                    "#endif",
                ]
            refs = include_dir / "_cc_macro_refs.h"
            refs.write_text("\n".join(lines) + "\n")

            src_link = tmp_dir / "firmware_target.c"
            shutil.copyfile(config.TARGET_SOURCE, src_link)
            obj_out = tmp_dir / "firmware_target.o"

            gcc_cmd = (
                [config.GCC_BIN]
                + config.GCC_FLAGS
                + [
                    f"-I{include_dir}",
                    str(src_link),
                    "-o",
                    str(obj_out),
                ]
            )

            if config.BUILD_DELAY > 0:
                # Test hook: widen the race window for concurrent requests.
                time.sleep(config.BUILD_DELAY)

            proc = subprocess.run(
                gcc_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if proc.returncode != 0:
                diag = self._format_diagnostics(gcc_cmd, proc)
                logger.warning("build failed key=%s\n%s", cache_key, diag)
                return BuildOutcome(
                    ok=False,
                    cache_status=status,
                    cache_key=cache_key,
                    diagnostics=diag,
                    gcc_command=gcc_cmd,
                    effective=effective,
                )

            # Commit atomically: populate a temp entry dir, then rename into
            # the cache. Existing entries are left untouched on any failure.
            staging = config.CACHE_ROOT / f".tmp-{cache_key}-{os.getpid()}"
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir(parents=True)
            staged_obj = staging / "firmware_target.o"
            shutil.copyfile(obj_out, staged_obj)
            # The digest is published together with the file: hash the exact
            # staged bytes that the atomic rename will make the cache object,
            # so compile receipts and inventory always match downloads.
            object_size, object_sha256 = sha256_file(staged_obj)
            (staging / "meta.json").write_text(
                json.dumps(
                    {
                        "cache_key": cache_key,
                        "object_size": object_size,
                        "object_sha256": object_sha256,
                        "gcc_command": gcc_cmd,
                        "effective_headers": [eh.as_record() for eh in effective],
                    },
                    indent=2,
                )
            )
            target_dir = obj_cache_path.parent
            try:
                os.replace(staging, target_dir)
            except OSError:
                # Another worker/process committed the same key first: keep
                # the existing artifact and discard our staging copy.
                shutil.rmtree(staging, ignore_errors=True)
                if not obj_cache_path.is_file():
                    raise

            return BuildOutcome(
                ok=True,
                cache_status=status,
                cache_key=cache_key,
                object_path=obj_cache_path,
                gcc_command=gcc_cmd,
                effective=effective,
                object_size=object_size,
                object_sha256=object_sha256,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def _format_diagnostics(cmd: List[str], proc: subprocess.CompletedProcess) -> str:
        return (
            "$ " + " ".join(cmd) + "\n"
            f"[exit {proc.returncode}]\n"
            "--- gcc stdout ---\n"
            f"{proc.stdout or '(empty)'}\n"
            "--- gcc stderr ---\n"
            f"{proc.stderr or '(empty)'}"
        )
