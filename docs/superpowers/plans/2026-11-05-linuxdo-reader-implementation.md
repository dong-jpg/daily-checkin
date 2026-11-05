# LinuxDo Reader Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver a runnable Windows-local diagnostic and finite reading assistant with evidence-aware checkpoints and bounded, restriction-preserving recovery.

**Architecture:** A single asynchronous coordinator owns a browser driver and a transactional SQLite store. Pure adapter/evidence functions parse only supported Discourse contracts. FastAPI serves a Chinese local dashboard and explicit protected control actions; tests substitute a browser at that boundary and use local fixture pages for real-browser checks.

**Tech Stack:** Python 3.11+, Playwright, FastAPI, Uvicorn, SQLite, pytest, pytest-asyncio, httpx, Ruff. Plain HTML/CSS/JavaScript without a frontend build or remote assets.

## Global Constraints

- Work only in `D:\gitcode\linuxdo-reader`; do not modify `D:\gitcode\daily-checkin`.
- Default private runtime directory: `%LOCALAPPDATA%\LinuxDoReader`.
- Dashboard: `http://127.0.0.1:8771`; fail clearly if the port is occupied.
- Startup: local status only; no browser launch, website request, or automatic resume.
- One account, one worker, one dedicated profile; no everyday-browser attachment or cookie import.
- Run deadline: 20 minutes elapsed including waits/recovery. Rest: 10 minutes active then 5 minutes. Daily budget: 60 minutes active in Asia/Shanghai. All are configurable explicit budgets, not proven site-safe thresholds.
- Settling deadline: at most 30 seconds and within the run deadline. At most one automatic restart per persisted run, only for confirmed owned-process exit.
- Summary reconciliation: explicit start/end/refresh, no more than once per 60 seconds, never during passive diagnostics.
- Never synthesize/replay timing requests, mutate read markers, fake visibility, rotate identity, solve challenges, auto-like, or post content.
- Separate DOM observations, successful timing responses, and timestamped account-level summary changes. Unknown is not zero or success.
- Known restrictions gate every application-generated site access, including login launch, diagnostic navigation, new run, and resume. Cooldowns survive restart.
- All implementation tests are offline, with temporary runtime directories; no real account or live Linux.do access.
- All source edits use ASCII unless Chinese user-facing UI/documentation justifies UTF-8. Tests and core code should stay ASCII where practical.

## Execution and File Ownership

This is a fresh, clean repository on `codex/initial-design`, already separate from the user's other project. Implement in that approved directory; no additional worktree or user-owned chat is needed. Only the assigned worker changes its task files. Independent evidence and UI work can overlap other tasks once the public contracts below are fixed. The controller alone updates this plan and the progress ledger. Each implementation task records RED/GREEN output in `.superpowers/sdd/task-N-report.md`, commits only its named files, and receives a read-only spec/quality review.

Files by responsibility:

- `config.py`, `models.py`: constants, runtime paths, immutable records and run options.
- `storage.py`, `locking.py`: SQLite evidence/checkpoints/restrictions and profile process lock.
- `adapter.py`, `evidence.py`: pure supported-contract parsing and allowlisted event classification.
- `browser.py`, `page_probe.js`: owned Edge/Chrome process and passive Playwright observation.
- `coordinator.py`: single async control flow, cancellation, budgets, rest, recovery.
- `web.py`, `cli.py`, `__main__.py`: local app lifecycle, protected controls, CLI entry.
- `static/index.html`, `static/styles.css`, `static/app.js`: dashboard.
- `tests/`: pure, store, coordinator, ASGI, and local-browser contract tests.
- `README.md`, `scripts/start.ps1`: setup, use, safety/validation boundaries and foreground launcher.

## Shared Public Contracts

All package imports use `linuxdo_reader` under `src/`. Public records are dataclasses unless otherwise stated. Implementers may add private helpers, not silently rename these interfaces.

