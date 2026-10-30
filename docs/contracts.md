# Shared Implementation Contracts

All public dataclasses live in daily_checkin.models. Synchronous interfaces are
intentional: each browser context is created and used on the same worker thread.

```python
@dataclass(frozen=True)
class SiteConfig:
    id: str
    name: str
    origin: str
    family: str = "newapi"
    login_path: str = "/login"
    user_path: str = "/api/user/self"
    checkin_path: str = "/api/user/checkin"
    status_path: str = "/api/user/checkin"
    page_path: str = "/console/personal"
    timezone: str = "Asia/Shanghai"
    timezone_verified: bool = False
    expected_uid: str | None = None
    enabled: bool = True
    login_method: str = "manual"
    solver: str = "none"
    source: str = "builtin"
    version: int = 1

@dataclass(frozen=True)
class HttpResponse:
    status: int
    data: object
    content_type: str = "application/json"
    headers: dict[str, str] = field(default_factory=dict)

@dataclass(frozen=True)
class Identity:
    uid: str

@dataclass(frozen=True)
class Observation:
    state: str
    message: str = ""
    day: str | None = None
    reward: float | int | None = None
    reward_unit: str = "quota"
    retry_after: int | None = None

@dataclass(frozen=True)
class RunResult:
    site_id: str
    state: str
    message: str = ""
    day: str | None = None
    reward: float | int | None = None
    reward_unit: str = "quota"

@dataclass(frozen=True)
class Challenge:
    url: str
    sitekey: str
    action: str | None = None
    cdata: str | None = None

class CheckinError(Exception):
    # Message must be a fixed safe string, never raw provider text/URL/body.
    def __init__(self, state: str, message: str, retry_after: int | None = None): ...

class Transport(Protocol):
    def request(self, method: str, path: str, *,
                json_body: dict | None = None,
                headers: dict[str, str] | None = None) -> HttpResponse: ...
    def detect_challenge(self) -> Challenge | None: ...
    def fresh_login(self, login_method: str) -> HttpResponse: ...

class BrowserFactory:
    def __init__(self, data_dir: Path, *, headless: bool = True): ...
    # Context manager yields BrowserTransport; caller holds ProcessLock.
    def open(self, site: SiteConfig) -> ContextManager[Transport]: ...
    # Interactive, bind identity only after actual identity API confirmation.
    # Caller holds ProcessLock. Raises safe CheckinError on timeout/mismatch.
    def login(self, site: SiteConfig, *, timeout: int = 300) -> Identity: ...

class SiteAdapter:
    def __init__(self, site: SiteConfig, transport: Transport): ...
    def identity(self) -> Identity: ...
    def status(self, day: str) -> Observation: ...
    def submit(self, day: str, *, token: str | None = None) -> Observation: ...
    def interpret_submit(self, response: HttpResponse, day: str) -> Observation: ...

class SolverService:
    # Optional test DI: client is a synchronous zero-argument factory that
    # creates a fresh async streaming client (e.g. httpx.AsyncClient) per solve.
    # The factory runs on the solver's dedicated loop/thread; the solver owns
    # and closes its response streams and client. Do not pass a client instance
    # already bound to the caller's loop, or a synchronous/eager HTTP client.
    # clock is monotonic; sleep is an optional synchronous virtual-clock hook.
    def __init__(self, data_dir: Path, *, client=None, clock=None, sleep=None): ...
    # Reads env keys, honors site.solver opt-in and shared durable daily budget.
    # Stays synchronous, including when the caller has a running event loop
    # (Playwright sync context). Absolute network deadlines include headers and
    # the full response stream; responses are limited to 128 KiB. Cleanup has
    # separate finite bounds; the isolated loop is closed and worker joined.
    def solve(self, site: SiteConfig, challenge: Challenge) -> str: ...
    # Never returns secrets. Keys: solverq_configured, pigeon_configured, limit.
    def public_status(self) -> dict: ...
```

Config functions: `builtin_sites() -> list[SiteConfig]` in catalog;
`import_backup(payload: dict) -> ImportReport` in config (fields sites, imported,
skipped_unhealthy, skipped_disabled, duplicates, warnings). It returns only allowed
metadata. `normalize_origin(value: str) -> str`, `validate_request_path(path: str)
-> str`, `site_day(site: SiteConfig, now: datetime | None = None) -> str` in config.

Store(data_dir: Path) creates private SQLite. Methods:

