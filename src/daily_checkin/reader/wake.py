"""Opportunistic boot/resume observation; no cloud API, wake request or keepalive.

The wall-clock gap is only a best-effort hint: short pauses may be missed, and
clock adjustments or a stalled event loop may look like a resume. A caller with
a real machine-ready event should use ``run_once(trigger_id=...)`` directly.
"""

import asyncio
from collections.abc import Awaitable, Callable
import math
from pathlib import Path
import re
import time
import uuid

from .locking import ProfileLock
from .models import ReaderError, RunOptions


def _linux_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        raise ValueError("watch-wake requires a readable Linux boot ID") from None


def _validate_timing(poll_interval: float, resume_gap: float) -> None:
    if not (
        type(poll_interval) in (int, float)
        and type(resume_gap) in (int, float)
        and math.isfinite(poll_interval)
        and math.isfinite(resume_gap)
        and 0 < poll_interval < resume_gap
    ):
        raise ValueError("watch-wake requires 0 < poll_interval < resume_gap")


async def watch_wakes(
    data_dir: Path,
    *,
    enabled: bool = False,
    options: RunOptions | None = None,
    channel: str = "msedge",
    executable_path: Path | None = None,
    headless: bool = False,
    poll_interval: float = 30.0,
    resume_gap: float = 120.0,
    boot_id: str | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    runner: Callable[..., Awaitable[dict]] | None = None,
    on_result: Callable[[dict], None] | None = None,
) -> dict:
    """Try once per boot and once per significant sampling gap, when enabled.

    The runner persists trigger deduplication, including service restarts in the
    same boot. A separate watcher lock prevents multiple observers from giving
    the same resume different trigger IDs. It does not hold the browser lock.
    A gap while a reader is still active is skipped, never queued.
    Normal polling starts no work and writes no output. Reading runs in a child
    task so its own duration cannot create an artificial sampling gap.

    Cancellation (including a CLI signal) cancels and joins that child, allowing
    its browser/profile cleanup to finish. ``on_result`` is a synchronous hook
    receiving only trigger ID, status, reason code and run ID. The enabled
    watcher runs until cancelled; the disabled watcher returns immediately.
    """
    if type(enabled) is not bool:
        raise ReaderError("invalid_options")
    if not enabled:
        result = {"trigger_id": None, "status": "skipped", "reason": "disabled", "run_id": None}
        if on_result is not None:
            on_result(result)
        return result

    _validate_timing(poll_interval, resume_gap)
    if options is not None:
        if not isinstance(options, RunOptions):
            raise ReaderError("invalid_options")
        options.validate()
    if channel not in ("msedge", "chrome", "chromium") or type(headless) is not bool:
        raise ReaderError("invalid_request")
    if executable_path is not None:
        try:
            executable = Path(executable_path)
        except (TypeError, ValueError):
            raise ReaderError("invalid_request") from None
        if not executable.is_absolute() or "\0" in str(executable):
            raise ReaderError("invalid_request")
    identity = _linux_boot_id() if boot_id is None else boot_id
    if not isinstance(identity, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}",
                                                   identity) is None:
        raise ValueError("watch-wake requires a valid stable Linux boot ID")
    if runner is None:
        from .runner import run_once

        runner = run_once
    clock = clock if clock is not None else time.time
    sleep = sleep if sleep is not None else asyncio.sleep
    data_dir = Path(data_dir)

    def report(trigger_id: str, result: dict) -> None:
        if on_result is not None:
            on_result({"trigger_id": trigger_id, "status": result["status"],
                       "reason": result["reason"], "run_id": result["run_id"]})

    async def run(trigger_id: str) -> dict:
        try:
            return await runner(
                data_dir, trigger_id=trigger_id, enabled=True, options=options,
                channel=channel, executable_path=executable_path, headless=headless,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            # Unexpected runner failures are terminal for this trigger. Never
            # print exception text, which could contain browser/account data.
            return {"status": "failed", "reason": "internal_error", "run_id": None}

    watcher_lock = ProfileLock(data_dir / "wake.lock")
    try:
        watcher_lock.acquire()
    except ReaderError as error:
        if error.code != "profile_locked":
            raise
        result = {"trigger_id": None, "status": "skipped", "reason": "busy", "run_id": None}
        if on_result is not None:
            on_result(result)
        return result

    active: asyncio.Task | None = None
    try:
        previous = clock()
        active_trigger = f"boot:{identity}"
        active = asyncio.create_task(run(active_trigger))
        while True:
            await sleep(poll_interval)
            current = clock()
            elapsed = current - previous
            previous = current
            if active is not None and active.done():
                if active.cancelled():
                    result = {"status": "failed", "reason": "interrupted", "run_id": None}
                else:
                    result = active.result()
                active = None
                report(active_trigger, result)
            if elapsed < resume_gap:
                continue
            trigger = f"resume:{identity}:{uuid.uuid4().hex}"
            if active is not None:
                report(trigger, {"status": "skipped", "reason": "busy", "run_id": None})
                continue
            active_trigger = trigger
            active = asyncio.create_task(run(trigger))
    finally:
        try:
            if active is not None:
                completed_before_shutdown = active.done()
                if not completed_before_shutdown:
                    active.cancel()
                await asyncio.gather(active, return_exceptions=True)
                # A reader can finish between samples. Preserve its result when
                # stopping before the next poll instead of reporting only the
                # watcher's interruption and losing the completed attempt.
                if completed_before_shutdown:
                    if active.cancelled():
                        result = {"status": "failed", "reason": "interrupted", "run_id": None}
                    else:
                        result = active.result()
                    report(active_trigger, result)
        finally:
            watcher_lock.release()