```python
ORIGIN = "https://linux.do"

@dataclass(frozen=True)
class Identity:
    user_id: int
    username: str
    origin: str = ORIGIN

@dataclass(frozen=True, order=True)
class PostKey:
    topic_id: int
    post_number: int

@dataclass(frozen=True)
class Topic:
    topic_id: int
    category_id: int
    posts_count: int

@dataclass(frozen=True)
class RunOptions:
    max_run_seconds: int = 1200
    rest_after_seconds: int = 600
    rest_seconds: int = 300
    daily_budget_seconds: int = 3600
    max_posts: int | None = None
    source: str = "latest"
    category_ids: tuple[int, ...] = ()
    dwell_seconds: float = 3.0
    def validate(self) -> None: ...

@dataclass(frozen=True)
class Evidence:
    kind: str
    at: float
    topic_id: int | None = None
    post_numbers: tuple[int, ...] = ()
    status: int | None = None
    reason: str | None = None
    wait_seconds: float | None = None
    visibility: str | None = None
    duration_ms: float | None = None

@dataclass(frozen=True)
class PageSnapshot:
    topic_id: int | None
    visible_posts: tuple[int, ...]
    unread_posts: tuple[int, ...]
    marker_supported: bool
    at_bottom: bool
    stream_complete: bool
    visibility: str
    identity: Identity | None

class ReaderError(Exception):
    # code is an allowlisted, non-secret UI reason; never expose raw exception text.
    code: str
```

Evidence kinds: `observed`, `acknowledged`, `uncertain`, `restriction`, `visibility`, `network_error`. Reasons are bounded codes, not arbitrary text. Validation rejects booleans masquerading as integers, non-finite durations, negative IDs, malformed sources, or unreasonable payload sizes. Summary records are allowlisted dictionaries with `user_id`, `origin`, `fetched_at`, `metrics` (only `posts_read_count`, `topics_entered`, `time_read`) and `window="lifetime"`; invalid metrics remain absent.

### Task 1: Durable Models, Evidence Storage, and Profile Exclusion

**Files:** create `pyproject.toml`, `.gitignore`, `src/linuxdo_reader/__init__.py`, `config.py`, `models.py`, `storage.py`, `locking.py`, `tests/test_models.py`, `tests/test_storage.py`, `tests/test_locking.py`.

**Interfaces produced:**

```python
Store(path: Path)
Store.close() -> None
Store.bind_identity(identity: Identity) -> None  # mismatch raises ReaderError
Store.identity() -> Identity | None
Store.create_run(mode: str, options: RunOptions, now: float) -> dict
Store.run(run_id: str) -> dict
Store.latest_run() -> dict | None
Store.update_run(run_id: str, **changes) -> None
Store.interrupt_unfinished(now: float) -> None
Store.set_queue(run_id: str, topics: list[Topic]) -> None
Store.queue(run_id: str) -> list[dict]
Store.checkpoint(run_id: str, topic_id: int, next_post: int, state: str) -> None
Store.record(run_id: str, identity: Identity, event: Evidence) -> None
Store.post_sets(run_id: str, topic_id: int | None = None) -> dict[str, list[PostKey]]
Store.restrict(reason: str, now: float, wait_seconds: float | None = None) -> None
Store.restriction(now: float) -> dict | None
Store.clear_restriction(now: float, *, explicit: bool) -> None
Store.consume_restart(run_id: str) -> bool
Store.add_active(seconds: float, now: float) -> None
Store.active_today(now: float) -> float
Store.save_summary(summary: dict) -> None
Store.summaries() -> list[dict]  # last two valid snapshots
Store.export_events() -> list[dict]  # no identity or raw payloads
ProfileLock(path: Path).acquire() / release()  # also context manager
default_data_dir() -> Path
```

Run dictionaries have `id`, `mode`, `state`, `reason`, `started_at`, `deadline`, `active_seconds`, `restart_count`, and serialized `options`. Initial state is `diagnosing` or `reading`; store calls alone never launch anything. `update_run` accepts only `state`, `reason`, and `active_seconds`. Queue records carry `topic_id`, `category_id`, `posts_count`, `next_post`, `state`.

- [ ] Write regression tests, including exact acknowledged sets, mismatch rejection, interrupted runs, and a persisted restart allowance:

