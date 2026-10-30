# Daily Checkin Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** Deliver a runnable local-only daily check-in app covering 17 built-in
sites and safe import of the user's healthy backup sites, with reliable receipts.

**Architecture:** A synchronous Playwright transport implements the normal
browser session. Pure site adapters and solver clients sit behind explicit
interfaces. A SQLite-backed runner is exposed through CLI and a protected local
FastAPI dashboard; Windows scheduling invokes the same runner.

**Tech Stack:** Python >=3.11, Playwright >=1.51,<2, FastAPI >=0.115,<1,
Uvicorn >=0.30,<1, HTTPX >=0.27,<1, pytest >=8,<10, standard-library SQLite.

## Global Constraints

- One local user, one explicitly bound account per site, daily check-in only.
- No keepalive, registration, account farming, API distribution, model/key management, recharge, redeem codes, balance aggregation, or remote telemetry.
- Never modify D:/gitcode/codex_keepalive_v3.74.0 or the user's source attachments.
- Never log/export account tokens, cookies, passwords, full OAuth URLs, or solver keys.
- Import only health.status == "healthy" and disabled != true; preserve automaticExecutionEnabled=false.
- Persist pending before mutation; ambiguous post results are reconciled without automatic replay.
- One cross-process lock covers scheduled runs, manual runs, and browser login.
- Solver calls and real account mutations are disabled during development and tests.
- Runtime state stays outside Git; HTTP binds 127.0.0.1 and mutations require CSRF/Origin checks.
- Every feature is developed test-first; no authenticated live-site success claims without evidence.

## Shared Contract

`docs/contracts.md` is the fixed cross-task interface. Workers own disjoint files.
Read it before implementation and ask the controller before changing its names.
Task 1 lands before parallel tasks 2, 3, and 5. Task 4 is developed against fakes
while those workers run, then integrated. Only the controller makes Git commits.

### Task 1: Contracts, private storage, site catalog and safe import

**Files:** src/daily_checkin/{models,config,catalog,storage,locking}.py,
src/daily_checkin/__init__.py, pyproject.toml, tests/test_{config,storage,locking}.py.
**Produces:** dataclasses and Store described in docs/contracts.md.

- [x] Write the behavioral tests, including secret exclusion and durable pending:

```python
def test_backup_drops_secrets_and_disabled():
    rows = import_backup({"accounts": {"accounts": [
        {"site_url": "https://example.com/", "health": {"status": "healthy"},
         "disabled": False, "account_info": {"id": 7, "access_token": "SECRET"}}
    ]}})
    assert rows.sites[0].expected_uid == "7"
    assert "SECRET" not in repr(rows)
```

- [x] Run `python -m pytest tests/test_config.py tests/test_storage.py tests/test_locking.py -q`; observe missing behavior fail.
- [x] Implement the contracts with strict HTTPS origin/path validation, stable IDs,
  schema allowlisting, provider precedence, SQLite atomic claims and OS file locks.
- [x] Run those tests and check all assertions pass; inspect generated fixture for secrets.
- [x] Commit only source, sanitized catalog, docs and tests; never the original backup.

### Task 2: Dedicated browser and safe interactive login

**Files:** src/daily_checkin/browser.py, tests/test_browser.py.
**Consumes:** SiteConfig, HttpResponse, Identity, CheckinError and ProcessLock.
**Produces:** BrowserFactory, BrowserTransport, manual login result per contracts.

- [x] Test scoped requests and unsupported cross-origin routes first:

```python
def test_reject_absolute_request_path():
    with pytest.raises(ValueError):
        validate_request_path("https://other.example/steal")
```

- [x] Run `python -m pytest tests/test_browser.py -q` and record RED.
- [x] Implement tool-owned launch_persistent_context, same-origin fetch with
  redirect rejection, known auth-header extraction, no raw logging, human login,
  challenge metadata detection and explicit allowed fresh-login behavior.
- [x] Test origin mismatch, non-JSON errors, timeout, profile cleanup, login UID
  mismatch, provider-button scoping, and mocked browser lifecycle.
- [x] Run covering tests and produce a report at .superpowers/sdd/browser-report.md.

### Task 3: Site adapters and bounded solver protocols

**Files:** src/daily_checkin/adapters.py, src/daily_checkin/solvers.py,
tests/test_adapters.py, tests/test_solvers.py.
**Consumes:** shared dataclasses and Transport protocol.
**Produces:** SiteAdapter and SolverService per contracts.

- [x] Write response-contract tests before implementation:

