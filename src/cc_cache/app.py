"""FastAPI application exposing the shared compilation cache."""
from __future__ import annotations

import logging
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response

from .cache import CompileCache, is_cache_key
from .models import CompileRequest, CompileResponse, HeaderValidationError, validate_request

logger = logging.getLogger("cc_cache")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# Accepted query/body parameter names for keyed inventory, in priority order.
_KEY_PARAM_NAMES = ("keys", "cache_keys", "cache_key", "key")


def _normalize_key_tokens(tokens) -> List[str]:
    """Flatten repeated params and comma-separated lists into key strings."""
    keys: List[str] = []
    for token in tokens:
        if not isinstance(token, str):
            continue
        for part in token.split(","):
            key = part.strip()
            if key:
                keys.append(key)
    return keys


def _keys_from_query(query_params) -> List[str]:
    tokens: List[str] = []
    for name in _KEY_PARAM_NAMES:
        tokens.extend(query_params.getlist(name))
    return _normalize_key_tokens(tokens)


def create_app(comp_cache: Optional[CompileCache] = None) -> FastAPI:
    """Application factory so tests can inject isolated cache roots."""
    app = FastAPI(
        title="Shared Firmware Compilation Cache",
        version="1.0.0",
        description=(
            "Compile a fixed in-tree C target against per-submission board and "
            "common headers. Board headers override same-named common headers. "
            "Artifacts are reused by the exact effective header group, file name "
            "and content; equivalent concurrent misses compile only once."
        ),
    )
    comp_cache = comp_cache or CompileCache()

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.post("/compile", response_model=CompileResponse)
    async def compile(req: CompileRequest) -> CompileResponse:
        try:
            validate_request(req)
        except HeaderValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        outcome = await comp_cache.get_or_build(req)

        if not outcome.ok:
            # Header semantics that GCC rejects come back with full diagnostics;
            # nothing is written into the cache for the failed key.
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "compilation_failed",
                    "cache_key": outcome.cache_key,
                    "cache_status": outcome.cache_status,
                    "diagnostics": outcome.diagnostics,
                    "gcc_command": outcome.gcc_command,
                },
            )

        assert outcome.object_path is not None
        if outcome.object_sha256 is not None and outcome.object_size is not None:
            # Fresh build: size/digest were published alongside the file.
            object_size = outcome.object_size
            object_sha256 = outcome.object_sha256
        else:
            # Hit (including concurrent dedup waiters): use the recorded
            # digest, sharing one old-volume backfill with inventory calls.
            try:
                digest = await comp_cache.resolve_digest(outcome.cache_key)
            except OSError as exc:
                raise HTTPException(
                    status_code=500,
                    detail={
                        "error": "digest_backfill_failed",
                        "cache_key": outcome.cache_key,
                        "detail": str(exc),
                        "download": f"/objects/{outcome.cache_key}/download",
                    },
                ) from exc
            object_size = digest.object_size
            object_sha256 = digest.object_sha256
        return CompileResponse(
            status="ok",
            cache_status=outcome.cache_status,
            request_id=req.request_id,
            cache_key=outcome.cache_key,
            object_name=outcome.object_path.name,
            object_size=object_size,
            object_sha256=object_sha256,
            reused=outcome.cache_status in ("hit", "concurrent_dedup"),
            effective_headers=[eh.as_record() for eh in outcome.effective],
            gcc_command=outcome.gcc_command,
        )

    @app.get("/objects/{cache_key}/download")
    async def download_object(cache_key: str) -> Response:
        """Return the actual compiled object file (ELF relocatable)."""
        if len(cache_key) != 64 or any(c not in "0123456789abcdef" for c in cache_key):
            raise HTTPException(status_code=400, detail="cache_key must be a 64-char hex sha256")
        obj_path = comp_cache.artifact_path(cache_key)
        if not obj_path.is_file():
            raise HTTPException(status_code=404, detail="object not found for cache_key")
        return Response(
            content=obj_path.read_bytes(),
            media_type="application/x-object",
            headers={"Content-Disposition": f'attachment; filename="{obj_path.name}"'},
        )

    async def _entries_payload(keys: List[str]) -> dict:
        if not keys:
            # No keys requested: preserve the original full-listing format.
            entries = await comp_cache.list_entries()
            return {"count": len(entries), "entries": entries}

        invalid = [key for key in keys if not is_cache_key(key)]
        if invalid:
            raise HTTPException(
                status_code=400,
                detail=(
                    "cache keys must be 64-character lowercase hex sha256; "
                    f"invalid: {invalid[:5]}"
                ),
            )

        result = await comp_cache.query_entries(keys)
        return {
            "count": len(result.entries),
            "entries": result.entries,
            "missing_keys": result.missing_keys,
            # Compact alias for callers that prefer the shorter field name.
            "missing": result.missing_keys,
            "errors": result.errors,
        }

    @app.get("/cache/entries")
    async def cache_entries_get(request: Request) -> dict:
        """Inventory cache entries.

        * No ``keys`` parameter -> the original full listing
          ``{"count", "entries": [{cache_key, object_size, object_sha256}]}``.
        * With keys (``?keys=K1&keys=K2`` or ``?keys=K1,K2``; aliases
          ``cache_keys``/``cache_key``/``key`` also accepted) -> size and
          SHA-256 resolved per key via direct paths (no cache-directory
          scan), plus ``missing_keys`` and per-key ``errors``.
        """
        keys = _keys_from_query(request.query_params)
        return await _entries_payload(keys)

    @app.post("/cache/entries")
    async def cache_entries_post(request: Request) -> dict:
        """Keyed inventory for CI callers that prefer a JSON body.

        Body forms: ``{"keys": ["<64hex>", ...]}``,
        ``{"cache_keys": [...]}``, or a bare ``["<64hex>", ...]``.
        Query-string keys are merged with the body.
        """
        keys = _keys_from_query(request.query_params)
        try:
            body = await request.json()
        except Exception:
            body = None
        if isinstance(body, dict):
            for name in ("keys", "cache_keys", "cache_key"):
                value = body.get(name)
                if isinstance(value, str):
                    keys.extend(_normalize_key_tokens([value]))
                elif isinstance(value, list):
                    keys.extend(_normalize_key_tokens(value))
        elif isinstance(body, list):
            keys.extend(_normalize_key_tokens(body))
        return await _entries_payload(keys)

    return app


app = create_app()