```python
def test_acknowledgements_preserve_gaps(tmp_path):
    store = Store(tmp_path / "reader.sqlite3")
    user = Identity(7, "reader")
    store.bind_identity(user)
    run = store.create_run("reading", RunOptions(), 1000)
    store.record(run["id"], user, Evidence("acknowledged", 1001, 42, (1, 3)))
    assert store.post_sets(run["id"])["acknowledged"] == [PostKey(42, 1), PostKey(42, 3)]
    assert store.consume_restart(run["id"]) is True
    assert store.consume_restart(run["id"]) is False
    store.close()
    assert Store(tmp_path / "reader.sqlite3").consume_restart(run["id"]) is False
```

- [ ] Run `.venv\Scripts\python -m pytest tests/test_models.py tests/test_storage.py tests/test_locking.py -q` and record the expected missing-implementation failure.
- [ ] Implement the public records and storage with SQLite transactions and a thread lock. Scope post uniqueness by origin/user/run/topic/post. Persist a wall-clock high-water mark; backwards time must block restriction clearance and must not reset daily usage. Store an indefinite restriction when the server supplies no wait. Explicit clearance refuses a not-yet-expired wait or clock rollback; unknown-wait clearance records explicit user intent, not proof of acceptance.
- [ ] Enforce a 14-day/10,000-event retention cap and allowlisted export fields; never accept arbitrary event dictionaries. Reject unknown run-update keys. Account changes do not remove restrictions. Use `msvcrt` on Windows and `fcntl` on POSIX for a held descriptor lock; never delete a lock file while another process could use its inode.
- [ ] Add package dependencies and `linuxdo-reader = linuxdo_reader.cli:main`, pytest `asyncio_mode=auto`, local source path, and Ruff E/F checks. Ignore virtualenv, caches, `.superpowers`, build outputs and runtime secrets/databases.
- [ ] Run focused tests and Ruff; self-review and commit only task files with `feat: add durable reader state and scoped profile lock`.

### Task 2: Conservative Discourse Parsing and Passive Evidence

**Files:** create `src/linuxdo_reader/adapter.py`, `evidence.py`, `tests/test_adapter.py`, `tests/test_evidence.py`.

**Consumes:** shared models. **Produces:**

```python
parse_identity(payload: object) -> Identity
parse_topics(payload: object, category_ids: tuple[int, ...] = ()) -> list[Topic]
parse_topic(payload: object) -> dict  # topic_id, post_numbers, stream_ids, stream_complete
parse_summary(payload: object, identity: Identity, now: float) -> dict
summary_delta(before: dict | None, after: dict | None) -> dict | None
parse_timing_request(url: str, method: str, body: str | None) -> tuple[int, tuple[int, ...]] | None
classify_response(url: str, status: int, headers: dict, body: str,
                  now: float, request: tuple[int, tuple[int, ...]] | None = None,
                  duration_ms: float | None = None) -> Evidence | None
```

- [ ] Write full fixture-shaped tests for session identity, topic lists, topic stream gaps, summary validation, query leakage, hostile origins, duplicates, and an unexpected 200 HTML response:

```python
def test_html_success_is_not_read_acknowledgement():
    event = classify_response("https://linux.do/topics/timings", 200,
                              {"content-type": "text/html"}, "<html>login</html>",
                              1000, (42, (1, 3)))
    assert event.kind == "uncertain"
    assert event.post_numbers == ()
```

- [ ] Run `.venv\Scripts\python -m pytest tests/test_adapter.py tests/test_evidence.py -q`, recording the missing implementation failure.
- [ ] Parse only exact same-origin HTTPS endpoints without credentials, unexpected ports, or fragments. Timing form fields are `topic_id`, `topic_time`, `timings[<positive post number>]`; reject invalid/duplicate topic IDs, non-finite/negative timing values and excessive body/key counts. No request-generation function is permitted.
- [ ] Acknowledgement requires a recognized timing request plus the verified upstream success contract: HTTP 200 with an empty body (`render body: nil`), no redirect, and no contradictory challenge/content metadata. Do not require a JSON success object; a nonempty HTML/JSON body is uncertain until a separate contract is verified. Success means only that the request completed, never a credited count. 401/403/challenge/429/read-only/5xx get distinct bounded reasons. Validate `Retry-After` seconds/date and `extras.wait_seconds`, choosing the longest valid wait. An unknown response is uncertain, not a silent success.
- [ ] Topic stream completeness requires the returned stream ID set and loaded post IDs to agree; use actual post-number sets, never `range(highest_post_number)`. Preserve deleted/filter gaps conservatively. Parse summary only with an explicit matching bound identity supplied by caller and positive finite supported metrics. Summary delta requires same origin, user, metric window, nondecreasing timestamps/values; return account deltas without per-run attribution.
- [ ] Run focused tests and Ruff; commit `feat: parse conservative Discourse reading evidence`.

