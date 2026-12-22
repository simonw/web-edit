"""Starlette application factory used by the CLI and embedders."""

import json
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .files import IMAGE_LIMIT, TEXT_LIMIT, FileError, FileStore
from .security import allowed_hosts_for, is_allowed_host
from .uploads import UploadStore

STATIC = Path(__file__).parent / "static"


class BrowserProtection:
    """Check hosts against DNS rebinding and require a non-simple write header."""

    def __init__(self, app, allowed_hosts):
        self.app = app
        self.allowed_hosts = allowed_hosts

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            if not is_allowed_host(scope["headers"], self.allowed_hosts):
                await JSONResponse(
                    {
                        "error": "Host not allowed. Configure --allowed-host to allow an additional hostname or IP address."
                    },
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
                return
            headers = dict(scope["headers"])
            if (
                scope["method"] not in {"GET", "HEAD", "OPTIONS"}
                and headers.get(b"x-web-edit") != b"1"
            ):
                await JSONResponse(
                    {"error": "Missing X-Web-Edit header."}, status_code=403
                )(scope, receive, send)
                return

            async def secure_send(message):
                if message["type"] == "http.response.start":
                    message.setdefault("headers", []).extend(
                        [
                            (b"x-content-type-options", b"nosniff"),
                            (b"cache-control", b"no-store"),
                            (b"referrer-policy", b"no-referrer"),
                        ]
                    )
                await send(message)

            await self.app(scope, receive, secure_send)
        else:
            await self.app(scope, receive, send)


async def handle_error(request, error):
    if isinstance(error, FileError):
        return JSONResponse(
            {"error": str(error), **error.details}, status_code=error.status
        )
    if isinstance(error, FileNotFoundError):
        return JSONResponse({"error": "File or folder not found."}, status_code=404)
    if isinstance(error, PermissionError):
        return JSONResponse(
            {"error": "Permission denied for this file or folder."}, status_code=403
        )
    return JSONResponse(
        {"error": "The filesystem operation could not be completed."}, status_code=400
    )


def create_app(directory=".", *, host="127.0.0.1", allowed_hosts=()):
    trusted_hosts = allowed_hosts_for(host, allowed_hosts)
    store = FileStore(directory)
    uploads = UploadStore(store)

    def index(request):
        return FileResponse(
            STATIC / "index.html",
            headers={
                "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
            },
        )

    def browse(request):
        return JSONResponse(store.browse(request.query_params.get("path", "")))

    def read_text(request):
        return JSONResponse(store.text(request.query_params.get("path", "")))

    async def read_json(request, limit, message):
        chunks = bytearray()
        async for chunk in request.stream():
            chunks.extend(chunk)
            if len(chunks) > limit:
                raise FileError(message, 413)
        try:
            body = json.loads(chunks)
        except (ValueError, UnicodeDecodeError):
            raise FileError("Invalid JSON.")
        if not isinstance(body, dict):
            raise FileError("Provide a JSON object.")
        return body

    async def save_text(request):
        # Bound JSON before decoding, allowing for JSON's escaped representation.
        body = await read_json(
            request, TEXT_LIMIT * 6 + 8192, "Text editing is limited to 10 MiB."
        )
        if "path" not in body or "content" not in body:
            raise FileError("Provide path and content.")
        result = await run_in_threadpool(
            store.save_text, body["path"], body["content"], body.get("version")
        )
        return JSONResponse(result)

    async def upload(request):
        async with request.form(max_files=1, max_fields=2) as form:
            file = form.get("file")
            relative = form.get("path")
            expected = form.get("version")
            if not isinstance(file, UploadFile) or not isinstance(relative, str):
                raise FileError("Provide a file and destination path.")
            if expected is not None and not isinstance(expected, str):
                raise FileError("Invalid version.")
            result = await run_in_threadpool(store.write, relative, file.file, expected)
            return JSONResponse(result, status_code=201)

    async def start_upload(request):
        body = await read_json(request, 65536, "This request is too large.")
        result = await run_in_threadpool(
            uploads.start,
            body.get("path"),
            body.get("name"),
            body.get("size"),
            body.get("modified"),
            body.get("version"),
        )
        return JSONResponse(result)

    async def upload_piece(request):
        encoding = request.headers.get("content-encoding", "identity")
        if encoding not in {"gzip", "identity"}:
            raise FileError("Pieces can only be compressed with gzip.", 415)
        writer = await run_in_threadpool(
            uploads.piece,
            request.path_params["upload_id"],
            request.path_params["index"],
            encoding == "gzip",
        )
        try:
            async for chunk in request.stream():
                await run_in_threadpool(writer.feed, chunk)
            await run_in_threadpool(writer.finish)
        except ClientDisconnect:
            # Expected on an unreliable connection. The browser sends the piece again.
            return Response(status_code=400)
        finally:
            writer.close()
        return JSONResponse({"received": request.path_params["index"]})

    async def finish_upload(request):
        body = await read_json(request, 65536, "This request is too large.")
        result = await run_in_threadpool(
            uploads.finish, request.path_params["upload_id"], body.get("version")
        )
        return JSONResponse(result, status_code=201)

    def discard_upload(request):
        uploads.discard(request.path_params["upload_id"])
        return JSONResponse({"discarded": True})

    def download(request):
        path = store.regular_file(request.query_params.get("path", ""))
        return FileResponse(
            path, filename=path.name, media_type="application/octet-stream"
        )

    def delete(request):
        return JSONResponse(
            store.delete(
                request.query_params.get("path", ""),
                request.query_params.get("kind"),
                request.query_params.get("version"),
            )
        )

    def image(request):
        path = store.regular_file(request.query_params.get("path", ""))
        mime = store.image_type(path)
        if not mime or path.stat().st_size >= IMAGE_LIMIT:
            raise FileError(
                "Image previews are available for images smaller than 2 MB.", 415
            )
        return FileResponse(
            path,
            media_type=mime,
            headers={"Content-Security-Policy": "sandbox; default-src 'none'"},
        )

    app = Starlette(
        routes=[
            Route("/", index),
            Route("/api/browse", browse),
            Route("/api/text", read_text, methods=["GET"]),
            Route("/api/text", save_text, methods=["PUT"]),
            Route("/api/upload", upload, methods=["POST"]),
            Route("/api/uploads", start_upload, methods=["POST"]),
            Route("/api/uploads/{upload_id}", finish_upload, methods=["POST"]),
            Route("/api/uploads/{upload_id}", discard_upload, methods=["DELETE"]),
            Route(
                "/api/uploads/{upload_id}/{index:int}", upload_piece, methods=["PUT"]
            ),
            Route("/api/download", download),
            Route("/api/file", delete, methods=["DELETE"]),
            Route("/api/image", image),
            Mount("/static", StaticFiles(directory=STATIC), name="static"),
        ],
        exception_handlers={FileError: handle_error, OSError: handle_error},
    )
    app.add_middleware(BrowserProtection, allowed_hosts=trusted_hosts)
    app.state.store = store
    return app
