# LinuxDo Reader: Local Reading and Diagnostics

Date: 2026-11-05 (Asia/Shanghai)

Status: Written design approved by the user on 2026-11-05. Local implementation, offline verification, and independent code review are complete. Authenticated live-site validation has not started.

## 1. Approved direction and purpose

The user approved running a new, independent project on this Windows computer with a dedicated browser window. The existing `D:\gitcode\daily-checkin` project stays untouched.

Build a single-account reading assistant that can explain when reading stops being recorded, preserve progress, and recover from a verified browser failure. It must distinguish local activity from evidence supplied by the website. It does not promise account retention, trust-level retention, or a particular amount of credited reading.

Proposed repository: `D:\gitcode\linuxdo-reader`.

Default private runtime directory: `%LOCALAPPDATA%\LinuxDoReader`. Browser profiles, identity bindings, databases, and diagnostic exports stay outside the repository.

## 2. Evidence and unresolved site behavior

The user observes that unread indicators stop clearing after approximately 150 replies, and restarting the browser appears to restore recording. This is a symptom, not a verified server-side quota.

The referenced userscript currently identifies itself as version 1.9.2. Its reading confirmation uses timeline element appearance rather than reading-request results. Its local topic counters are not the website's reply-reading counters. Its rest and navigation-guard logic can conflict.

Discourse upstream sends reading timings to `POST /topics/timings`. Its frontend marks posts read after a successful request. Page visibility affects timing accumulation; the internal `hasFocus` property is not simply the operating system's foreground-window focus. Checked upstream paths do not establish a 150-reply cap. Linux.do's deployed version, customizations, and protection rules remain unverified.

Therefore, there is no built-in "restart every 150 replies" policy. The first real-site exercise must capture evidence across the reported failure boundary before expanding recovery behavior.

## 3. Scope and defaults

Included in the first implementation:

- One bound Linux.do account, one owned browser profile, and one active worker.
- Headed Chrome or Edge controlled through Playwright, using an explicit dedicated profile. Never attach to or copy the everyday browser profile.
- A small Chinese-language local dashboard, with separate login, diagnostic, and reading actions.
- A finite topic queue built from the website's supported latest/unread listing, category filtering, and durable per-topic progress.
- Passive observation of the website's normal reading requests. Normal page rendering and scrolling trigger the website's own tracking.
- Explicit reading, settling, resting, pause, cooldown, and failure states.
- Redacted diagnostic timelines and bounded recovery of this application's browser only.

Excluded:

- Automated likes, replies, messages, posting, or generated forum content.
- Direct construction or replay of reading-timing requests, forced removal of unread indicators, or changes to website tracking logic.
- Proxy rotation, browser-fingerprint changes, CAPTCHA solving, or clearing identity/protection state to escape restrictions.
- Multi-account operation, Credit/CDK features, trust-level rules hard-coded from third-party scripts, and scheduled unattended starts.
- A guarantee that minimized, locked-desktop, headless, or server-hosted operation records reading correctly.

Proposed initial settings are engineering workload bounds, not verified site-safe thresholds:

| Setting | Default and meaning |
| --- | --- |
| Dashboard | `http://127.0.0.1:8771`; fail clearly if the port is occupied |
| Startup | Local status only; no browser launch, website request, or automatic resume |
| Run deadline | 20 minutes of elapsed time from explicit reading start, including waits and recovery |
| Rest | After 10 minutes of active reading, rest for 5 minutes; the run deadline still applies |
| Daily budget | 60 minutes of active reading on the configured Asia/Shanghai date, persisted across runs |
| Optional post budget | Unset; if enabled, counts unique post keys in successful timing responses, not newly credited reads |
| Settling deadline | At most 30 seconds, also limited by the remaining run deadline |
| Browser restart budget | At most one automatic restart per run, only after an observed browser-process exit |
| Summary reconciliation | At run start/end and explicit refresh; no more than once per 60 seconds |

Changing a budget does not override a stored server cooldown. A new run is never started automatically when an old run ends.

## 4. User workflow

