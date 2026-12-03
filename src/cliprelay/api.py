import argparse
import asyncio
import logging
import re
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import uvicorn
from fastapi import FastAPI, Request
from pydantic import BaseModel, Field, ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.staticfiles import StaticFiles

from cliprelay.config import CHUNK_BYTES, MIB, Settings, add_api_options
from cliprelay.storage import ProcessAlreadyRunning, Store, UploadError, process_lock

LOG = logging.getLogger(__name__)
WEB = Path(__file__).with_name("web")
NO_CACHE = {"Cache-Control": "no-store"}
DECIMAL = re.compile(r"[0-9]{1,19}")
CREATE_LIMIT = 4096


class Creation(BaseModel):
    filename: str = Field(min_length=1, max_length=255, strict=True)
    sizeBytes: int = Field(gt=0, strict=True)


def integer_header(request: Request, name: str) -> int:
    values = request.headers.getlist(name)
    if len(values) != 1 or not DECIMAL.fullmatch(values[0]):
        raise UploadError(400, f"{name} must be a nonnegative decimal integer.")
    return int(values[0])


def media_type(request: Request) -> str:
    return request.headers.get("Content-Type", "").partition(";")[0].strip().lower()


async def read_body(
    request: Request, limit: int, deadline: float, *, expected: int | None = None
) -> bytearray:
    if "Content-Length" in request.headers:
        length = integer_header(request, "Content-Length")
        if length > limit:
            raise UploadError(413, "Request body exceeds the limit.")
        if expected is not None and length != expected:
            raise UploadError(400, "Content-Length does not match Upload-Chunk-Length.")

    body = bytearray()
    try:
        async with asyncio.timeout(deadline):
            async for part in request.stream():
                next_size = len(body) + len(part)
                if next_size > limit:
                    raise UploadError(413, "Request body exceeds the limit.")
                if expected is not None and next_size > expected:
                    raise UploadError(
                        400, "Body length does not match Upload-Chunk-Length."
                    )
                body.extend(part)
    except TimeoutError as exc:
        raise UploadError(408, "Request body timed out.") from exc
    except ClientDisconnect as exc:
        raise UploadError(400, "Request body was interrupted.") from exc
    if expected is not None and len(body) != expected:
        raise UploadError(400, "Body length does not match Upload-Chunk-Length.")
    return body


def create_app(settings: Settings) -> FastAPI:
    store = Store(settings.data_dir)
    patch_slots = anyio.CapacityLimiter(settings.patch_slots)
    storage_slots = anyio.CapacityLimiter(8)

    async def storage(operation, *args):
        return await anyio.to_thread.run_sync(operation, *args, limiter=storage_slots)

    @asynccontextmanager
    async def lifespan(_app):
        await storage(store.initialize)
        yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "testserver"],
    )

    @app.exception_handler(UploadError)
    async def upload_error(_request: Request, error: UploadError) -> JSONResponse:
        headers = dict(NO_CACHE)
        if error.offset is not None:
            headers["Upload-Offset"] = str(error.offset)
        return JSONResponse(
            {"detail": str(error)}, status_code=error.status, headers=headers
        )

    async def storage_error(_request: Request, error: Exception) -> JSONResponse:
        LOG.error("Storage operation failed", exc_info=error)
        return JSONResponse(
            {"detail": "Local storage is temporarily unavailable."},
            status_code=503,
            headers=NO_CACHE,
        )

    app.add_exception_handler(sqlite3.Error, storage_error)
    app.add_exception_handler(OSError, storage_error)

    @app.post("/uploads")
    async def create(request: Request) -> JSONResponse:
        if media_type(request) != "application/json":
            raise UploadError(415, "Send upload metadata as application/json.")
        body = await read_body(request, CREATE_LIMIT, settings.read_timeout)
        try:
            metadata = Creation.model_validate_json(body)
        except ValidationError as exc:
            raise UploadError(
                400, "Provide a filename and a positive integer sizeBytes."
            ) from exc
        if metadata.sizeBytes > settings.max_upload_bytes:
            raise UploadError(413, "File exceeds the configured upload size limit.")
        upload_id = await storage(store.create, metadata.filename, metadata.sizeBytes)
        return JSONResponse(
            {"id": upload_id},
            status_code=201,
            headers={**NO_CACHE, "Location": f"/uploads/{upload_id}"},
        )

    @app.head("/uploads/{upload_id}")
    async def offset(upload_id: str) -> Response:
        saved, total = await storage(store.offset, upload_id)
        return Response(
            status_code=204,
            headers={
                **NO_CACHE,
                "Upload-Offset": str(saved),
                "Upload-Length": str(total),
            },
        )

    @app.patch("/uploads/{upload_id}")
    async def append(upload_id: str, request: Request) -> Response:
        if media_type(request) != "application/octet-stream":
            raise UploadError(415, "Send chunks as application/octet-stream.")
        offset = integer_header(request, "Upload-Offset")
        expected = integer_header(request, "Upload-Chunk-Length")
        if expected == 0:
            raise UploadError(400, "Upload-Chunk-Length must be positive.")
        if expected > CHUNK_BYTES:
            raise UploadError(413, "Chunks are limited to 1 MiB.")
        try:
            patch_slots.acquire_nowait()
        except anyio.WouldBlock:
            return JSONResponse(
                {"detail": "All chunk receivers are busy. Retry shortly."},
                status_code=503,
                headers={**NO_CACHE, "Retry-After": "1"},
            )

        try:
            body = await read_body(
                request, CHUNK_BYTES, settings.read_timeout, expected=expected
            )
            saved = await storage(store.append, upload_id, offset, body)
        finally:
            patch_slots.release()
        return Response(
            status_code=204, headers={**NO_CACHE, "Upload-Offset": str(saved)}
        )

    @app.post("/uploads/{upload_id}/complete")
    async def complete(upload_id: str) -> JSONResponse:
        status = await storage(store.complete, upload_id)
        code = 202 if status["status"] in {"queued", "processing"} else 200
        return JSONResponse(status, status_code=code, headers=NO_CACHE)

    @app.get("/uploads/{upload_id}")
    async def status(upload_id: str) -> JSONResponse:
        return JSONResponse(await storage(store.status, upload_id), headers=NO_CACHE)

    @app.api_route("/uploads/{upload_id}/preview", methods=["GET", "HEAD"])
    async def preview(upload_id: str) -> FileResponse:
        return FileResponse(
            await storage(store.ready_preview, upload_id), media_type="video/mp4"
        )

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(
            WEB / "index.html", media_type="text/html", headers=NO_CACHE
        )

    app.mount("/static", StaticFiles(directory=WEB, check_dir=False), name="static")
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the ClipRelay HTTP process.")
    parser.add_argument("--data-dir", type=Path, required=True)
    add_api_options(parser)
    args = parser.parse_args()
    if args.port > 65535:
        parser.error("--port must be at most 65535.")
    settings = Settings(
        args.data_dir, args.max_size_mib * MIB, args.patch_slots, args.read_timeout
    )
    settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with process_lock(settings.data_dir / ".api.lock"):
            uvicorn.run(
                create_app(settings),
                host="127.0.0.1",
                port=args.port,
                workers=1,
                proxy_headers=False,
                access_log=False,
                timeout_graceful_shutdown=5,
            )
    except ProcessAlreadyRunning:
        parser.exit(1, "An HTTP process already owns this data directory.\n")


if __name__ == "__main__":
    main()