### Task 3: Owned Browser and Local Fixture Integration

**Files:** create `src/linuxdo_reader/browser.py`, `page_probe.js`, `tests/test_browser.py`, `tests/test_browser_local.py`, `tests/fixtures/discourse.html`.

**Consumes:** model records and Task 2 functions. **Produces:**

```python
BrowserDriver(profile_dir: Path, channel: str = "msedge")
BrowserDriver.set_sink(sink) -> None  # sink: async callable(Evidence)
BrowserDriver.is_open -> bool
async BrowserDriver.open_login() -> None
async BrowserDriver.identity() -> Identity
async BrowserDriver.topics(options: RunOptions) -> list[Topic]
async BrowserDriver.open_topic(topic_id: int, post_number: int = 1) -> None
async BrowserDriver.snapshot() -> PageSnapshot
async BrowserDriver.scroll() -> None
async BrowserDriver.blank() -> None
async BrowserDriver.close() -> None
async BrowserDriver.summary(identity: Identity, now: float) -> dict
BrowserDriver.process_exited() -> bool
async BrowserDriver.restart() -> None
async BrowserDriver.diagnostic_action(action: str) -> None  # refresh/new_tab/restart
```

- [ ] Write ownership, lazy-start, URL allowlist, empty/mutated DOM, unsupported marker, redacted callback, and process-status tests before implementation. Check `process_exited()` is false for a mere disconnected transport and deliberate close.
- [ ] Run `.venv\Scripts\python -m pytest tests/test_browser.py -q` and record RED.
- [ ] Launch only an application-owned process with a dedicated profile and loopback ephemeral debugging port, then connect Playwright over CDP. Prefer installed Edge or explicitly selected Chrome. Retain the actual `Popen` handle so OS exit is positively observed. Do not attach to an existing profile/browser or read default-profile secrets. Detect stale/orphan profile endpoints and report manual cleanup instead of attaching. No stealth switches. The requested login/reader browser is visible; helper subprocesses must not create console windows.
- [ ] Use supported same-origin read-only requests for explicit identity/list/summary actions. Capture timing request metadata and response classification passively without persisting body/headers. Handle each outstanding async callback and shutdown cleanly; pending callbacks have bounds and do not propagate arbitrary exception messages. Browser navigation is numeric topic-path construction, not arbitrary user URLs.
- [ ] Load `page_probe.js` only for read-only DOM observations: viewport intersections, numeric topic/post attributes, marker capability, end-of-stream indicators, visible state and preloaded current user. Use `.post-stream > .topic-post[data-post-number]` and its direct `article.onscreen-post[data-topic-id]`, with nested `.topic-meta-data .post-infos .read-state` (`.read` means client model read). Ignore cloaked placeholders and nested reply indicators. Upstream `script#data-preloaded[type="application/json"]` contains an outer JSON object with string-encoded `currentUser`; parse twice without consuming application preload state. Treat preload identity as document-boot identity, not a fresh session verification. Never mutate website models/visibility/markers. If identity or complete-stream metadata cannot be established, report uncertainty rather than guessing.
- [ ] Expose one finite viewport-sized scroll step with no synthetic interaction intended to defeat tracking. `blank()` removes the managed website document within five seconds or reports failure. Close only the owned browser and retain uncertainty on connection loss.
- [ ] Run a headless local fixture smoke test using an explicitly injected local test origin and temporary profile (production CLI cannot change the origin). Assert the fixture's ordinary timing response becomes evidence and HTML/403 do not. If installed browser cannot run this check, document the exact blocker rather than claim it passed.
- [ ] Run focused tests and commit `feat: own a dedicated browser and observe reading traffic`.