1. Open the local dashboard. It shows saved status, timestamps, and whether the site adapter has been validated. Nothing visits Linux.do yet.
2. Select "Open login browser". The user completes login and any verification in the dedicated browser. The application verifies a stable website user ID before binding the account or allowing automated reading.
3. Select "Start diagnostics" to observe a manually operated session for at most 20 minutes without automated scrolling, navigation, summary polling, or recovery. Ending diagnostics detaches the observer and leaves the manually operated browser alone.
4. Select "Start reading" to review the finite run settings and explicitly authorize the normal-page reading loop.
5. View local observations, request results, and separately timestamped account statistics. An unknown or stale statistic is not displayed as zero. A normally finished run is not itself a reading-credit success claim.
6. Stop or pause reading at any time. Continue a paused/interrupted run only through an explicit user action and fresh identity/eligibility checks. A resumed logical run retains its original deadline and recovery allowance; an expired run cannot be resumed by resetting those values.

Diagnostic mode never silently changes into reading mode. Reading actions are limited to `https://linux.do`; external login/verification pages can be handled manually but receive no automated reading actions.

The dashboard needs only a status strip, reading controls, evidence counters, and an expandable diagnostic timeline. A full analytics or account-management product is not part of this version.

## 5. Evidence and checkpoint contract

Keep three kinds of evidence separate:

| Evidence | What it establishes | What it does not establish |
| --- | --- | --- |
| Local viewport/DOM observation | A post was displayed or a supported read marker changed locally | The server received or credited reading |
| Successful timing response | A same-origin timing request for specified post keys completed successfully | A new read was credited, or the entire topic was read |
| Server summary snapshot | The account's reported values at a recorded fetch time | An exact per-post receipt or attribution exclusively to this run |

Every post key is `(site_origin, bound_user_id, topic_id, post_number)`. Preserve the actual set of observed and acknowledged post keys. A topic's maximum loaded or acknowledged post number does not prove that intervening posts were seen or acknowledged.

The adapter correlates requests with responses and records only validated timing post keys and approved metadata. A 2xx response with an unexpected content type/body shape, a redirect to login, or an apparent challenge is not promoted to a reading acknowledgement. Unknown contracts produce an unsupported/uncertain state rather than guessed success.

Server summary values retain their identity, metric, reporting window, source, units, and retrieval timestamp. Delayed values, decreases, absent fields, mismatched reporting windows, and an invalid baseline prevent a credited-delta claim. Other devices can affect account-level statistics; display any delta as an account-level change, not guaranteed output of this run. Already-read content producing no new statistics is not a stall; neither a missing summary delta nor an unchanged blue dot alone triggers recovery.

Persist queue changes, state transitions, and acknowledged keys transactionally. After interruption, unacknowledged observations remain uncertain. Resume from the first unresolved checkpoint, accepting that revisiting content may be necessary; never replay an old request or skip gaps just because a later post was acknowledged.

A topic is locally complete only when the adapter has established the end of the supported stream, checked for unresolved gaps/filters, and settled observations for the posts actually displayed. Successful responses are recorded separately. If the stream or evidence cannot support this conclusion, preserve the topic as partial/uncertain rather than fully read.

## 6. Control and recovery model

Use a single coordinator and a cancellation token/run generation. Browser actions, delayed callbacks, observation events, and recovery attempts carry that identity. Old callbacks cannot restart a stopped run or act on a newer run.

The normal reading cycle is `reading -> settling -> checkpoint -> reading/resting`. Pause, deadline, budget exhaustion, explicit stop, identity mismatch, and restriction events take priority over that cycle.

| Condition | Required action |
| --- | --- |
| Page becomes hidden or frozen | Pause automated scrolling; record visibility/lifecycle evidence; do not fake visibility or force foreground focus |
| Page becomes visible again | Make explicit continuation available after identity, restriction, and remaining-budget checks; do not silently restart a paused run |
| No timing progress despite newly observed unresolved posts | After a bounded settling interval, preserve diagnostics and pause as uncertain; do not infer a quota or process failure |
| 401, 403, login redirect, CSRF error, or verification challenge | Stop automated actions and enter a reasoned needs-user state; do not assume all 403 responses mean the same thing |
| 429 | Persist cooldown and stop automated actions; respect the longest valid server wait signal |
| 429 without a usable wait | Remain paused until an explicit later recheck; do not guess that a short wait removed the restriction |
| Network error, 5xx, or read-only response | Preserve progress and pause with a classified reason; the application does not add its own timing-request retry loop |
| Driver disconnected, process status unknown | Pause; a dropped control connection alone is not proof the browser exited |
| Owned browser process is confirmed to have exited | One bounded automatic relaunch may use the same profile, if the run is still authorized and eligible |
| Identity differs from the bound user | Stop; do not reuse checkpoints or statistics under the other identity |

