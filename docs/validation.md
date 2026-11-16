# Validation Record

## Cloud Adaptation — 2026-11-16

Implemented on `codex/cloud-opportunistic`: Linux browser discovery and explicit executable/headless
configuration; dedicated-profile reclamation after a proven process exit; bounded, opt-in `run-once`
with durable trigger IDs; the optional Linux boot/resume-gap observer with its own singleton lock;
SIGINT/SIGTERM cleanup; XDG defaults; and a packaged systemd deployment example.

Regression fixes include closing the owned browser even when persistence fails during coordinator
shutdown, marking abandoned active runs interrupted before preflight skips, keeping a monotonic
deadline bounded across wall-clock rollback/resume, and reporting completed observer runs when
shutdown occurs before the next poll. The automated entrypoint disables browser recovery and retains
the existing identity, daily-budget and restriction gates.

### Validation performed

- Windows / Python 3.11.3: full suite **533 passed, 4 skipped in 57.54s**, including six real headless
  Edge localhost cases. The four skips require symlink privileges unavailable to that Windows user.
- Linux / Ubuntu 22.04.5 on WSL2, Python 3.11.18: the non-browser suite initially returned **530 passed,
  1 failed in 43.59s**. The only failure was an older Windows-default-directory assertion without a
  platform fixture; it now explicitly selects Windows. The affected model-test module then passed
  **36/36 in 0.23s**. Linux browser integration separately passed **6/6 in 10.80s**, with no skips.
  Together these runs cover all **537 distinct cases** after the correction; this is not a claim of
  a second complete Linux-suite invocation. The corrected model module also passed 36/36 on Windows.
- Linux used Playwright 1.65.2, Chromium 159.0.8154.6 (v1255), pytest 9.2.0 and pytest-asyncio 1.5.0,
  installed within the declared dependency bounds. This Linux check used resolved compatible
  versions, not a frozen recreation of `uv.lock`.
- The Linux browser ran as UID 1000 without `--no-sandbox`. Missing NSS/NSPR runtime packages were
  downloaded and extracted into the temporary validation directory; `LD_LIBRARY_PATH` applied only
  to validation processes. System packages and system Python were not modified. Browser tests used
  temporary profiles and localhost fixtures, and no browser process remained afterward.
- `ruff check .` passed on Windows and Linux. Both JavaScript syntax checks passed. Windows
  `uv lock --check --offline` and `git diff --check` passed.
- CLI tests exercise the actual SIGINT/SIGTERM cancellation boundary in subprocesses, result JSON,
  explicit opt-in, persisted duplicate-trigger skips, reading bounds and browser parameter delivery.
  Packaging tests build both distributions from a clean copy and require the deployment template
  in the source archive. Final wheel and source artifacts were also built with
  `python -m build --no-isolation` after updating the deployment and validation records.

The cloud instance `leshao1` was inspected read-only and remained suspended. No cloud installation,
service activation, authenticated site run, or external controller hookup was performed. The six
browser cases prove localhost browser/protocol behavior, not Linux.do compatibility or reading
credit. Cloud acceptance must also verify that the actual service environment can decrypt and reuse
the manually established login session after the personal computer disconnects.

The gap observer is deliberately best effort: short suspends can be missed and wall-clock jumps can
resemble resume. A controller with explicit machine-ready events should dispatch `run-once` using a
stable event ID instead. Do not enable both trigger sources for the same profile. Deployment steps
and this limitation are documented in [cloud-deployment.md](cloud-deployment.md).

## Original Validation — 2026-11-05

The following is the original pre-cloud-adaptation record. It distinguishes offline behavior from
actual site compatibility.

## Final Offline Result

- Full suite: `414 passed in 46.21s` on Windows / Python 3.11, including five headless Edge localhost integration cases.
- `python -m ruff check .`: all checks passed.
- `node --check` passed for the dashboard script and DOM probe.
- `uv lock --check --offline`: resolved the locked environment successfully.
- Whole-branch independent review found four final issues; all were fixed with regression tests in `0feb5fc` and the scoped re-review found no remaining important finding. The project is ready for user-assisted diagnostics, not a live-site effectiveness claim.

