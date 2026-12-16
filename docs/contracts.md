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
    login_surface: str = "dedicated"
    solver: str = "none"
    source: str = "builtin"
    version: int = 1
    # Sub2api lottery automation: off | bonus | free | paid (k40 ships "free")
    lottery: str = "off"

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
    # The day's lottery report for a sub2api site that drew; display only,
    # the stored copy lives in the lotteries table.
    lottery: dict | None = None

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
- update_site(id, **changes) -> SiteConfig (only enabled/login_method/login_surface/
  solver/lottery; expected_uid is set only through bind_identity; increments version;
  a stored config that predates the lottery field adopts the built-in default
  when upsert_sites merges a built-in whose origin already exists)
- delete_site(id) -> None (removes the site row plus its receipts, cooldowns and
  lotteries in one transaction; KeyError if unknown; re-adding the same origin starts fresh)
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
- record_lottery(site_id, uid, day, report: dict, now: float) -> None (one JSON
  report per site/uid/day; a later run replaces the same day's copy; rejects
  non-JSON-encodable reports)
- latest_lotteries() -> dict[str, dict]; the newest lottery report per site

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
  and context cleanup attempt; runs on the runner worker thread before the next site;
  a site deleted mid-run yields a skipped result instead of failing the batch)
- run_site(site_id: str, *, execute: bool = False) -> RunResult (internal lock is
  held by run; use only from run except controlled tests)
- login(site_id: str, *, timeout: int = 300) -> Identity

## HTTP API

`create_app(data_dir: Path, *, runner=None) -> FastAPI` in web.py supports DI.
All responses JSON. Error bodies use `detail` with safe text. No arbitrary paths
or URLs may be submitted to execution endpoints. One background job at a time.

- GET /api/session -> {csrf_token, solver: {solverq_configured,pigeon_configured,limit}}
- GET /api/sites -> {sites: [{id,name,origin,family,enabled,login_method,solver,
  lottery,lottery_report,bound,timezone,timezone_verified,source,last_result:
  null|{state,message,day,reward,reward_unit,updated_at}}]}
- GET /api/job -> {running: bool, kind: null|"run"|"login", site_id: null|string,
  results: list[RunResult], error: null|string}
  (results includes completed sites while the batch is still running)
- POST /api/run body {site_ids: null|list[str], execute: bool}; 202 or 409 busy.
- POST /api/sites/{id}/login body {}; 202 or 409 busy.
- PATCH /api/sites/{id} body only {enabled?,login_method?,login_surface?,solver?,lottery?}; returns site.
- DELETE /api/sites/{id} -> {deleted: id}; 404 unknown; 409 while a background
  job runs or another process holds the execution lock. Local metadata only;
  create_app re-seeds built-ins only when the sites table is empty at startup.
- GET /health -> {status:"ok"}; performs no authenticated work.

GET /api/sites and GET /api/job read only local state. The dashboard refreshes
these endpoints while a job is busy, retaining its finite polling/idle/visibility
limits; polling never starts further website requests.