- list_sites() -> list[SiteConfig]; get_site(id) -> SiteConfig
- upsert_sites(sites: list[SiteConfig]) -> int (merge by origin; preserve existing
  route knowledge and an already bound UID; reject conflicting UID)
- update_site(id, **changes) -> SiteConfig (only enabled/login_method/solver;
  expected_uid is set only through bind_identity; increments version)
- bind_identity(id, uid: str) -> SiteConfig (reject existing mismatched UID)
- receipt(site_id, uid, day) -> dict | None
- begin_attempt(site_id, uid, day, now: float, *, expected_version: int | None = None) -> bool (atomic; refuses terminal,
  pending/uncertain, or attempt limit/cooldown; persists pending)
- can_attempt(site_id, uid, day, now: float) -> bool (read-only daily cap and cross-day cooldown check)
- can_read(site_id, uid, now: float) -> bool (account/site-scoped durable HTTP read cooldown;
  independent of the default mutation cooldown and pending reconciliation barrier)
- record_preflight_failure(site_id, uid, day, observation, now: float) -> None
  (counts transient read/solver failures without manufacturing an uncertain mutation)
- record_result(site_id, uid, day, observation: Observation, now: float) -> None
  (preserves attempt count and confirmed receipts/rewards; tracks retry_after from
  response receipt time, not mutation admission time)
- latest_results() -> dict[str, dict]; last results for UI, no credentials

Both result-recording methods atomically persist explicit Retry-After in a
separate cross-day read cooldown. Invalid/missing rate-limit waits fall back to
600 seconds. Existing databases gain this table automatically; a pending
mutation's default 600-second delay alone does not block its first recovery read.

`ProcessLock(data_dir / "execution.lock")` is a context manager that raises
`BusyError` on contention, releases on exception/process exit, no stale PID hacks.

Runner(store, transport_factory, solver=None, *, clock=None):
- run(site_ids: list[str] | None = None, *, execute: bool = False,
  on_result: Callable[[RunResult], None] | None = None) -> list[RunResult]
  (optional synchronous callback, once per completed site after any receipt write
  and context cleanup attempt; runs on the runner worker thread before the next site)
- run_site(site_id: str, *, execute: bool = False) -> RunResult (internal lock is
  held by run; use only from run except controlled tests)
- login(site_id: str, *, timeout: int = 300) -> Identity

## HTTP API

`create_app(data_dir: Path, *, runner=None) -> FastAPI` in web.py supports DI.
All responses JSON. Error bodies use `detail` with safe text. No arbitrary paths
or URLs may be submitted to execution endpoints. One background job at a time.

- GET /api/session -> {csrf_token, solver: {solverq_configured,pigeon_configured,limit}}
- GET /api/sites -> {sites: [{id,name,origin,family,enabled,login_method,solver,
  bound,timezone,timezone_verified,source,last_result: null|{state,message,day,
  reward,reward_unit,updated_at}}]}
- GET /api/job -> {running: bool, kind: null|"run"|"login", site_id: null|string,
  results: list[RunResult], error: null|string}
  (results includes completed sites while the batch is still running)
- POST /api/run body {site_ids: null|list[str], execute: bool}; 202 or 409 busy.
- POST /api/sites/{id}/login body {}; 202 or 409 busy.
- PATCH /api/sites/{id} body only {enabled?,login_method?,solver?}; returns site.
- GET /health -> {status:"ok"}; performs no authenticated work.

GET /api/sites and GET /api/job read only local state. The dashboard refreshes
these endpoints while a job is busy, retaining its finite polling/idle/visibility
limits; polling never starts further website requests.

Mutations require X-Checkin-Token from /api/session and a same-origin Origin when
present; reject cross-site Fetch Metadata and unexpected Host. Static assets at
/, /static/app.js, /static/styles.css. No credential editing UI in this version.

CLI: `python -m daily_checkin [--data-dir PATH] init`, `import-backup PATH`, `list`,
`run [--site ID ...] [--execute]`, `login ID [--timeout SECONDS]`,
`serve [--port 8769]`. Default data root is LOCALAPPDATA/DailyCheckin on Windows,
or XDG_DATA_HOME/daily-checkin (fallback ~/.local/share/daily-checkin) on POSIX.
init loads built-ins, import merges backup metadata, run defaults read-only.
Use module invocation in scripts, no global interpreter mutation.
