"""FastAPI application for the cold-archive byte-range reader.

The canonical contract is::

    GET /read?archive_id=<档号>&offset=<起始字节>&length=<长度>

with the same handler also mounted at path-style and POST aliases so the
service is easy to drive from the editing software and from curl examples.

Success returns ``200`` with ``application/octet-stream`` and exactly
``length`` verified bytes (streamed from a private spool file, so RAM stays
bounded).  Failure returns a JSON body whose ``offset`` is the first
unrecoverable logical byte; no partial recording is ever returned.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from . import __version__
from .config import Settings
from .codec import RangeError, validate_range
from .handover import (
    HANDOVER_KIND,
    Handover,
    HandoverPublishError,
    HandoverStore,
    assemble_handover_read,
    normalize_segments,
    publish_handover,
)
from .manifest import ManifestError, Registry
from .reader import (
    AssemblyResult,
    UnrecoverableSlice,
    cleanup_spool,
    create_spool_path,
    unlink_quiet,
)


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, **extra: Any):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra
        super().__init__(message)


def _build_error_body(code: str, message: str, extra: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "ok": False,
        "error": code,
        "code": code,
        "message": message,
        "detail": message,
    }
    body.update(extra)
    return body


def _error_body(err: ApiError) -> dict[str, Any]:
    return _build_error_body(err.code, err.message, err.extra)


class ReadRequestBody(BaseModel):
    # Canonical fields (the documented contract).
    archive_id: str | None = Field(default=None, description="档号")
    offset: int | None = Field(default=None, ge=0, description="起始字节（含）")
    length: int | None = Field(default=None, gt=0, description="读取长度（字节）")
    # Tolerated aliases for editor clients that use different field names.
    archive: str | None = None
    id: str | None = None
    start: int | None = Field(default=None, ge=0)
    start_byte: int | None = Field(default=None, ge=0)
    len: int | None = Field(default=None, gt=0)
    size: int | None = Field(default=None, gt=0)


class PublishSegmentIn(BaseModel):
    """One ordered handover segment: a byte range of one source cold archive."""

    model_config = {"extra": "ignore"}

    # Source archive id and its aliases.
    source_id: str | None = Field(default=None, description="源冷档档号")
    source_archive_id: str | None = None
    archive_id: str | None = None
    source: str | None = None
    # Range within the source archive.
    offset: int | None = Field(default=None, ge=0, description="源档内起始偏移")
    start: int | None = Field(default=None, ge=0)
    start_byte: int | None = Field(default=None, ge=0)
    length: int | None = Field(default=None, gt=0, description="段长度（字节）")
    len: int | None = Field(default=None, gt=0)
    size: int | None = Field(default=None, gt=0)


class PublishRequestBody(BaseModel):
    """Publication payload: new handover id + ordered segments.

    Canonical shape::

        {"archive_id": "handover-01",
         "segments": [{"source_id": "demo", "offset": 100000, "length": 50000}]}

    Common aliases (``id``/``new_archive_id`` and ``items``/``clips``/
    ``parts``/``ranges``) are accepted for editor-side convenience.
    """

    model_config = {"extra": "ignore"}

    archive_id: str | None = Field(default=None, description="新交接档档号（不可与既有档号重复）")
    new_archive_id: str | None = None
    new_id: str | None = None
    handover_id: str | None = None
    id: str | None = None
    archive: str | None = None
    name: str | None = None
    segments: list[PublishSegmentIn] | None = Field(default=None, description="按交接顺序排列的源段")
    items: list[PublishSegmentIn] | None = None
    clips: list[PublishSegmentIn] | None = None
    parts: list[PublishSegmentIn] | None = None
    ranges: list[PublishSegmentIn] | None = None


def _resolve_read_params(
    *,
    archive_id: str | None,
    archive_alias: str | None = None,
    id_alias: str | None = None,
    offset: int | None,
    start_alias: int | None = None,
    start_byte_alias: int | None = None,
    length: int | None,
    len_alias: int | None = None,
    size_alias: int | None = None,
) -> tuple[str, int, int]:
    """Normalize canonical params and common aliases into (id, offset, length)."""
    aid = archive_id or archive_alias or id_alias
    if not aid or not str(aid).strip():
        raise ApiError(
            422,
            "invalid_parameter",
            "缺少档号参数：请使用 archive_id（或别名 archive/id）。",
        )
    off = offset if offset is not None else (start_alias if start_alias is not None else start_byte_alias)
    if off is None or off < 0:
        raise ApiError(
            422,
            "invalid_parameter",
            "缺少或非法的起始字节：offset 必须是 >= 0 的整数（别名 start/start_byte）。",
        )
    ln = length if length is not None else (len_alias if len_alias is not None else size_alias)
    if ln is None or ln <= 0:
        raise ApiError(
            422,
            "invalid_parameter",
            "缺少或非法的长度：length 必须是 > 0 的整数（别名 len/size）。",
        )
    return str(aid).strip(), int(off), int(ln)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.spool_dir.mkdir(parents=True, exist_ok=True)
        removed = cleanup_spool(settings.spool_dir)
        if removed:
            # Stale spools only exist after a hard crash; nothing to serve.
            pass
        if settings.auto_seed and not (settings.data_dir / "manifests").is_dir():
            # Optional convenience for `docker run` against an empty volume.
            from .seed import seed_demo_dataset

            seed_demo_dataset(settings.data_dir)
        app.state.settings = settings
        app.state.registry = Registry(settings.data_dir)
        # Reload published handovers from disk so a restart keeps serving
        # every previously published cross-segment handover.
        app.state.handovers = HandoverStore(settings.resolved_handover_dir)
        yield

    app = FastAPI(
        title="Cold Archive Reader",
        version=__version__,
        description=(
            "Byte-range reader for immutable cold archives encoded as two "
            "fixed-length data slices plus one XOR parity slice per stripe, "
            "with SHA-256 manifest verification and same-stripe recovery. "
            "Also supports publishing ordered cross-source handover archives "
            "(POST /publish) that reference ordinary cold archives without "
            "copying any recording bytes."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.registry = Registry(settings.data_dir)
    # Eager store for the module-level ASGI app / direct route calls; the
    # lifespan rebuilds it on startup.
    app.state.handovers = HandoverStore(settings.resolved_handover_dir)

    @app.exception_handler(ApiError)
    async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=_error_body(exc))

    @app.exception_handler(HandoverPublishError)
    async def handle_handover_publish_error(
        _request: Request, exc: HandoverPublishError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=_build_error_body(exc.code, exc.message, exc.extra),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "ok": False,
                "error": "invalid_parameter",
                "code": "invalid_parameter",
                "message": "请求参数不合法：archive_id 不能为空，offset 必须 >= 0，length 必须 > 0。",
                "detail": jsonable_encoder(exc.errors()),
            },
        )

    # ------------------------------------------------------------------ meta

    def _catalogue_ids() -> list[str]:
        registry: Registry = app.state.registry
        handovers: HandoverStore = app.state.handovers
        return sorted(set(registry.ids()) | set(handovers.ids()))

    @app.get("/health", tags=["meta"])
    def health() -> dict[str, Any]:
        registry: Registry = app.state.registry
        handovers: HandoverStore = app.state.handovers
        return {
            "status": "ok",
            "service": "cold-archive-reader",
            "version": __version__,
            "data_dir": str(settings.data_dir),
            "spool_dir": str(settings.spool_dir),
            "handover_dir": str(settings.resolved_handover_dir),
            "archives": _catalogue_ids(),
            "cold_archives": registry.ids(),
            "handovers": handovers.ids(),
        }

    @app.get("/", tags=["meta"])
    def root() -> dict[str, Any]:
        return {
            "service": "cold-archive-reader",
            "version": __version__,
            "endpoints": {
                "read_query": "GET /read?archive_id=<id>&offset=<n>&length=<n>",
                "read_path": "GET /v1/archives/{archive_id}/read?offset=<n>&length=<n>",
                "read_post": "POST /read",
                "publish_handover": "POST /publish (new archive_id + ordered segments)",
                "handovers": "GET /v1/handovers",
                "archives": "GET /v1/archives",
                "manifest": "GET /v1/archives/{archive_id}/manifest",
                "health": "GET /health",
            },
        }

    @app.get("/v1/archives", tags=["archives"])
    def list_archives() -> dict[str, Any]:
        registry: Registry = app.state.registry
        handovers: HandoverStore = app.state.handovers
        archives: list[dict[str, Any]] = [m.summary() for m in registry.all()]
        archives.extend(h.summary() for h in handovers.all())
        archives.sort(key=lambda a: a["archive_id"])
        return {"ok": True, "archives": archives}

    def _resolve_catalogue(archive_id: str) -> tuple[str, Any] | tuple[None, None]:
        """Resolve an id to ``("archive", Manifest)`` or ``("handover", Handover)``.

        Re-scans both catalogues once when the id is absent so documents
        dropped into the data directory after process start are still found.
        """
        registry: Registry = app.state.registry
        handovers: HandoverStore = app.state.handovers
        manifest = registry.get(archive_id)
        if manifest is not None:
            return "archive", manifest
        handover = handovers.get(archive_id)
        if handover is not None:
            return "handover", handover
        registry.reload()
        handovers.reload()
        manifest = registry.get(archive_id)
        if manifest is not None:
            return "archive", manifest
        handover = handovers.get(archive_id)
        if handover is not None:
            return "handover", handover
        return None, None

    @app.get("/v1/archives/{archive_id}", tags=["archives"])
    def get_archive(archive_id: str) -> dict[str, Any]:
        kind, obj = _resolve_catalogue(archive_id)
        if obj is None:
            raise ApiError(
                404,
                "archive_not_found",
                f"档号 {archive_id!r} 不存在",
                archive_id=archive_id,
                available=_catalogue_ids(),
            )
        summary = obj.summary() if kind == "archive" else obj.detail()
        return {"ok": True, "kind": kind, "archive": summary}

    @app.get("/v1/archives/{archive_id}/manifest", tags=["archives"])
    def get_manifest(archive_id: str) -> dict[str, Any]:
        kind, obj = _resolve_catalogue(archive_id)
        if obj is None:
            raise ApiError(
                404,
                "archive_not_found",
                f"档号 {archive_id!r} 不存在",
                archive_id=archive_id,
                available=_catalogue_ids(),
            )
        if kind == "handover":
            return obj.to_dict()
        return obj.to_dict()

    # ------------------------------------------------------------- handovers

    @app.get("/v1/handovers", tags=["handover"])
    def list_handovers() -> dict[str, Any]:
        handovers: HandoverStore = app.state.handovers
        return {"ok": True, "handovers": [h.detail() for h in handovers.all()]}

    @app.get("/v1/handovers/{archive_id}", tags=["handover"])
    def get_handover(archive_id: str) -> dict[str, Any]:
        handovers: HandoverStore = app.state.handovers
        handover = handovers.get(archive_id)
        if handover is None:
            handovers.reload()
            handover = handovers.get(archive_id)
        if handover is None:
            raise ApiError(
                404,
                "handover_not_found",
                f"交接档 {archive_id!r} 不存在",
                archive_id=archive_id,
                available=handovers.ids(),
            )
        return {"ok": True, "handover": handover.detail()}

    # ------------------------------------------------------------------ read

    def _map_assembly_errors(archive_id: str, assemble_call: Any) -> AssemblyResult:
        """Map reader/handover domain failures to the unified HTTP errors."""
        try:
            return assemble_call()
        except UnrecoverableSlice as exc:
            raise ApiError(
                409,
                "unrecoverable_slice",
                str(exc),
                archive_id=exc.archive_id,
                offset=exc.offset,
                stripe=exc.stripe,
                slice_role=exc.role,
                reason=exc.reason,
                recoverable=False,
                **exc.extra,
            ) from exc
        except ManifestError as exc:
            raise ApiError(
                500, "manifest_error", f"清单错误: {exc}", archive_id=archive_id
            ) from exc
        except RangeError as exc:
            # Defensive: the route validates before spool allocation; the
            # assembler re-validates against its own coordinate length.
            raise ApiError(
                400,
                "range_out_of_bounds",
                f"请求范围 [{exc.offset}, {exc.requested_end}) 越界",
                archive_id=archive_id,
                offset=exc.offset,
                length=exc.length,
                original_length=exc.original_length,
                requested_end=exc.requested_end,
            ) from exc
        except OSError as exc:
            raise ApiError(
                500, "storage_error", f"本地档案读取失败: {exc}", archive_id=archive_id
            ) from exc

    def _read_headers(
        *,
        served_id: str,
        original_length: int,
        result: AssemblyResult,
        kind: str,
    ) -> dict[str, str]:
        if kind == HANDOVER_KIND:
            direct_refs = result.direct_refs
            recovered_refs = result.recovered_refs
            recovery_tokens = [
                f"{e.source_id}:stripe={e.stripe}:{e.role}:recovered"
                + (f":{e.cause}" if e.cause else "")
                for e in result.events
                if e.mode == "recovered"
            ]
            stripes_header = ",".join(result.stripe_refs) or "-"
        else:
            direct_refs = result.direct_refs
            recovered_refs = result.recovered_refs
            recovery_tokens = [
                f"stripe={e.stripe}:{e.role}:recovered"
                + (f":{e.cause}" if e.cause else "")
                for e in result.events
                if e.mode == "recovered"
            ]
            stripes_header = ",".join(str(s) for s in result.stripes_read) or "-"

        headers = {
            "X-Archive-Id": served_id,
            "X-Archive-Kind": kind,
            "X-Original-Length": str(original_length),
            "X-Read-Offset": str(result.offset),
            "X-Read-Length": str(result.length),
            "X-Payload-SHA256": result.payload_sha256,
            "X-Stripes-Read": stripes_header,
            "X-Direct-Slices": ";".join(direct_refs) or "-",
            "X-Recovered-Slices": ";".join(recovered_refs) or "-",
            "X-Recovery-Events": ";".join(recovery_tokens) or "-",
            "ETag": f'"{result.payload_sha256}"',
            "Cache-Control": "no-store",
        }
        if kind == HANDOVER_KIND:
            headers["X-Sources-Read"] = ",".join(result.source_refs) or "-"
            headers["X-Handover-Segments"] = (
                ",".join(str(i) for i in result.segment_indexes) or "-"
            )
        return headers

    def _serve_read(archive_id: str, offset: int, length: int) -> FileResponse:
        kind, obj = _resolve_catalogue(archive_id)
        if obj is None:
            raise ApiError(
                404,
                "archive_not_found",
                f"档号 {archive_id!r} 不存在或清单缺失",
                archive_id=archive_id,
                available=_catalogue_ids(),
            )

        spool = create_spool_path(settings.spool_dir, archive_id)
        try:
            if kind == "archive":
                manifest = obj
                try:
                    validate_range(offset, length, manifest.original_length)
                except RangeError as exc:
                    raise ApiError(
                        400,
                        "range_out_of_bounds",
                        f"请求范围 [{offset}, {offset + length}) 超出原长 {manifest.original_length}",
                        archive_id=archive_id,
                        offset=offset,
                        length=length,
                        original_length=manifest.original_length,
                        requested_end=exc.requested_end,
                    ) from exc

                from .reader import assemble_read

                result = _map_assembly_errors(
                    archive_id,
                    lambda: assemble_read(
                        data_dir=settings.data_dir,
                        manifest=manifest,
                        offset=offset,
                        length=length,
                        spool_path=spool,
                        block_size=settings.block_size,
                    ),
                )
                headers = _read_headers(
                    served_id=manifest.archive_id,
                    original_length=manifest.original_length,
                    result=result,
                    kind=manifest.layout,
                )
            else:
                handover: Handover = obj
                try:
                    validate_range(offset, length, handover.total_length)
                except RangeError as exc:
                    raise ApiError(
                        400,
                        "range_out_of_bounds",
                        f"交接范围 [{offset}, {offset + length}) 超出交接总长 "
                        f"{handover.total_length}",
                        archive_id=archive_id,
                        offset=offset,
                        length=length,
                        original_length=handover.total_length,
                        requested_end=exc.requested_end,
                    ) from exc

                result = _map_assembly_errors(
                    archive_id,
                    lambda: assemble_handover_read(
                        data_dir=settings.data_dir,
                        handover=handover,
                        offset=offset,
                        length=length,
                        spool_path=spool,
                        block_size=settings.block_size,
                    ),
                )
                headers = _read_headers(
                    served_id=handover.archive_id,
                    original_length=handover.total_length,
                    result=result,
                    kind=HANDOVER_KIND,
                )
        except ApiError:
            unlink_quiet(spool)
            raise

        return FileResponse(
            path=result.spool_path,
            media_type="application/octet-stream",
            headers=headers,
            background=BackgroundTask(unlink_quiet, result.spool_path),
        )

    # ------------------------------------------------------------- publish

    @app.post("/publish", tags=["handover"])
    @app.post("/api/publish", tags=["handover"])
    @app.post("/api/v1/publish", tags=["handover"])
    @app.post("/v1/publish", tags=["handover"])
    @app.post("/handover/publish", tags=["handover"])
    @app.post("/api/handover/publish", tags=["handover"])
    @app.post("/api/v1/handover/publish", tags=["handover"])
    @app.post("/handovers", tags=["handover"])
    @app.post("/v1/handovers", tags=["handover"])
    def publish_handover_api(body: PublishRequestBody) -> dict[str, Any]:
        """Publish a new ordered cross-source handover archive.

        The request names the new id and an ordered list of segments
        ``{source_id, offset, length}`` referencing ordinary cold archives.
        The document (small JSON references only) is persisted under the
        handover directory so the new id survives a restart and is immediately
        readable via ``GET /read?archive_id=<new-id>``.  No recording bytes
        are copied.  Any occupied id / missing source / out-of-range segment
        rejects the whole publication with no document written.
        """
        new_id = (
            body.archive_id
            or body.new_archive_id
            or body.new_id
            or body.handover_id
            or body.id
            or body.archive
            or body.name
        )
        raw_segments = (
            body.segments
            or body.items
            or body.clips
            or body.parts
            or body.ranges
        )
        # Normalize Pydantic models to plain dicts (dropping unused aliases)
        # so the service layer stays JSON-dict based.
        segment_dicts = [
            seg.model_dump(exclude_none=True) if hasattr(seg, "model_dump") else seg
            for seg in (raw_segments or [])
        ]
        segments = normalize_segments(segment_dicts)
        handover = publish_handover(
            data_dir=settings.data_dir,
            handover_dir=settings.resolved_handover_dir,
            new_id=new_id,
            segments=segments,
        )
        # Make the publication immediately servable through this process; the
        # file on disk is what a restart reloads.
        app.state.handovers.put(handover)
        return {
            "ok": True,
            "published": True,
            "archive_id": handover.archive_id,
            "kind": handover.kind,
            "segment_count": len(handover.segments),
            "original_length": handover.total_length,
            "sources": list(handover.sources),
            "created_at": handover.created_at,
            "document": str(handover.path),
            "read": (
                f"/read?archive_id={handover.archive_id}"
                f"&offset=0&length={handover.total_length}"
            ),
            "segments": handover.detail()["segment_bounds"],
        }

    # Query-style routes (the shape used by the task brief and examples).
    @app.get("/read", tags=["read"])
    @app.get("/api/read", tags=["read"])
    @app.get("/api/v1/read", tags=["read"])
    def read_by_query(
        archive_id: str | None = Query(None, description="档号（规范参数）"),
        archive: str | None = Query(None, include_in_schema=False),
        id: str | None = Query(None, include_in_schema=False),
        offset: int | None = Query(None, ge=0, description="起始字节（含）"),
        start: int | None = Query(None, ge=0, include_in_schema=False),
        start_byte: int | None = Query(None, ge=0, include_in_schema=False),
        length: int | None = Query(None, gt=0, description="读取长度（字节）"),
        len: int | None = Query(None, gt=0, include_in_schema=False),
        size: int | None = Query(None, gt=0, include_in_schema=False),
    ) -> FileResponse:
        aid, off, ln = _resolve_read_params(
            archive_id=archive_id,
            archive_alias=archive,
            id_alias=id,
            offset=offset,
            start_alias=start,
            start_byte_alias=start_byte,
            length=length,
            len_alias=len,
            size_alias=size,
        )
        return _serve_read(aid, off, ln)

    # Path-style routes.
    @app.get("/archives/{archive_id}/read", tags=["read"])
    @app.get("/v1/archives/{archive_id}/read", tags=["read"])
    @app.get("/api/v1/archives/{archive_id}/read", tags=["read"])
    def read_by_path(
        archive_id: str,
        offset: int | None = Query(None, ge=0),
        start: int | None = Query(None, ge=0, include_in_schema=False),
        start_byte: int | None = Query(None, ge=0, include_in_schema=False),
        length: int | None = Query(None, gt=0),
        len: int | None = Query(None, gt=0, include_in_schema=False),
        size: int | None = Query(None, gt=0, include_in_schema=False),
    ) -> FileResponse:
        _aid, off, ln = _resolve_read_params(
            archive_id=archive_id,
            offset=offset,
            start_alias=start,
            start_byte_alias=start_byte,
            length=length,
            len_alias=len,
            size_alias=size,
        )
        return _serve_read(archive_id, off, ln)

    # JSON body route for editors that prefer POST (canonical or aliases).
    @app.post("/read", tags=["read"])
    @app.post("/api/v1/read", tags=["read"])
    def read_by_post(body: ReadRequestBody) -> FileResponse:
        aid, off, ln = _resolve_read_params(
            archive_id=body.archive_id,
            archive_alias=body.archive,
            id_alias=body.id,
            offset=body.offset,
            start_alias=body.start,
            start_byte_alias=body.start_byte,
            length=body.length,
            len_alias=body.len,
            size_alias=body.size,
        )
        return _serve_read(aid, off, ln)

    return app


#: Module-level ASGI app used by ``uvicorn app.main:app``.
app = create_app()


if __name__ == "__main__":
    import uvicorn

    _settings = Settings.from_env()
    uvicorn.run(
        "app.main:app",
        host=_settings.host,
        port=_settings.port,
        log_level="info",
    )