Mutations require X-Checkin-Token from /api/session and a same-origin Origin when
present; reject cross-site Fetch Metadata and unexpected Host. Static assets at
/, /static/app.js, /static/styles.css, /browser-login.html (+ /static/browser-login.js),
and /static/browser_helper/* (a loadable unpacked MV3 extension). No credential
editing UI in this version.

## Browser Login Relay

`LoginRelay(base_url, launcher, clock, sleep, browser)` in relay.py mediates an
optional daily-browser login surface (`SiteConfig.login_surface` in
{"dedicated","daily"}; default dedicated). begin(authorization_url, site_id=,
site_origin=, site_login_path=, mode=) opens the user's daily browser at
`<base_url>/browser-login.html#<one-shot ticket>`; tickets are token_urlsafe(32),
stored only as sha256 digests, expire in 360 s, and bind a client nonce on claim.
dispatch(action, ticket, payload) implements state/claim/callback/cancel/
credentials with strict payload validation; wait(ticket, timeout) blocks the
login worker until the helper reports back, then the callback is navigated inside
the tool-owned browser page and identity verification proceeds unchanged.

Helper endpoints (ticket header X-Browser-Relay-Ticket; exempt from the CSRF
token but restricted to loopback or chrome-extension://[a-p]{32,64} origins,
strict JSON bodies <= 32 KiB, CORS preflight with private-network allowance):

- GET /api/browser-relay/state
- POST /api/browser-relay/claim {client, helper_version}
- POST /api/browser-relay/callback {client, callback}
- POST /api/browser-relay/credentials {client, credentials:{uid,token,refresh_token?}}
- POST /api/browser-relay/cancel {client}

create_app(data_dir, *, runner=None, relay=None) injects the relay into the
default BrowserFactory so `login_surface == "daily"` sites route through it.

CLI: `python -m daily_checkin [--data-dir PATH] init`, `import-backup PATH`, `list`,
`remove ID`, `run [--site ID ...] [--execute] [--renew] [--renew-product-type T ...]`,
`login ID [--timeout SECONDS]`,
`renew [--product-type T ...] [--days N] [--threshold-days N]
[--blacklist ID ...] [--max-renewals N] [--execute]`, `serve [--port 8769]`. Default data root is LOCALAPPDATA/DailyCheckin on Windows,
or XDG_DATA_HOME/daily-checkin (fallback ~/.local/share/daily-checkin) on POSIX.
init loads built-ins, import merges backup metadata, run defaults read-only.
Use module invocation in scripts, no global interpreter mutation.

## Sub2api password login

`login_method="sub2api-auto"` (k40 defaults to it) lets an expired sub2api
session recover once per browser session: `SiteAdapter.identity()` sees the
401, calls `BrowserTransport.sub2api_auto_login()`, and retries the identity
request once. The credentials come only from
`DAILY_CHECKIN_<ID>_ACCOUNT` / `_PASSWORD` (sub2api_login.py; the site id
uppercased, non-alphanumerics to underscores) and never reach the store, the
UI or the logs. The one request is the family's own `POST
/api/v1/auth/login` (already in the browser guard's login allowlist), and the
returned token is stored by the fixed page action in the site's own
localStorage keys (`auth_token`, `refresh_token`, `token_expires_at`,
`auth_user`) — nothing secret is returned to Python. A missing pair, a
rejected password or a second attempt in the same session fails closed to
`needs_verification` / `needs_login`; manual login stays the fallback.

## Sub2api daily lottery

`SiteConfig.lottery` ("off" by default; k40 ships "free") opts a sub2api site
into the family's own daily lottery. sub2api_lottery.run() first reads GET
/api/v1/lottery/status and stops on any closed window; each POST
/api/v1/lottery carries a fresh random idempotency key and is followed by a
fresh random pause (2-6 s) so the timing never looks automated. "bonus" draws
are the site's gifted rounds, "free" spends free quota, and only the explicit
"paid" mode may spend real balance; _MAX_DRAWS bounds the sequence. The
report aggregates only numbers the site returned (costs, prizes, per-draw
items, stopped, error) and never propagates a failure: Runner._lottery_after
runs it only after the same day's check-in was confirmed, records it in the
lotteries table per site/uid/day, and a lottery error can never rewrite a
check-in verdict. The UI shows the stored copy on the site card and the 今日总览
tab as site.lottery_report (via Store.latest_lotteries); the /api/job snapshot
additionally carries it as RunResult.lottery. The browser guard admits the two lottery routes for the
sub2api family and exactly one fixed draw body shape, riding the same one-shot
grant as the check-in request.

## Rainyun page family

`rainyun` is the only family with no HTTP routes at all: `user_path`,
`checkin_path` and `status_path` are empty, and the site is described by
`page_path=/account/reward/earn` plus `login_method="rainyun-auto"`.

`adapter_for(site, transport)` in adapters.py returns `RainyunAdapter`
(rainyun.py); every other family still gets `SiteAdapter`. Runner and the
browser's own identity check both go through it, so a page-driven family can
never be reached through a registered request path.

The DOM channel is `PageTransport` in models.py -- four closed actions, and no
argument can be supplied by a caller:

| action | effect |
| --- | --- |
| `open_checkin_page()` | navigates to the site's own `page_path` |
| `read_site_state()` | `{badge,title,status}` from three fixed selectors |
| `click_checkin()` | click the button, choose the 500-point reward, start Cap, wait for the signed marker |
| `auto_login()` | fill the login form from the environment, start Cap, wait to leave the login page |

Selectors, markers and timeouts are module constants in rainyun.py,
rainyun_login.py and browser.py. Nothing from configuration, the UI, a backup
import or a site record is interpolated into a page script.

`BrowserTransport._guard_request` still aborts every unexpected request. A DOM
action raises `_dom_grants` for its own duration only: the counter is consumed
one request at a time, only for the site's own origin and only from the main
frame. `click_checkin` allows 8, `auto_login` allows 12, and both restore the
previous value in a `finally` block.

Identity: the browser session proves the login (`read_site_state` must see the
earn page), and `GET https://api.v2.rainyun.com/user/` with the API key proves
the account, so `expected_uid` is the API profile id. A missing key is
`needs_login`, never a guess.

States: `already` when the badge is not 去签到 or the signed markers appear;
`due` when the badge asks for a check-in; `success` with reward 500 and unit
`points` only after the page itself confirms; a click without confirmation
raises `uncertain` (ambiguous mutation, reconcile only); an unreadable page is
`failed` before the click, and `needs_login` when the earn page is not
authenticated. Auto login is attempted at most once per browser session; a
Tencent slider fails closed to `needs_login` so a person logs in once.

## Altare team-scoped family

`altare` is a registered HTTP family whose routes carry one team id, so its
SiteConfig holds templates:

- `user_path=/api/user/me`
- `status_path=/api/tenants/{tenant}/rewards`
- `checkin_path=/api/tenants/{tenant}/rewards/claim`

`adapter_for()` returns `AltareAdapter` (altare.py). The adapter reads
`GET /api/tenants`, keeps only teams whose `role` is `"owner"` (at most 20),
and substitutes a tenant matching `[A-Za-z0-9_-]{1,64}` into one template. No
team id, token, script or URL is accepted from configuration, the UI, a backup
import or a site record.

`BrowserTransport._tenant_template_route` is the only place the tenant segment
is admitted: `GET /api/tenants` is a fixed route, the placeholder must appear
exactly once in the configured template, and queries or other methods are
refused. A template containing the placeholder is never added to the literal
route allowlist, so the unexpanded path is rejected at the boundary.

Auth: the console keeps its bearer token in `localStorage.manhattan_token`.
The page fetch channel attaches it only for `family == "altare"` and adds an
`Idempotency-Key` to POST, mirroring the console client. The token never
returns to Python, is never stored, and is never logged. `_LOGIN_POST_PATHS`
also covers `/api/auth/login`, `/api/auth/login/challenge` and
`/api/auth/step-up/verify` so a manual email/password login is not aborted by
the request guard.

Identity: `GET /api/user/me` -> `{user: {id, emailVerified}}`; the bound UID is
`user.id`. `emailVerified === false` is `needs_verification`; nothing else is
read from the profile.

States: `due` when any owned team's `daily.canClaim` is `true`; `already` when
every owned team was read and reports `false`; a per-team read problem is kept
and returned only if no owned team is due; `unsupported` when no owned team
exists. The 20-team cap applies to owned teams, not to every row in the list.
Submission is one POST to the due team, then a fresh status read: `success`
(unit `cents`, from `totalRewardCents`) only when the claim flag is gone;
otherwise `uncertain`, or `already` when that read shows today's claim. The
day boundary is UTC, verified.

## Point renewal

`renew` is a separate CLI command that never opens a browser; `renew --web`
opts into the signed-in website session instead. `run --renew` appends the
same report to a run — every product type unless `--renew-product-type`, and
points are spent only when the run executes. Two interchangeable channels
reach `https://api.v2.rainyun.com`, both accepted by `plan_renewals`:

- `rainyun_points.RainyunClient` sends `x-api-key` from
  `DAILY_CHECKIN_RAINYUN_API_KEY`. The service refuses point spending for
  API keys, so this channel reports but cannot execute.
- `rainyun_web.RainyunWebClient` runs the same calls inside the signed-in
  app.rainyun.com page (`BrowserTransport.rainyun_api`): the fetch carries
  the page's cookies, and POSTs replay the site's CSRF handshake (GET
  `/user/csrf`, `X-CSRF-Token` header, one retry on code 10012). This is the
  only channel that can spend points. `run --renew` prefers it whenever the
  rainyun site exists, is enabled and has a live session, and falls back to
  the API key channel otherwise; the report names the channel it used.

Both channels speak the same requests:

- GET `/user/` -> `data.Points`, `data.ID`
- GET `/product/id_list?product_type=T`
- GET `/product/T/ID/` -> `Data.ExpDate`, `RenewPointPrice["N"]`
- POST `/product/point_renew` `{duration_day, product_id, product_type}`

`plan_renewals` is read-only unless `execute=True`. Skips, in order: unreadable
expiry, `days_left > threshold_days`, blacklisted id, no price for the requested
day count, `max_renewals` reached. Every entry
reports `action`, `reason`, `days_left` and `points_cost`; the report carries
`points`, `points_after`, `executed` and `errors` (the command exits 1 when
`errors` is non-zero). Option validation happens before any request, and an
error message never echoes the key.
