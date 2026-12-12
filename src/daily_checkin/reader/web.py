"""Loopback-only local controls. GET routes never operate the browser."""

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .models import ReaderError

COMMANDS = frozenset(
    {
        "login",
        "bind",
        "diagnose",
        "start",
        "pause",
        "resume",
        "stop",
        "close",
        "refresh_summary",
        "recheck",
        "diagnostic_refresh",
        "diagnostic_new_tab",
        "diagnostic_restart",
    }
)
MAX_CONTROL_BYTES = 16384
BODY_TIMEOUT_SECONDS = 3
ASSETS = Path(__file__).parent / "static"


def create_app(coordinator, *, host="127.0.0.1", port=8771):
    if host not in {"127.0.0.1", "localhost"} or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Only a valid loopback endpoint is supported")
    authorities = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    token = secrets.token_urlsafe(32)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            await coordinator.shutdown()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_boundary(request: Request, call_next):
        headers = request.headers
        hosts = headers.getlist("host")
        request_origins = headers.getlist("origin")
        if len(hosts) != 1 or hosts[0] not in authorities:
            response = JSONResponse({"error": "invalid_host"}, status_code=400)
        elif (
            (request_origins and (len(request_origins) != 1 or request_origins[0] not in origins))
            or headers.get("sec-fetch-site") not in (None, "same-origin", "none")
        ):
            response = JSONResponse({"error": "origin_not_allowed"}, status_code=403)
        else:
            response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'self'; script-src 'self'; style-src 'self'; "
                    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                    "base-uri 'none'; form-action 'self'"
                ),
                "X-Frame-Options": "DENY",
            }
        )
        return response

    @app.get("/api/bootstrap")
    async def bootstrap():
        return {"token": token}

    @app.get("/api/status")
    async def status():
        return coordinator.status()

    @app.get("/api/export")
    async def export():
        data = coordinator.store.export_events()
        return JSONResponse(
            data,
            headers={
                "Content-Disposition": 'attachment; filename="linuxdo-reader-diagnostics.json"',
            },
        )

    @app.post("/api/control")
    async def control(request: Request):
        supplied = request.headers.getlist("x-reader-token")
        request_origins = request.headers.getlist("origin")
        if (
            len(request_origins) != 1
            or request_origins[0] not in origins
            or len(supplied) != 1
            or not supplied[0].isascii()
            or not secrets.compare_digest(supplied[0], token)
        ):
            return JSONResponse({"error": "control_not_authorized"}, status_code=403)
        if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
            return JSONResponse({"error": "json_required"}, status_code=415)
        raw = bytearray()
        try:
            async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > MAX_CONTROL_BYTES:
                        return JSONResponse({"error": "request_too_large"}, status_code=413)
        except TimeoutError:
            return JSONResponse({"error": "request_timeout"}, status_code=408)
        try:
            body = json.loads(raw)
            if (
                not isinstance(body, dict)
                or set(body) - {"action", "payload"}
                or not isinstance(body.get("action"), str)
                or body["action"] not in COMMANDS
                or not isinstance(body.get("payload", {}), dict)
            ):
                raise ValueError
        except (ValueError, UnicodeError):
            return JSONResponse({"error": "invalid_request"}, status_code=422)
        try:
            return await coordinator.command(body["action"], body.get("payload", {}))
        except ReaderError as error:
            return JSONResponse({"error": error.code}, status_code=409)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    @app.get("/")
    async def index():
        return FileResponse(ASSETS / "index.html", media_type="text/html")

    @app.get("/static/{asset}")
    async def asset_file(asset: str):
        types = {"styles.css": "text/css", "app.js": "text/javascript"}
        if asset not in types:
            return Response(status_code=404)
        return FileResponse(ASSETS / asset, media_type=types[asset])

    return app
