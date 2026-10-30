import secrets
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .catalog import builtin_sites
from .locking import BusyError
from .models import CheckinError
from .storage import Store


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Field(default=None, max_length=1000)
    execute: StrictBool = False


class SiteUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool | None = None
    login_method: Literal["manual", "linuxdo", "github"] | None = None
    solver: Literal["none", "solverq", "pigeon"] | None = None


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


def create_app(data_dir: Path, *, runner=None) -> FastAPI:
    from .solvers import SolverService

    store = Store(data_dir)
    if not store.list_sites():
        store.upsert_sites(builtin_sites())
    solver = SolverService(data_dir)
    if runner is None:
        from .browser import BrowserFactory
        from .runner import Runner
        runner = Runner(store, BrowserFactory(data_dir), solver)
    worker = Worker(runner)
    token = secrets.token_urlsafe(32)
    app = FastAPI(title="Daily Checkin", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def local_security(request: Request, call_next):
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "Cross-site access is not allowed"}, status_code=403)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            supplied = request.headers.get("x-checkin-token", "")
            origin = request.headers.get("origin")
            expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
            if not secrets.compare_digest(supplied, token) or (origin is not None and origin != expected):
                return JSONResponse({"detail": "Local session authorization required"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        return response

    def site_view(site, latest):
        return {key: getattr(site, key) for key in (
            "id", "name", "origin", "family", "enabled", "login_method", "solver", "timezone",
            "timezone_verified", "source"
        )} | {"bound": site.expected_uid is not None, "last_result": latest.get(site.id)}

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
        return {"sites": [site_view(site, latest) for site in store.list_sites()]}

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
        return site_view(site, store.latest_results())

    assets = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=assets, check_dir=False), name="static")

    @app.get("/")
    def index():
        return FileResponse(assets / "index.html")

    app.state.worker = worker
    app.state.store = store
    return app
