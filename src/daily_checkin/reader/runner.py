"""One optional, bounded reading attempt for an externally supplied activation."""

import asyncio
from dataclasses import asdict
from pathlib import Path
import time

from .browser import BrowserDriver
from .coordinator import Coordinator
from .locking import ProfileLock
from .models import ReaderError, RunOptions
from .storage import Store, validate_trigger_id


def _result(status, reason, run_id=None):
    return {"status": status, "reason": reason, "run_id": run_id}


async def _cleanup(coordinator, browser, store, lock, started, previous_run_id):
    failed = False
    run = None
    shutdown_failed = False
    if coordinator is not None:
        try:
            await coordinator.shutdown()
        except Exception:
            failed = shutdown_failed = True
    # Persistence can fail before coordinator shutdown reaches browser cleanup.
    # Keep the profile locked while independently closing the owned browser.
    if browser is not None and (coordinator is None or shutdown_failed):
        try:
            await asyncio.wait_for(browser.close(), timeout=5)
        except Exception:
            failed = True
    if store is not None:
        try:
            if started:
                latest = store.latest_run()
                if latest and latest["id"] != previous_run_id:
                    run = latest
        except Exception:
            failed = True
        try:
            store.close()
        except Exception:
            failed = True
    try:
        lock.release()
    except Exception:
        failed = True
    return run, failed


async def _finish_cleanup(coroutine):
    """Keep the profile lock until shutdown finishes, even after another cancel."""
    cleanup = asyncio.create_task(coroutine)
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    result = cleanup.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def run_once(
    data_dir: Path,
    *,
    trigger_id: str,
    enabled: bool = False,
    options: RunOptions | None = None,
    channel: str = "msedge",
    executable_path: Path | None = None,
    headless: bool = False,
    browser_factory=BrowserDriver,
    clock=time.time,
    monotonic=time.monotonic,
) -> dict:
    """Attempt one opted-in run; skip duplicate/busy events without queuing.

    The returned fields are only status, a fixed reason code, and the new run ID.
    A caller cancellation is propagated after browser/database/lock cleanup.
    """
    try:
        validate_trigger_id(trigger_id)
        if type(enabled) is not bool:
            raise ReaderError("invalid_options")
        if not enabled:
            return _result("skipped", "disabled")
        options = RunOptions() if options is None else options
        if not isinstance(options, RunOptions):
            raise ReaderError("invalid_options")
        options.validate()
        data_dir = Path(data_dir)
    except ReaderError as error:
        return _result("failed", error.code)
    except (TypeError, ValueError):
        return _result("failed", "invalid_request")

    lock = ProfileLock(data_dir / "profile.lock")
    store = browser = coordinator = None
    previous_run_id = None
    started = False
    result = None
    error_reason = None
    try:
        lock.acquire()
        store = Store(data_dir / "reader.sqlite3")
        now = clock()
        # Owning the profile proves that any saved active run has lost its owner,
        # including when this activation is subsequently skipped by a gate.
        store.interrupt_unfinished(now)
        if not store.register_trigger(trigger_id, now):
            result = _result("skipped", "duplicate_trigger")
        else:
            restriction = store.restriction(now)
            if restriction:
                result = _result(
                    "skipped",
                    "clock_rollback" if restriction["clock_rollback"] else "cooldown_active",
                )
            elif store.identity() is None:
                result = _result("skipped", "identity_unknown")
            elif store.active_today(now) >= options.daily_budget_seconds:
                result = _result("skipped", "daily_budget")
            else:
                previous = store.latest_run()
                previous_run_id = previous["id"] if previous else None
                browser = browser_factory(
                    data_dir / "browser-profile",
                    channel=channel,
                    executable_path=executable_path,
                    headless=headless,
                )
                coordinator = Coordinator(
                    store, browser, clock=clock, monotonic=monotonic, allow_recovery=False
                )
                started = True
                await coordinator.command("start", {"options": asdict(options)})
                await coordinator.wait_finished()
    except ReaderError as error:
        if error.code == "profile_locked":
            result = _result("skipped", "profile_locked")
        else:
            error_reason = error.code
    except Exception:
        error_reason = "internal_error"
    finally:
        run, cleanup_failed = await _finish_cleanup(
            _cleanup(coordinator, browser, store, lock, started, previous_run_id)
        )

    run_id = run["id"] if run else None
    if cleanup_failed:
        return _result("failed", "internal_error", run_id)
    if error_reason and error_reason not in {"deadline", "daily_budget", "post_budget"}:
        return _result("failed", error_reason, run_id)
    if run:
        return _result(
            "completed" if run["state"] == "completed" else "failed",
            run["reason"] or error_reason or "interrupted",
            run_id,
        )
    return result or _result("failed", error_reason or "internal_error")
