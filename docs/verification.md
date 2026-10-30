# Verification Record - 2026-10-30

This record describes local software verification, not successful check-ins on
the user's real accounts. Code reviewed at commit `03e79ab`.

## Environment

- Windows, Python 3.11.3, tool-owned virtual environment.
- Dependency versions are recorded in `requirements-dev.lock`.
- Playwright's bundled Chromium is available; production contexts explicitly
  enable the Chromium sandbox. No default Chrome/Edge profile is read or copied.

## Final Checks

| Check | Evidence |
| --- | --- |
| Full automated regression | `python -m pytest -q --durations=3`: 644 passed, 2 skipped, 1 warning |
| Python lint | `python -m ruff check src tests`: passed |
| Python compilation | `python -m compileall -q src`: passed |
| JavaScript syntax | `node --check src/daily_checkin/static/app.js`: passed |
| Full implementation whitespace | `git diff --check d070514 HEAD`: passed |
| Windows launch/scheduling scripts | Parser checks and isolated process/settings substitutes passed; no task registered |
| Independent component reviews | Foundation, browser, adapters/solvers, runner, and UI/entrypoints passed their final review gates |
| Final integration review | Both reported integration defects fixed and re-reviewed; final review gate passed |

The skipped cases require Windows symlink privileges and an actual POSIX
permissions environment respectively. Junction/hardlink and native Windows ACL
checks did run. The warning is Starlette's deprecation notice about HTTPX in its
test client; production solver requests do not use Starlette's test client.

## Behavior Covered

- Healthy/active backup filtering, origin merging, disabled-automation retention,
  credential exclusion, fixed account identity and public-origin/path validation.
- Durable pre-submit pending records, no replay after ambiguous responses,
  read-only reconciliation after mutation limits, cross-day HTTP cooldowns and
  legacy cooldown migration. Confirmed receipts survive browser cleanup errors.
- Global process exclusion, configuration-version checks, site-day admission,
  strict response schemas, native reward units, and partial per-site progress.
- Real Chromium loopback tests for cookie/JWT context behavior, nonce admission,
  popup initial-request blocking, redirect boundaries, and request cancellation.
- Same-page OAuth receipts, delayed SPA controls, bounded human-verification
  handling, delayed identity readiness, and safe cleanup. No real OAuth login.
- Solver task/result protocols, shared atomic budgets, response-relative and
  long Retry-After handling, midnight boundaries, streaming size limits, total
  operation deadlines, cancellation and bounded cleanup. No real solver calls.
- HTTP Host/Origin/CSRF protection, inert initial page loading, escaped metadata,
  explicit execution confirmation and transient run-warning presentation.

## Visual and Runtime Checks

The dashboard was inspected through the in-app browser against an isolated
five-site fixture. Search, read-only status, cancellation of the confirmation
dialog, simulated execution and the disabled repeat-submission state were
checked. The test fixture process was stopped afterward.

Desktop layout was compacted after measuring the first row below the fold;
its bottom moved from about 904 px to 701 px in a 720 px viewport. At a 390 px
mobile viewport, DOM measurements showed no horizontal overflow and no form
controls outside the viewport. The temporary viewport override was reset.

The real local dashboard was started with `pythonw.exe`, then reloaded after the
last code fix. Its read-only page reported 33 sites, connected state and no
active job. This also verifies the no-console Uvicorn startup fix.

## User Data Preparation

The supplied backup contains 29 records. Twenty-two are both healthy and not
disabled; six unhealthy/unknown records and one disabled record were excluded
from backup import. Six eligible origins overlap the 17 built-ins, producing
33 configured origins. The original 17-provider scope remains intact.

Only allowed metadata and 22 expected-UID bindings were imported into the private
local data directory. Three imported automation-off choices were retained, so
30 sites participate when an execution is explicitly requested. No source
access tokens, cookies, passwords, balances or notes were copied. No repository
fixture contains the user's actual bindings.

At delivery verification, the real data store has zero check-in receipts, zero
solver-enabled sites, and no real browser profile yet. The Windows scheduled
task installer was not executed. The dashboard itself is local and idle; it
does not keep accounts alive or start check-ins automatically.

## Acceptance Still Required

- The user must first log in through the dedicated browser, then validate the
  chosen account and date behavior on actual sites. Imported health is not proof
  of a working browser session, supported response schema, or available check-in.
- Site-specific reset rules, rewards, current OAuth pages, challenge acceptance
  and actual solver deployments have not been authenticated against real sites.
- Popup-only OAuth, unsupported CAPTCHA kinds, device/IP restrictions and future
  site changes can require additional adaptation. No universal solver claim.
- Ordinary expired sessions can require interactive re-login. This release does
  not transfer the everyday browser's cookies or install an OAuth relay extension.
- Automatic `cf_clearance` migration, reCAPTCHA integrations and a server-side
  remote-desktop deployment are outside this release. Turnstile clients are opt-in.
- Real Windows schedule triggers and Linux server operation remain untested.
  Install a daily task only after validating the desired sites and login sessions.
