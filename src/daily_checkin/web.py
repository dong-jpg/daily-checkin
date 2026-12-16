import secrets
import threading
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .catalog import builtin_sites
from .locking import BusyError, ProcessLock
from .models import CheckinError
from .storage import Store


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Field(default=None, max_length=1000)
    execute: StrictBool = False


class SiteUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool | None = None
    login_method: Literal["manual", "linuxdo", "github", "rainyun-auto", "sub2api-auto"] | None = None
    login_surface: Literal["dedicated", "daily"] | None = None
    solver: Literal["none", "solverq", "pigeon"] | None = None
    lottery: Literal["off", "bonus", "free", "paid"] | None = None


class Worker:
    def __init__(self, runner):
        self.runner = runner
        self.lock = threading.Lock()
        self.state = {"running": False, "kind": None, "site_id": None, "results": [], "error": None}

    def snapshot(self):
        with self.lock:
            return {**self.state, "results": list(self.state["results"])}

    def start(self, kind, *, site_id=None, site_ids=None, execute=False):
        with self.lock:
            if self.state["running"]:
                raise HTTPException(409, "Another job is running")
            self.state = {"running": True, "kind": kind, "site_id": site_id, "results": [], "error": None}

        def perform():
            def publish(result):
                with self.lock:
                    self.state["results"].append(asdict(result))

            try:
                if kind == "login":
                    self.runner.login(site_id)
                    results = []
                else:
                    results = [asdict(result) for result in self.runner.run(site_ids, execute=execute,
                                                                          on_result=publish)]
                with self.lock:
                    self.state["results"] = results
            except BusyError:
                with self.lock:
                    self.state["error"] = "Another process is using the dedicated browser."
            except CheckinError as error:
                from .runner import MESSAGES
                with self.lock:
                    self.state["error"] = MESSAGES.get(error.state, "The operation could not be completed.")
            except Exception:
                with self.lock:
                    self.state["error"] = "The operation failed. No unverified success was recorded."
            finally:
                with self.lock:
                    self.state["running"] = False

        threading.Thread(target=perform, name="daily-checkin-worker", daemon=True).start()