The final fixes prevent false stopped states on live-browser disconnect, persist received header-known restrictions across close/shutdown, stop diagnostic attribution on identity loss, and record deduplicated visible/unread/visibility evidence in passive diagnostics.

## Scope

Implemented and exercised: local-only startup/status, protected explicit controls, exact evidence sets, privacy allowlists, durable restrictions, identity binding, finite reading coordination, rest/cancellation, passive diagnostic preflight, bounded process recovery, and a responsive Chinese dashboard.

No authenticated Linux.do session has been used. No account has been bound, no live automated reading run has been started, and the user's reported approximately 150-reply stall has not been reproduced or fixed in a real session.

During manual dashboard UI verification, the login control opened a fresh test-profile public login page. No credentials were entered, identity was not bound, and no reading task ran. That browser was closed afterward. Automated tests themselves remain local/offline.

## Evidence Sources

- Pure adapter fixtures match pinned upstream Discourse identity/list/topic/summary contracts, with unsupported cases explicit.
- Unit and persistence tests use temporary directories and synthetic data, including injected secret markers for export filtering.
- Coordinator tests use a real store and controlled driver/clock boundary, including real browser sink/delivery methods for cancellation races.
- Browser tests use installed Edge in a fresh headless temporary profile against localhost only. Delayed HTTP 429/403 after stop must persist a restriction without reviving a stopped run or accepting stale acknowledgements.
- ASGI tests exercise exact Host/Origin and token controls, bad uploads, byte/time limits, read-only GET, and every HTML asset's actual URL.
- Offline API integration covers login/bind/diagnostic preflight, separate evidence counts, reading, persistent cooldown, blocked restart attempts, export filtering, and application restart without browser launch.

## Packaging

The wheel and source archive build successfully with isolated setuptools. The source archive includes test helpers, localhost fixtures, the PowerShell launcher, Markdown documentation, and `uv.lock`; private runtime/scratch/profile files are excluded. A fresh temporary environment installed the wheel rather than the editable checkout. Imports resolved beneath that environment's site-packages, the console entrypoint returned help/local status, the packaged DOM probe and three UI assets were present, and all four loopback GET checks returned HTTP 200. Normal service shutdown completed with exit code zero, released its profile lock, and never created a browser profile.

Archive inclusion has two automated regression tests. Extracted-source test collection was verified separately; this is not a claim that an independent full suite was run from every archive build. The final artifact snapshot is rebuilt after application and documentation changes.

## Visual Checks

The real local dashboard loaded in the in-app browser after an asset-route regression was corrected. Desktop-width (approximately 1366 px) and narrow-width (390 px) layouts were inspected. Both showed content width no greater than viewport width. Desktop full-page and narrow viewport screenshots were inspected; narrow full-page capture was unavailable, so no claim of a captured full mobile page is made. A separate localhost-only fake-driver UI verified login/bind controls, diagnostic preflight, ending diagnostics, the enabled Start control, and its finite-run confirmation. The fake-reader start/stop lifecycle is covered by the API integration test rather than claimed from an interrupted manual click.

Initial unknown identity/statistics remain clearly unknown. The local connection status is explicit. The final executable path and browser-profile handling are independent from `daily-checkin`.

## Real-Site Acceptance Still Required

1. User manually logs into the dedicated browser and confirms the stable account identity.
2. User starts passive diagnostics, manually opens a topic, and verifies supported page indicators.
3. Capture the actual stall boundary and classify timing-response status, visibility, and exact unresolved posts.
4. Compare equal-duration waiting against full-page refresh/new-tab/process restart only when no explicit restriction is active.
5. Validate credit behavior separately from request success; the upstream summary can be cached and other devices can affect account-level totals.

No test can establish absence of account risk or guarantee activity/trust-level retention. No fixed 150-reply recovery strategy is included. Mid-topic resume remains deliberately conservative if the new attachment cannot establish complete visible coverage.