### Task 4: Coordinator, Finite Reading, and Recovery

**Files:** create `src/linuxdo_reader/coordinator.py`, `tests/test_coordinator.py`, `tests/fakes.py`.

**Consumes:** Store, BrowserDriver protocol and shared models. **Produces:**

```python
Coordinator(store: Store, browser, *, clock=time.time, monotonic=time.monotonic)
Coordinator.status() -> dict
async Coordinator.command(action: str, payload: dict | None = None) -> dict
async Coordinator.shutdown() -> None
async Coordinator.on_evidence(event: Evidence) -> None
```

Commands: `login`, `bind`, `diagnose`, `start`, `pause`, `resume`, `stop`, `close`, `refresh_summary`, `recheck`, `diagnostic_refresh`, `diagnostic_new_tab`, `diagnostic_restart`. `start` payload is `{ "options": { ...RunOptions fields... } }`. Diagnostic run is at most 1200 seconds and never scrolls, navigates automatically, polls summaries, or recovers. Explicit bind verifies the browser identity; it does not switch a bound account. Recheck is explicit clearance/identity verification only after the restriction gate permits it.

Status includes `identity`, `run`, `restriction`, `counts` (`observed`, `acknowledged`, `uncertain`), `summary`, `account_delta`, `browser_open`, `adapter_validated` (false until actual contract checks), `active_today`, `events` (bounded last 50 exported events). Additive fields are allowed. Unknown values remain null.

- [ ] Add asynchronous tests with controllable clocks and a fake boundary driver. Test cancellation during dwell/rest/open, deadline preservation, exact sets, successful responses without account increments, 429 gate on every launch/navigation, and a restart attempt that is durably consumed before launch:

```python
async def test_dashboard_status_does_not_open_browser(tmp_path):
    browser = FakeBrowser()
    coordinator = Coordinator(Store(tmp_path / "reader.sqlite3"), browser)
    assert coordinator.status()["browser_open"] is False
    assert browser.calls == []
    await coordinator.shutdown()
```

- [ ] Run `.venv\Scripts\python -m pytest tests/test_coordinator.py -q` and record RED.
- [ ] Implement a single coordinator lock for commands, a cancellable worker generation and a separately protected stop path that cannot wait behind an unbounded start. All potentially blocking browser operations have finite timeouts. Every browser action rechecks run generation, deadline, restriction, identity/capability where applicable, and budget. Application startup marks persisted in-progress runs interrupted without launching.
- [ ] Read a bounded queue (at most 100 entries), persist it, observe then scroll after dwell, and settle at bottom for at most 30 seconds. Use exact observed/acknowledged sets and unread observations. Previously read content without new credit is not a failure. Unresolved new unread observations time out to uncertain/pause; do not spin forever or infer completion from missing markers. Keep per-topic checkpoints partial unless all evidence needed for local completion is available.
- [ ] Measure active time with monotonic time and durably charge it while reading, not rest/diagnostics. Include all waiting/recovery in run elapsed deadline. Pause/stop/rest detach the active website document via `blank`; stop failure reports needs-manual-close and never recovery. Rest never triggers a watchdog.
- [ ] Identity loss, 403/challenge, 429, network/5xx and unsupported adapter states halt automated reading. Persist restrictions before cleanup. Only a confirmed owned-process exit can use one pre-consumed restart, with same profile, remaining deadline, and identity checks. A new app process does not resume automatically. Callback generation fencing prevents obsolete acknowledgements from corrupting a newer run.
- [ ] Summary calls respect the 60-second shared interval and restriction gate; never query on GET/status or passive diagnosis. Upstream caches summary JSON for one hour; missing immediate growth does not imply failure. Do not let final-summary failures turn an otherwise cancelled run into new automation. Manual diagnostic controls are gated, require no active reading task, and never resume reading implicitly.
- [ ] Run focused tests and commit `feat: coordinate bounded reading and interruption-safe recovery`.