```python
def test_html_success_is_not_a_receipt():
    response = HttpResponse(200, "<p>success</p>", "text/html")
    result = adapter.interpret_submit(response, "2026-10-30")
    assert result.state == "uncertain"
```

- [x] Run `python -m pytest tests/test_adapters.py tests/test_solvers.py -q` and record RED.
- [x] Implement explicit New API, AnyRouter, welfare, Sub2API and AgentRouter
  parsing, identity checks, dated evidence, no generic success/balance fallback.
- [x] Implement SolverQ/Pigeon through injected HTTP clients, deadline/polling,
  service-specific error parsing, secret-safe exceptions, daily durable budget,
  and explicit optional clearance capability guards. Never call real providers.
- [x] Test error/disabled schemas, booleans vs integers, wrong date/UID, busy/429,
  missing tokens, invalid keys, single-use result semantics, URL/header handling.
- [x] Run covering tests and write .superpowers/sdd/adapters-report.md.

### Task 4: Durable runner, API and CLI integration

**Files:** src/daily_checkin/{runner,web,cli,__main__}.py,
tests/test_runner.py, tests/test_web.py, tests/test_cli.py.
**Consumes:** contracts and implementations from Tasks 1-3.
**Produces:** CLI init/import/list/run/login/serve; HTTP contract in docs/contracts.md.

- [x] Write crash/restart and identity admission tests before implementation:

```python
def test_restart_never_replays_unknown_submission(runner, store, fake_site):
    store.begin_attempt(fake_site.id, "7", "2026-10-30", 1000)
    result = runner.run_site(fake_site.id, execute=True)
    assert result.state == "uncertain"
    assert runner.transport_factory.mutations == []
```

- [x] Run `python -m pytest tests/test_runner.py tests/test_web.py tests/test_cli.py -q` and record RED.
- [x] Implement identity + status before admission; durable pending; reconcile;
  finite pre-submit retries; per-site results; dry-run default; global lock.
- [x] Expose a single background worker per UI process and protect all mutating
  routes with CSRF plus origin/host checks. Configuration changes invalidate admission.
- [x] Implement CLI safe import (metadata only), binding through manual login,
  explicit --execute, deterministic nonzero failure/busy exits, and local serve.
- [x] Run tests, wire real BrowserFactory and SolverService, rerun all suites.

### Task 5: Focused Chinese UI, Windows launch/scheduling and documentation

**Files:** src/daily_checkin/static/{index.html,app.js,styles.css},
scripts/{start,install-task,uninstall-task}.ps1, README.md, .env.example,
tests/test_assets.py.
**Consumes:** HTTP API in docs/contracts.md; no backend files owned by this task.

- [x] Write asset/entrypoint tests first, then run `python -m pytest tests/test_assets.py -q`.
- [x] Build a clear, responsive off-white/teal dashboard, purposeful serif Chinese
  headings, compact site list, search/filter, explicit check-in confirmation,
  safe textContent rendering, pending/unknown states, and actionable login controls.
- [x] Use local assets only. No telemetry, CDN, hard-coded tokens or fictitious results.
- [x] Provide hidden Windows launcher and optional task registration using the
  current interactive user, daily + logon trigger and StartWhenAvailable. Do not
  register/run a task during development. Removal targets only this named task.
- [x] Document install, init/import, login, status vs execute, solver env opt-in,
  schedule, shutdown, server limitations, privacy, native reward units and unverified sites.
- [x] Run asset tests and JS syntax check; report .superpowers/sdd/ui-report.md.

### Task 6: Review, browser smoke and delivery

**Files:** tests/test_browser.py (real loopback coverage), tests/ui_fixture_server.py, docs/verification.md, relevant fixes only.

- [x] Run `python -m pytest -q` and `python -m compileall -q src`.
- [x] Start an isolated localhost fixture and verify real Chromium lifecycle,
  session persistence, guarded identity read and one successful mock check-in.
- [x] Start the real local dashboard against test metadata, inspect desktop/mobile
  rendering and verify search, read-only status, run confirmation and results.
- [x] Generate task/final review packages; address security/reliability findings
  with regression tests and re-review. Review has no access to private attachments.
- [x] Import the approved user's metadata to private local state only; confirm 33
  unique origins, no source tokens in repository, no scheduled task created.
- [x] Record test evidence and remaining real-site acceptance steps. Commit code,
  deliver project path and launch instructions, and distinguish ready software
  from not-yet-validated authenticated site integrations.