def create_app(data_dir: Path, *, runner=None, relay=None, reader_app=None, reader_shutdown=None) -> FastAPI:
    from .solvers import SolverService

    store = Store(data_dir)
    if not store.list_sites():
        store.upsert_sites(builtin_sites())
    solver = SolverService(data_dir)
    if relay is None:
        from .relay import LoginRelay
        relay = LoginRelay()
    if runner is None:
        from .browser import BrowserFactory
        from .runner import Runner
        runner = Runner(store, BrowserFactory(data_dir, relay=relay), solver)
    worker = Worker(runner)
    token = secrets.token_urlsafe(32)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            if reader_shutdown is not None:
                try:
                    await reader_shutdown()
                except Exception:
                    pass

    app = FastAPI(
        title="Daily Checkin", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    def _harden(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        return response

    @app.middleware("http")
    async def local_security(request: Request, call_next):
        path = request.url.path
        if path == "/browser-login.html" or path.startswith("/api/browser-relay/"):
            # Ticket-authenticated helper surface: the extension lives in the
            # daily browser, so the CSRF session token and same-origin Origin
            # rules do not apply. Origin, if present, must still be loopback
            # or an installed extension; everything else is refused.
            origin = request.headers.get("origin") or ""
            suffix = origin[19:] if origin.startswith("chrome-extension://") else ""
            allowed = (
                not origin
                or origin.startswith("http://127.0.0.1:")
                or origin.startswith("http://localhost:")
                or (32 <= len(suffix) <= 64 and all(character in "abcdefghijklmnop" for character in suffix))
            )
            if not allowed:
                return JSONResponse({"detail": "Relay origin is not allowed"}, status_code=403)
            if path.startswith("/api/browser-relay/") and request.method == "OPTIONS":
                return JSONResponse({}, status_code=204, headers={
                    "Access-Control-Allow-Origin": origin or "*",
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, X-Browser-Relay-Ticket",
                    "Access-Control-Allow-Private-Network": "true",
                    "Vary": "Origin",
                })
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            if origin is not None:
                response.headers["Access-Control-Allow-Origin"] = origin
                response.headers["Vary"] = "Origin"
            return response
        if path == "/reader" or path.startswith("/reader/"):
            # The mounted reader app enforces its own Host, Origin and token
            # rules; do not require the check-in session token for it.
            return _harden(await call_next(request))
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "Cross-site access is not allowed"}, status_code=403)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            supplied = request.headers.get("x-checkin-token", "")
            origin = request.headers.get("origin")
            expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
            if not secrets.compare_digest(supplied, token) or (origin is not None and origin != expected):
                return JSONResponse({"detail": "Local session authorization required"}, status_code=403)
        return _harden(await call_next(request))

    def site_view(site, latest, lotteries):
        return {key: getattr(site, key) for key in (
            "id", "name", "origin", "family", "enabled", "login_method", "login_surface", "solver",
            "timezone", "timezone_verified", "source"
        )} | {
            "bound": site.expected_uid is not None, "last_result": latest.get(site.id),
            "lottery": getattr(site, "lottery", "off"),
            "lottery_report": lotteries.get(site.id),
        }

    def require_site(identifier):
        try:
            return store.get_site(identifier)
        except KeyError:
            raise HTTPException(404, "Unknown site") from None

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/session")
    def session():
        return {"csrf_token": token, "solver": solver.public_status()}

    @app.get("/api/sites")
    def sites():
        latest = store.latest_results()
        lotteries = store.latest_lotteries()
        return {"sites": [site_view(site, latest, lotteries) for site in store.list_sites()]}

    @app.get("/api/job")
    def job():
        return worker.snapshot()

    @app.post("/api/run", status_code=202)
    def run(payload: RunRequest):
        if payload.site_ids is not None:
            for identifier in payload.site_ids:
                require_site(identifier)
        worker.start("run", site_ids=payload.site_ids, execute=payload.execute)
        return {"accepted": True}

    @app.post("/api/sites/{identifier}/login", status_code=202)
    def login(identifier: str):
        require_site(identifier)
        worker.start("login", site_id=identifier)
        return {"accepted": True}

    @app.patch("/api/sites/{identifier}")
    def update(identifier: str, payload: SiteUpdate):
        require_site(identifier)
        try:
            site = store.update_site(identifier, **payload.model_dump(exclude_none=True))
        except ValueError:
            raise HTTPException(422, "Invalid configuration update") from None
        return site_view(site, store.latest_results(), store.latest_lotteries())

    @app.delete("/api/sites/{identifier}")
    def remove(identifier: str):
        require_site(identifier)
        if worker.snapshot()["running"]:
            raise HTTPException(409, "A background job is running; try again after it finishes")
        try:
            # Mutually exclusive with any runner execution, including a CLI
            # run/login in another process that this worker knows nothing about.
            with ProcessLock(store.data_dir / "execution.lock"):
                store.delete_site(identifier)
        except BusyError:
            raise HTTPException(409, "Another check-in or login process is running") from None
        return {"deleted": identifier}

    assets = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=assets, check_dir=False), name="static")

    @app.get("/")
    def index():
        return FileResponse(assets / "index.html")

    @app.get("/browser-login.html")
    def helper_page():
        return FileResponse(assets / "browser-login.html")

    def relay_dispatch(action: str, request: Request):
        ticket = request.headers.get("x-browser-relay-ticket", "")
        if not ticket:
            raise HTTPException(401, "A relay ticket is required")
        payload = None
        if request.method == "POST":
            content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
            length = request.headers.get("content-length")
            if content_type != "application/json" or not length or int(length) > 32768:
                raise HTTPException(400, "The relay request body is not valid")
            payload = getattr(request.state, "relay_body", None)
        try:
            return relay.dispatch(action, ticket, payload)
        except ValueError:
            raise HTTPException(400, "The relay request is invalid, processed, or expired") from None
        except KeyError:
            raise HTTPException(401, "The relay ticket is invalid or expired") from None

    async def relay_json(request: Request):
        try:
            payload = await request.json()
        except Exception:
            raise ValueError("The relay request body is not valid") from None
        if not isinstance(payload, dict):
            raise ValueError("The relay request body is not valid")
        return payload

    @app.get("/api/browser-relay/state")
    def relay_state(request: Request):
        return relay_dispatch("state", request)

    @app.post("/api/browser-relay/claim")
    async def relay_claim(request: Request):
        try:
            body = await relay_json(request)
        except ValueError:
            raise HTTPException(400, "The relay request body is not valid") from None
        request.state.relay_body = body
        return relay_dispatch("claim", request)

    @app.post("/api/browser-relay/callback")
    async def relay_callback(request: Request):
        try:
            body = await relay_json(request)
        except ValueError:
            raise HTTPException(400, "The relay request body is not valid") from None
        request.state.relay_body = body
        return relay_dispatch("callback", request)

    @app.post("/api/browser-relay/credentials")
    async def relay_credentials(request: Request):
        try:
            body = await relay_json(request)
        except ValueError:
            raise HTTPException(400, "The relay request body is not valid") from None
        request.state.relay_body = body
        return relay_dispatch("credentials", request)

    @app.post("/api/browser-relay/cancel")
    async def relay_cancel(request: Request):
        try:
            body = await relay_json(request)
        except ValueError:
            raise HTTPException(400, "The relay request body is not valid") from None
        request.state.relay_body = body
        return relay_dispatch("cancel", request)

    @app.get("/reader", include_in_schema=False)
    def reader_redirect():
        return RedirectResponse(url="/reader/", status_code=307)

    if reader_app is not None:
        app.mount("/reader", reader_app, name="reader")
    else:
        @app.get("/reader/", include_in_schema=False)
        def reader_unavailable():
            return HTMLResponse(
                "<!doctype html><meta charset='utf-8'><title>阅读工作台</title>"
                "<p>阅读工作台没有启动：阅读专用浏览器配置正被其他进程占用，或已使用 --no-reader。"
                "结束占用后重启 serve。</p>",
                status_code=503,
            )

    app.state.worker = worker
    app.state.store = store
    app.state.relay = relay
    return app
