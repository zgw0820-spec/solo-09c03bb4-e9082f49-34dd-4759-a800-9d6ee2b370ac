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


def _error_body(err: ApiError) -> dict[str, Any]:
    body: dict[str, Any] = {
        "ok": False,
        "error": err.code,
        "code": err.code,
        "message": err.message,
        "detail": err.message,
    }
    body.update(err.extra)
    return body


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
        yield

    app = FastAPI(
        title="Cold Archive Reader",
        version=__version__,
        description=(
            "Byte-range reader for immutable cold archives encoded as two "
            "fixed-length data slices plus one XOR parity slice per stripe, "
            "with SHA-256 manifest verification and same-stripe recovery."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings

    @app.exception_handler(ApiError)
    async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=_error_body(exc))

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

    @app.get("/health", tags=["meta"])
    def health() -> dict[str, Any]:
        registry: Registry = app.state.registry
        return {
            "status": "ok",
            "service": "cold-archive-reader",
            "version": __version__,
            "data_dir": str(settings.data_dir),
            "spool_dir": str(settings.spool_dir),
            "archives": registry.ids(),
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
                "archives": "GET /v1/archives",
                "manifest": "GET /v1/archives/{archive_id}/manifest",
                "health": "GET /health",
            },
        }

    @app.get("/v1/archives", tags=["archives"])
    def list_archives() -> dict[str, Any]:
        registry: Registry = app.state.registry
        return {"ok": True, "archives": [m.summary() for m in registry.all()]}

    @app.get("/v1/archives/{archive_id}", tags=["archives"])
    def get_archive(archive_id: str) -> dict[str, Any]:
        registry: Registry = app.state.registry
        manifest = registry.get(archive_id)
        if manifest is None:
            raise ApiError(
                404,
                "archive_not_found",
                f"档号 {archive_id!r} 不存在",
                archive_id=archive_id,
                available=registry.ids(),
            )
        return {"ok": True, "archive": manifest.summary()}

    @app.get("/v1/archives/{archive_id}/manifest", tags=["archives"])
    def get_manifest(archive_id: str) -> dict[str, Any]:
        registry: Registry = app.state.registry
        manifest = registry.get(archive_id)
        if manifest is None:
            raise ApiError(
                404,
                "archive_not_found",
                f"档号 {archive_id!r} 不存在",
                archive_id=archive_id,
                available=registry.ids(),
            )
        return manifest.to_dict()

    # ------------------------------------------------------------------ read

    def _serve_read(archive_id: str, offset: int, length: int) -> FileResponse:
        registry: Registry = app.state.registry
        manifest = registry.get(archive_id)
        if manifest is None:
            # Re-scan once: the data directory may have been populated after
            # process start (e.g. sidecar seeding).
            manifest = registry.reload().get(archive_id)
        if manifest is None:
            raise ApiError(
                404,
                "archive_not_found",
                f"档号 {archive_id!r} 不存在或清单缺失",
                archive_id=archive_id,
                available=registry.ids(),
            )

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

        spool = create_spool_path(settings.spool_dir, archive_id)
        try:
            result: AssemblyResult = assemble_or_raise(
                settings=settings,
                registry=registry,
                archive_id=archive_id,
                offset=offset,
                length=length,
                spool=spool,
            )
        except ApiError:
            unlink_quiet(spool)
            raise

        recovery_tokens = [
            f"stripe={e.stripe}:{e.role}:recovered"
            + (f":{e.cause}" if e.cause else "")
            for e in result.events
            if e.mode == "recovered"
        ]
        headers = {
            "X-Archive-Id": manifest.archive_id,
            "X-Original-Length": str(manifest.original_length),
            "X-Read-Offset": str(result.offset),
            "X-Read-Length": str(result.length),
            "X-Payload-SHA256": result.payload_sha256,
            "X-Stripes-Read": ",".join(str(s) for s in result.stripes_read),
            "X-Direct-Slices": ";".join(result.direct_refs) or "-",
            "X-Recovered-Slices": ";".join(result.recovered_refs) or "-",
            "X-Recovery-Events": ";".join(recovery_tokens) or "-",
            "ETag": f'"{result.payload_sha256}"',
            "Cache-Control": "no-store",
        }
        return FileResponse(
            path=result.spool_path,
            media_type="application/octet-stream",
            headers=headers,
            background=BackgroundTask(unlink_quiet, result.spool_path),
        )

    def assemble_or_raise(
        *,
        settings: Settings,
        registry: Registry,
        archive_id: str,
        offset: int,
        length: int,
        spool: Any,
    ) -> AssemblyResult:
        # Local import keeps reader errors mapped to the HTTP layer in one place.
        from .reader import assemble_read

        manifest = registry.get(archive_id)
        assert manifest is not None
        try:
            return assemble_read(
                data_dir=settings.data_dir,
                manifest=manifest,
                offset=offset,
                length=length,
                spool_path=spool,
                block_size=settings.block_size,
            )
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
        except OSError as exc:
            raise ApiError(
                500, "storage_error", f"本地档案读取失败: {exc}", archive_id=archive_id
            ) from exc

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
