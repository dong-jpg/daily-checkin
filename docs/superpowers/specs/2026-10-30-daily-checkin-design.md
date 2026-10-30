# Daily Checkin: Approved First Release

The user approved the local-first design on 2026-10-30 (Asia/Shanghai) and
requested the 17 existing providers plus healthy accounts from their backup.
Development is isolated in D:/gitcode/daily-checkin. The old application is
read-only reference material, not a runtime dependency.

## Scope

- One local user, one explicitly bound account per site, daily check-in only.
- Python 3.11+, Playwright Chromium, SQLite, FastAPI, a small Chinese web UI.
- No keepalive, registration, account farming, API distribution, model/key
  management, recharge, redeem codes, balance aggregation, or remote telemetry.
- Persistent dedicated browser profile, never the default Chrome profile.
- Human initial login and human handling of authorization/2FA are supported.
  LinuxDO and GitHub login controls open the site's normal login flow; session
  reuse happens in this dedicated browser. A default-profile callback extension
  is an optional subsequent enhancement, not a prerequisite for this release.
- A Windows task installer is provided but not run automatically. The user must
  explicitly enable execution. Development uses offline fixtures and dry runs,
  not the user's accounts or solver credits.

## Import Decision

The supplied backup contains 29 records: 23 healthy, including one explicitly
disabled record. Import only `health.status == "healthy"` and `disabled != true`.
Six of the 22 eligible origins overlap with the original 17: 33 unique sites.
Health is an import filter, not proof of a working login or supported check-in.
Preserve automaticExecutionEnabled=false. Never import access tokens, passwords,
cookies, balances, notes, arbitrary custom/redeem URLs, or deleted entries.
Import only normalized origin, display name, expected UID, and automatic flag;
account bindings belong in private runtime storage, never a repository fixture.
Existing built-in routes take precedence over generic backup site_type labels.
Generic New API imports are explicitly labeled as not live-verified.

## Execution Invariants

1. One cross-process lock covers scheduled runs, manual runs, and browser login.
2. Every mutation requires an expected UID verified by the site's identity API.
3. A receipt key is (site ID, expected UID, site-local date); configured timezone
   is used, and unverified reset rules remain visibly marked as such.
4. Read today's status before submitting. Already checked-in is terminal success.
5. Persist `pending` BEFORE dispatching a mutation. Timeouts, crashes and ambiguous
   responses remain `uncertain`; later runs reconcile by reading, never blindly
   repost. A prior pending row is not cleared merely by restarting the program.
6. Only an explicit same-account, same-day receipt establishes success. HTTP 200,
   a balance increase, generic HTML text, or login alone never establishes it.
7. No more than 3 retryable pre-submission attempts per site/day, at least 600
   seconds apart. Honor longer Retry-After. Unknown post results are not retries.
8. Recheck enabled flag, UID/config version, and day immediately before mutation.
9. AgentRouter has a distinct fresh-login strategy. Check daily evidence first;
   fresh login requires explicit support and a checked-in receipt/log afterward.
10. Failures are categorized: needs_login, needs_verification, identity_mismatch,
    rate_limited, unsupported, failed, uncertain, skipped, success, already.
11. Show only explicit reward fields in their native units; never sum currencies
    across sites or invent an award for an already-checked-in result.

## Browser and Credentials

All sites share a tool-owned persistent profile so LinuxDO/GitHub can be signed
in once inside that browser. The global lock forbids competing instances.
Authenticated fetches are scoped to the selected origin and registered paths,
with redirects rejected. Read only known current-origin auth storage keys when
needed for a site's normal request headers; never export that storage to logs.
No default-profile copying, broad cookie dumping, or password/OTP storage.
Public UI responses never include credentials or the raw OAuth callback.
Runtime files are outside Git, with private ACLs/permissions. Solver secrets
come from environment variables and are never imported from the supplied doc.

## Verification Services

- Disabled by default and explicitly enabled per site.
- SolverQ: POST createTask/getTaskResult, clientKey in body, 3s polling,
  TurnstileTaskProxyless only. No whole-page Cloudflare clearance claim.
- Pigeon: POST /turnstile and /result polling with Authorization header, 1s
  polling; a separate clearance capability must require explicit same-egress
  proxy and UA handling. It is never silently substituted for a Turnstile token.
- Bounded total timeout, calls per day, and busy retries. Authentication, balance,
  daily-limit and unsupported errors are terminal for the operation.
- No provider credentials or target sessions are sent to either solver.
- A solver token is not a successful check-in. The site must still confirm it.
- Automatic cf_clearance migration is not enabled in the initial runner; its
  provider API may be exposed for explicit controlled use, with no success claim.

## Local UI and Scheduling

A single page lists sites, today state, native reward, warnings, and actions:
check status, check in, login, enable/disable auto execution. A global run button
requires an explicit confirmation. Results update while the worker is running.
Read-only loading never opens authenticated sites or triggers check-in.
Bind HTTP to 127.0.0.1 only, reject untrusted Host/Origin, protect mutations with
a random session CSRF token, serve assets locally, and escape site text.
The task installer uses the current interactive Windows user and StartWhenAvailable,
plus a logon trigger. The same DB/lock protects catch-up and manual actions.
Missing a whole site's day cannot be repaired by claiming a past reward.

## Acceptance and Disclosure

Automated tests must exercise import filtering/secret exclusion, identity safety,
site response contracts, pending recovery, retry limits, time boundaries, process
locking, solver protocols/budgets, local API protection, and UI action wiring.
A real Chromium smoke test runs only against an isolated localhost fixture with
explicit test-only transport opt-in. Do not advertise 33 live-working integrations
before authenticated per-site acceptance. Deliver runnable code and disclose
which browser/site behaviors still need the user's initial login/real validation.