### Task 5: Protected Local Interface and Chinese Dashboard

**Files:** create `src/linuxdo_reader/web.py`, `cli.py`, `__main__.py`, `static/index.html`, `static/styles.css`, `static/app.js`, `tests/test_web.py`, `tests/test_cli.py`, `tests/test_assets.py`, `scripts/start.ps1`.

**Consumes:** Coordinator public contract. **Produces:** `create_app(coordinator, *, host="127.0.0.1", port=8771) -> FastAPI`, CLI `main(argv=None) -> int` with `serve` and `status`, optional `--data-dir`, `--port`, `--browser {msedge,chrome}`. Runtime/profile lock is held for server lifespan, and released after browser/coordinator cleanup. Missing browser is a user-action error, not a startup failure.

- [ ] Write ASGI tests first for read-only GET, authenticated same-origin POST, hostile Host/Origin, missing token, JSON/action validation and safe error output:

```python
def test_status_is_local_only(client, fake_coordinator):
    response = client.get("/api/status")
    assert response.status_code == 200
    assert fake_coordinator.commands == []
    assert client.post("/api/control", json={"action": "login"}).status_code == 403
```

- [ ] Run `.venv\Scripts\python -m pytest tests/test_web.py tests/test_cli.py tests/test_assets.py -q` and record RED.
- [ ] Serve static assets and GET `/api/status`, `/api/bootstrap` (random process-scoped token), `/api/export` (redacted local evidence JSON). POST `/api/control` requires exact allowed Host/Origin, `application/json`, and constant-time `X-Reader-Token` verification. Reject cross-origin and unexpected `Sec-Fetch-Site`. No CORS permission, remote binding, arbitrary paths, credential/exception leakage, or request bodies in logs.
- [ ] Build a warm neutral/ink-and-teal dashboard with purposeful serif Chinese headings and a quiet grid backdrop, not a generic purple admin template. No remote fonts/assets or icon library. Show an obvious offline/unvalidated badge, separated evidence metrics, bounded controls/settings, run/deadline/rest state, and timestamped diagnostic entries. Use textContent for server strings, keyboard-accessible buttons, visible focus, responsive layout, restrained reveal animation and reduced-motion support. Confirmation precedes starting reading or reopening/restarting a browser. No action on page load except local status/bootstrap fetches. Explicit diagnostic controls stay separate from reading.
- [ ] Implement CLI serve with loopback binding, port conflict message and no automatic browser/window launch; CLI status reads local state only. Foreground PowerShell launcher resolves its own project directory and calls the project virtualenv; no scheduled task or background daemon installation.
- [ ] Run focused tests, JavaScript syntax check with `node --check`, and commit `feat: add protected local dashboard and Windows entrypoints`.

### Task 6: End-to-End Offline Verification and Delivery

**Files:** create `README.md`, `tests/test_end_to_end.py`, `docs/validation.md`; modify packaging and any task file only for verified integration defects with regression tests.

- [ ] Write an offline end-to-end test that drives API commands through the real coordinator/store and fake browser: bind, diagnostic event, stop, reading, 429, restart application, verify no browser launch and preserved cooldown. Assert exported diagnostic fixture secrets never appear.
- [ ] Run the new test RED, implement only the needed integration corrections, then run it GREEN.
- [ ] Document installation in the local virtualenv, launch command, manual login/diagnosis procedure, evidence meanings, backup/privacy boundaries, and the absence of live-site verification. Label browser compatibility/150-reply recovery as not yet verified, not fixed.
- [ ] Run the full test suite, Ruff, JS syntax, build a wheel/sdist, install wheel into a temporary verification environment and confirm packaged static/probe assets and `--help`. Run a local UI smoke at desktop/mobile sizes when browser tools permit; no live website navigation.
- [ ] Generate a whole-branch review package, request independent review, resolve Important/Critical findings with regression tests, re-review, then rerun affected and full checks.
- [ ] Update this checklist and the progress ledger with exact results and residual real-site acceptance boundaries. Commit delivery documentation and verified integration changes; no push or pull request is requested.