Recheck identity on reading start, recovery, resumption after manual diagnostics, and detected account/logout changes. An absent or unverifiable identity pauses automation. A username change with the same stable user ID is not an account change. Neither profile reuse nor rebinding erases existing restriction records.

The coordinator must not treat rest as a navigation failure. On entry to rest or an explicit reading pause, checkpoint the managed reading position and navigate the managed reading tab to `about:blank` before waiting. This removes the website document without needlessly exiting the browser or leaving it accumulating time. After that cleanup, no new automated scrolling, navigation, probing, or recovery begins during rest. In-flight observations may still be recorded without changing the control state. Reopen the saved checkpoint only after the rest/resume eligibility checks succeed. A needs-verification state may retain its existing challenge page for the user's manual handling; it does not perform further automated navigation.

Stop immediately cancels future actions and enters `stopping`, then attempts to replace the managed reading document with `about:blank` or close that tab within five seconds. Only confirmed removal of the website document produces a fully stopped reading status. If neither operation can be confirmed, show that automation is cancelled but manual browser closure is required, and never run recovery. Already-sent requests and normal unloading-time flushes cannot be undone or reported as cancelled server effects. A separate stop-and-close action gracefully closes the whole owned browser. Never terminate browser processes by executable name or close unrelated windows.

Persist cooldowns and budgets independently of the current page/profile session. Parse `Retry-After` as either delta seconds or an HTTP date and the supported Discourse wait field as seconds; use the longest valid wait. Missing or invalid wait information requires explicit later rechecking, never an automatic short retry. Cooldowns survive application restarts; a backwards wall-clock adjustment must not shorten them. Expiry only makes a later explicit continuation eligible; it never restarts a cancelled, expired, or budget-exhausted run.

The restart budget belongs to the persisted logical run, not the Python or browser process. Atomically consume the attempt before launching, limit launch to 30 seconds or the remaining run budget, and retain that consumption if the application crashes during launch. Intentional page/browser closure never qualifies as an unexpected exit. A second failure enters a needs-user state.

On application restart, mark an unfinished run interrupted and show its saved checkpoint. Do not automatically reopen the browser or resume it. Only an unexpected child-browser exit during an already-authorized run is eligible for the single automatic recovery.

After an unexplained stall, the user can request a diagnostic comparison: equal-duration waiting, full-page refresh, new owned tab, or a same-profile browser restart. All application-provided navigation, login launch, diagnostic recovery, and new-run controls pass the same restriction gate. During a known cooldown, those controls cannot generate new site accesses. The comparisons retain restriction state, do not auto-resume reading, and are not offered as a way to override a recorded restriction. The application does not claim to control browsing the user performs independently.

## 7. Architecture and boundaries

Use Python, Playwright, SQLite, and a small FastAPI/local-web interface. Keep the browser dependency behind an interface so tests do not need a live account.

| Component | Responsibility and boundary |
| --- | --- |
| Site adapter | Supported identity, topic-list, post-stream, read-marker, and summary contracts; explicit unsupported results |
| Browser owner | Dedicated profile, manual login window, navigation/scroll operations, observed process lifecycle, scoped close |
| Evidence observer | Passive, allowlisted request/response and visibility observations; no website tracking mutations |
| Coordinator | State transitions, deadlines, rest, cancellation, identity checks, and recovery eligibility |
| Store | SQLite transactions for identity binding, checkpoints, evidence, budgets, cooldowns, and interrupted runs |
| Local interface | Read-only status endpoints plus explicit protected control actions; no browser lifecycle in page loading |

