# Task 4 Implementation Report

Implemented single-worker coordinator with explicit controls, finite deadlines, exact evidence/checkpoints, passive diagnosis, bounded settling, cancellation generations, rest detachment, persistent restrictions, identity checks, throttled summaries, and one persisted browser-exit recovery allowance.

RED: `.venv\Scripts\python -m pytest tests/test_coordinator.py -q` initially failed collection with missing `linuxdo_reader.coordinator`.
Initial GREEN investigation: 28 passed, 2 failed. A fake monotonic clock had no real progression during waits; it now combines controllable jumps with monotonic elapsed time. The other failure revealed resting state published before page detachment, corrected to publish after blanking.
Additional RED: completed-topic checkpoint regression failed (`partial` instead of `completed`). Halt no longer downgrades a finished queue item.
Additional RED: shutdown incorrectly overwrote a stopped result, and topic-list loading could exceed a run deadline. Both failed focused regressions. Terminal outcomes are preserved; browser calls are limited by the remaining elapsed deadline and external cancellation is not mistaken for a user stop.

GREEN: `.venv\Scripts\python -m pytest tests/test_coordinator.py tests/test_web.py tests/test_cli.py -q`: 59 passed in 5.96s, including 34 coordinator cases. Focused Ruff check passed. All fixtures are offline with temporary stores and fake browser boundaries.

Files: `coordinator.py`, `tests/fakes.py`, `tests/test_coordinator.py`.

Remaining: independent review, real-browser boundary integration, and user-assisted Linux.do compatibility validation. No real account used. This is not evidence that the reported 150-reply symptom is fixed.

## Review Remediation

Resolved the Task 4 review findings without changing Store or public command contracts:

- Safety halt invalidates generations immediately and owns a separately tracked, shielded cleanup task. Browser callbacks do not await cleanup. Commands canceled by that cleanup signal command completion separately from the surrounding caller task, and never join cleanup that is waiting for their exit. Both user cancellation and synchronous BrowserDriver response delivery are covered.
- An idle restriction-only sink remains attached before identity verification and after stop/pause. Late observations/acknowledgements cannot change halted runs, but restrictions remain durable. Every browser call rechecks the restriction gate after returning as well as before access.
- All normal controls remain busy throughout cancellation, blanking, and optional close. Concurrent close joins the same safety operation. Cleanup captures the run being halted and cannot overwrite a later run. Startup/shutdown terminal-result preservation remains covered.
- Due rests are centralized before topic transitions, repeated snapshots, and scroll actions, including short completed topics and bottom settling. Pending and settling watchdogs use active observation time, excluding detached rest without changing elapsed run deadlines.
- First-seen unread posts are persisted as uncertain/reading_uncertain evidence before optimistic markers can disappear. Checkpoints and resume restore that exact required subset minus acknowledgements; observed-only already-read posts do not require new credit. Same-process and recreated-coordinator resumes are covered.
- Passive diagnosis performs bounded DOM-only snapshots and validates the adapter only for a bound matching identity with visible supported topic/posts. It never fetches topics/summaries, navigates automatically, scrolls, or recovers. Explicit diagnostic controls are allowed during diagnosis and serialized against passive snapshots; none resume reading.
- Navigation/scroll transport failures now share the confirmed-owned-process-exit recovery boundary. A broken live connection does not consume or attempt a restart. The persisted single-restart allowance and original deadline remain authoritative.

TDD evidence:

- Halt/idle-sink/cleanup gates: focused RED 13 failures, then 46 coordinator cases GREEN.
- Central rest, rest watchdog, exact pending restore: focused RED 5 failures, then 51 coordinator cases GREEN.
- Passive preflight/manual controls: focused RED 9 failures, then 60 coordinator cases GREEN.
- Non-snapshot recovery and real BrowserDriver.set_sink/_deliver integration: RED 3 failures, including a second command-lifetime cancellation cycle found by the concrete driver integration, then 66 coordinator cases GREEN.
- Added passing integration checks for restriction-only post-diagnosis observation and overlapping stop/close gating.

Final verification: `.venv\Scripts\python -m pytest tests/test_coordinator.py tests/test_end_to_end.py tests/test_web.py tests/test_cli.py -q` -> 96 passed in 12.58s (68 coordinator cases). Scoped Ruff and `git diff --check` passed. Tests use temporary SQLite stores, fake browser operations and actual driver delivery/sink methods without a real browser account or network.

Files changed in this remediation: `src/linuxdo_reader/coordinator.py`, `tests/test_coordinator.py`, this report. `tests/fakes.py` did not need changes. Browser-driver late-response provenance hardening is owned by the browser agent; root owns web/UI integration and final independent review. User-assisted site validation remains outstanding, and no claim is made that real Linux.do counting or the approximately 150-reply symptom is fixed.

## Active-Accounting Follow-Up

Re-review identified an inter-topic accounting gap: successful identity/navigation replaced the existing active-time anchor without charging that interval. Added four regressions for identity/open delays crossing rest or daily budgets across two short completed topics. Each failed RED with active seconds near zero. A related anchor audit found the same lost pre-recovery interval; its regression failed RED with approximately zero instead of four active seconds before a deliberately slow restart.

The narrow correction charges the existing interval after inter-topic navigation, and before recovery eligibility/state transition. First topic opening, detached rest reopening, and the restart itself remain excluded: a rest ending before a new topic leaves its anchor unset until that topic opens. No command, Store, or browser contracts changed. Added passing boundary checks for initial opening and post-rest opening exclusions.

Verification: `.venv\Scripts\python -m pytest tests/test_coordinator.py tests/test_end_to_end.py -q` -> 76 passed in 10.64s (75 coordinator cases). Scoped Ruff and `git diff --check` passed. All clock jumps and browser operations remain offline fakes.