Use a cross-process lock for the runtime/profile directory. Two processes must not launch competing workers or browsers against the same profile. The site adapter's capability check is a prerequisite for automation, not an excuse to attempt several guessed endpoints repeatedly.

The implementation plan must identify and test concrete adapter contracts against local fixtures. Unsupported live-site differences are surfaced rather than silently falling back to synthetic clicks, hidden state mutation, or unverified counters.

## 8. Privacy and local-service protection

- The browser manages its own cookies. The application never imports everyday-browser cookies, requests pasted credentials, or exports authentication material.
- Default diagnostics store time, endpoint category, validated topic/post keys, HTTP status, timing duration, visibility state, and enumerated error reasons.
- Do not persist request/response bodies, arbitrary console output, headers, URL query strings, HTML, screenshots, raw HAR, tokens, cookies, or post text. Parse only the minimal necessary fields in memory before discarding the original payload.
- Diagnostic exports use an explicit allowlist and omit account identifiers by default. Keep bounded event storage with 14-day default retention; cleanup must not delete the browser profile or unrelated paths.
- Bind the service to loopback only, enforce an allowed Host, disable cross-origin access, and require same-origin validation plus an unpredictable process-scoped control token for state-changing endpoints.
- GET/status/page-load operations are local and side-effect-free. Controls use explicit POST requests. Loading a URL or refreshing the dashboard cannot start reading, login, or a live-site status query.
- Automated tests use temporary profiles and databases, fake browser drivers, and local fixture servers. No developer command or default test run contacts Linux.do with a real account.

## 9. Acceptance and delivery gates

Offline acceptance must demonstrate:

1. A missing/changed unread marker and an empty observer result cannot produce a false reading-success claim.
2. Mixed successes, failures, duplicate acknowledgements, and out-of-order responses preserve exact post sets and correct uncertain checkpoints.
3. Rest, stop, pause, deadline, and budget exhaustion beat pending scroll/navigation/recovery callbacks. No delayed callback restarts a stopped run.
4. Identity mismatch, 403/challenge, and 429 prevent further automation and process cycling; cooldowns survive restart and backward clock movement.
5. A proven owned-process exit permits at most one eligible recovery; driver disconnect alone, a second crash, cancellation, or an expired deadline does not.
6. Relaunch and stop-and-close never target a user browser; concurrent application instances cannot share an active profile.
7. Server statistics can be absent, stale, delayed, or reduced without becoming invented per-run credit.
8. Diagnostic exports contain no fixture secrets, raw response content, cookies, arbitrary console messages, or account identifiers.
9. Startup, dashboard refresh, cross-origin requests, and recovery after application restart do not initiate website actions.

Live-site acceptance is separate and requires the user's authenticated dedicated browser. Start with diagnostics and ordinary manual reading as a baseline, then compare controlled reading if permitted by current site rules. Record what changes at the observed stall boundary and distinguish waiting from refresh/restart effects. Do not claim the 150-reply problem fixed until the reported failure is reproduced and the proposed treatment is verified. Offline tests alone cannot establish compatibility, credited activity, or absence of account risk.

Delivery sequence:

1. Written-design review and approval.
2. Implementation plan and failing tests for the coordinator/evidence/storage contracts.
3. Local diagnostic MVP and fixture-driven browser adapter.
4. User-assisted site capability and diagnostic validation.
5. Finite reading and eligible recovery validation, without adding an unproven periodic restart policy.

## 10. References

- Reference userscript: https://greasyfork.org/zh-CN/scripts/552210-linux-do-%E5%B0%8F%E5%8A%A9%E6%89%8B-%E5%A2%9E%E5%BC%BA%E7%89%88/code
- Upstream timing implementation: https://github.com/discourse/discourse/blob/437911be1f7a77b3239ef419ec71e3282fde6b3e/frontend/discourse/app/services/screen-track.js
- Upstream visibility handling: https://github.com/discourse/discourse/blob/437911be1f7a77b3239ef419ec71e3282fde6b3e/frontend/discourse/app/components/d-document.js
- Similar community report, not an official quota specification: https://linux.do/t/topic/2890691/12
- Current site terms must be considered before automated use: https://linux.do/tos
