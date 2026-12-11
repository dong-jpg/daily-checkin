"""Finite single-worker control, with cancellation ahead of browser actions."""

import asyncio
import time
from dataclasses import asdict, fields

from .adapter import summary_delta
from .models import Evidence, Identity, ReaderError, RunOptions

ACTIVE_STATES = frozenset({"reading", "settling", "resting", "recovering", "diagnosing"})
RESUMABLE = frozenset({"paused", "interrupted", "uncertain", "needs_user", "cooldown"})
DIAGNOSTIC_ACTIONS = frozenset(
    {"diagnostic_refresh", "diagnostic_new_tab", "diagnostic_restart"}
)


class Coordinator:
    def __init__(
        self, store, browser, *, clock=time.time, monotonic=time.monotonic, allow_recovery=True
    ):
        self.store = store
        self.browser = browser
        self.clock = clock
        self.monotonic = monotonic
        self._allow_recovery = allow_recovery
        self.store.interrupt_unfinished(clock())
        self._run = store.latest_run()
        self._generation = 0
        self._stop_epoch = 0
        self._task = None
        self._operation = None
        self._operation_done = None
        self._control_lock = asyncio.Lock()
        self._diagnostic_lock = asyncio.Lock()
        self._halt_task = None
        self._halt_targets = set()
        self._close_requested = False
        self._closed = False
        self._adapter_validated = False
        self._diagnostic_visibility = None
        summaries = store.summaries()
        self._last_summary = summaries[-1]["fetched_at"] if summaries else None
        self._options = RunOptions()
        self._deadline_mono = 0.0
        self._deadline_run_id = None
        self._account_at = None
        self._since_rest = 0.0
        self._observing_seconds = 0.0
        self._pending = {}
        self._current_topic = None
        self._attach(None, self._generation)

    def _refresh_run(self):
        if self._run:
            self._run = self.store.run(self._run["id"])
        return self._run

    async def wait_finished(self):
        """Wait for the current task and its cleanup without cancelling either."""
        run_id = self._run["id"] if self._run else None
        task = self._task
        if task is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # An explicit stop can cancel a task before its coroutine starts.
                # Cancellation of this waiter still belongs to its caller.
                if asyncio.current_task().cancelling() or not task.cancelled():
                    raise
        if self._halt_task is not None:
            await asyncio.shield(self._halt_task)
        return self.store.run(run_id) if run_id is not None else None

    def status(self):
        run = self._refresh_run()
        identity = self.store.identity()
        restriction = self.store.restriction(self.clock())
        sets = self.store.post_sets(run["id"]) if run else {}
        summaries = self.store.summaries()
        return {
            "identity": asdict(identity) if identity else None,
            "run": run,
            "restriction": restriction,
            "counts": {
                "observed": len(sets.get("observed", [])),
                "acknowledged": len(sets.get("acknowledged", [])),
                "uncertain": len(
                    set(sets.get("uncertain", [])) - set(sets.get("acknowledged", []))
                ),
            },
            "summary": summaries[-1] if summaries else None,
            "account_delta": summary_delta(*summaries) if len(summaries) == 2 else None,
            "browser_open": self.browser.is_open,
            "adapter_validated": self._adapter_validated,
            "active_today": self.store.active_today(self.clock()),
            "events": self.store.export_events()[-50:],
        }

    def _access_gate(self):
        if self._closed:
            raise ReaderError("not_running")
        restriction = self.store.restriction(self.clock())
        if restriction:
            raise ReaderError(
                "clock_rollback" if restriction["clock_rollback"] else "cooldown_active"
            )

    def _check_generation(self, generation):
        if generation != self._generation or self._closed:
            raise asyncio.CancelledError

    def _remaining(self):
        if not self._run:
            return 0.0
        return min(self._run["deadline"] - self.clock(), self._deadline_mono - self.monotonic())

    def _eligible(self, generation):
        self._check_generation(generation)
        self._access_gate()
        if self._remaining() <= 0:
            raise ReaderError("deadline")
        if self.store.active_today(self.clock()) >= self._options.daily_budget_seconds:
            raise ReaderError("daily_budget")
        if self._options.max_posts is not None:
            acknowledged = self.store.post_sets(self._run["id"])["acknowledged"]
            if len(acknowledged) >= self._options.max_posts:
                raise ReaderError("post_budget")

    def _set_state(self, state, reason=None):
        if self._run:
            self.store.update_run(self._run["id"], state=state, reason=reason)
            self._refresh_run()

    async def _call(self, function, *args, generation=None, timeout=15):
        self._access_gate()
        if generation is not None:
            self._check_generation(generation)
        bounded_run = (
            self._run
            and self._run["state"] in ACTIVE_STATES
            and self._deadline_mono > 0
        )
        if bounded_run:
            if self._remaining() <= 0:
                raise ReaderError("deadline")
            timeout = min(timeout, self._remaining())
        try:
            result = await asyncio.wait_for(function(*args), timeout=timeout)
        except TimeoutError:
            raise ReaderError(
                "deadline" if bounded_run and self._remaining() <= 0 else "browser_unresponsive"
            ) from None
        if generation is not None:
            self._check_generation(generation)
        self._access_gate()
        if bounded_run and self._remaining() <= 0:
            raise ReaderError("deadline")
        return result

    async def _verify_identity(self, generation, *, bind=False):
        if not self.browser.is_open:
            raise ReaderError("needs_login")
        user = await self._call(self.browser.identity, generation=generation)
        if not isinstance(user, Identity):
            raise ReaderError("identity_unknown")
        existing = self.store.identity()
        if existing is None and not bind:
            raise ReaderError("identity_unknown")
        self.store.bind_identity(user)
        return user

    def _attach(self, run_id, generation):
        async def sink(event):
            await self._observe(event, run_id, generation)

        self.browser.set_sink(sink)

    async def on_evidence(self, event):
        await self._observe(event, self._run["id"] if self._run else None, self._generation)

    async def _observe(self, event, run_id, generation):
        if not isinstance(event, Evidence) or (self._closed and not self._halting()):
            return
        if event.kind == "restriction":
            # Shutdown gates controls first, but close still drains known restrictions.
            self.store.restrict(
                event.reason or "response_unsupported", self.clock(), event.wait_seconds
            )
        if (
            self._closed
            or generation != self._generation
            or not self._run
            or run_id != self._run["id"]
            or self._run["state"] not in ACTIVE_STATES
        ):
            return
        identity = self.store.identity()
        if identity:
            self.store.record(run_id, identity, event)
        if event.kind == "restriction":
            target = "cooldown" if event.reason == "rate_limited" else "needs_user"
            self._request_halt(
                event.reason or "response_unsupported", target, cleanup=event.reason != "challenge"
            )
        elif event.kind in {"network_error", "uncertain"}:
            self._request_halt(event.reason or "response_unsupported", "uncertain")
        elif event.kind == "visibility" and event.visibility != "visible":
            self._request_halt("visibility_hidden", "paused")

    @staticmethod
    def _parse_options(payload):
        if not isinstance(payload, dict) or set(payload) - {"options"}:
            raise ReaderError("invalid_options")
        values = payload.get("options", {})
        if not isinstance(values, dict) or set(values) - {
            field.name for field in fields(RunOptions)
        }:
            raise ReaderError("invalid_options")
        values = dict(values)
        if "category_ids" in values:
            if not isinstance(values["category_ids"], (tuple, list)):
                raise ReaderError("invalid_options")
            values["category_ids"] = tuple(values["category_ids"])
        options = RunOptions(**values)
        options.validate()
        return options

    def _busy(self):
        return self._task is not None and not self._task.done()

    def _halting(self):
        return self._halt_task is not None and not self._halt_task.done()

    async def command(self, action, payload=None):
        if action in {"stop", "pause", "close"}:
            if action == "pause" and not self._run:
                raise ReaderError("not_running")
            await self._halt(
                "user_pause" if action == "pause" else "user_stop",
                "paused" if action == "pause" else "stopped",
                close=action == "close",
            )
            return self.status()
        if self._control_lock.locked() or self._halting():
            raise ReaderError("busy")
        async with self._control_lock:
            self._operation = asyncio.current_task()
            operation_done = asyncio.get_running_loop().create_future()
            self._operation_done = operation_done
            generation = self._generation
            stop_epoch = self._stop_epoch
            try:
                if action == "recheck":
                    if self._busy():
                        raise ReaderError("busy")
                    self.store.clear_restriction(self.clock(), explicit=True)
                    if self.browser.is_open:
                        await self._verify_identity(generation)
                        if self._run and self._run["state"] in RESUMABLE:
                            self._set_state("paused", "user_pause")
                    return self.status()
                self._access_gate()
                passive_control = (
                    action in DIAGNOSTIC_ACTIONS
                    and self._run
                    and self._run["state"] == "diagnosing"
                )
                if self._busy() and not passive_control:
                    raise ReaderError("busy")
                if action == "login":
                    self._attach(None, generation)
                    await self._call(self.browser.open_login, generation=generation, timeout=30)
                elif action == "bind":
                    await self._verify_identity(generation, bind=True)
                elif action in {"start", "diagnose"}:
                    await self._start(action, payload or {}, generation)
                elif action == "resume":
                    await self._resume(generation)
                elif action == "refresh_summary":
                    await self._summary(generation)
                elif action in DIAGNOSTIC_ACTIONS:
                    if not self.browser.is_open:
                        raise ReaderError("browser_closed")
                    async with self._diagnostic_lock:
                        self._adapter_validated = False
                        await self._call(
                            self.browser.diagnostic_action,
                            action.removeprefix("diagnostic_"),
                            generation=generation,
                            timeout=30,
                        )
                        await self._verify_identity(generation)
                else:
                    raise ReaderError("invalid_action")
            except asyncio.CancelledError:
                # A user stop can cancel an in-flight control operation without reviving it.
                if not self._closed and self._stop_epoch != stop_epoch:
                    return self.status()
                raise
            except ReaderError as error:
                if (
                    self._run and self._run["state"] in ACTIVE_STATES
                    and (
                        not self._busy()
                        or (action in DIAGNOSTIC_ACTIONS and self._run["state"] == "diagnosing")
                    )
                ):
                    if self._run["state"] == "diagnosing":
                        self._adapter_validated = False
                    target = (
                        "completed"
                        if error.code in {"deadline", "daily_budget", "post_budget"}
                        else "needs_user"
                    )
                    await self._halt(error.code, target)
                raise
            finally:
                if not operation_done.done():
                    operation_done.set_result(None)
                if self._operation is asyncio.current_task():
                    self._operation = None
                    self._operation_done = None
        return self.status()

    async def _start(self, action, payload, generation):
        diagnostic = action == "diagnose"
        options = RunOptions() if diagnostic else self._parse_options(payload)
        if not diagnostic and self.store.active_today(self.clock()) >= options.daily_budget_seconds:
            raise ReaderError("daily_budget")
        if self.store.identity() is None:
            raise ReaderError("identity_unknown")
        if not self.browser.is_open:
            if diagnostic:
                raise ReaderError("browser_closed")
            await self._call(self.browser.open_login, generation=generation, timeout=30)
        await self._verify_identity(generation)
        self._run = self.store.create_run(
            "diagnosing" if diagnostic else "reading", options, self.clock()
        )
        self._activate(options)
        generation = self._generation
        if diagnostic:
            self._adapter_validated = False
            self._task = asyncio.create_task(self._diagnose(generation))
        else:
            topics = await self._call(self.browser.topics, options, generation=generation)
            self.store.set_queue(self._run["id"], topics[:100])
            await self._try_summary(generation)
            self._check_generation(generation)
            self._task = asyncio.create_task(self._read(generation))

    def _activate(self, options):
        self._generation += 1
        self._options = options
        remaining = min(options.max_run_seconds, max(0, self._run["deadline"] - self.clock()))
        deadline_mono = self.monotonic() + remaining
        if self._deadline_run_id == self._run["id"]:
            deadline_mono = min(deadline_mono, self._deadline_mono)
        self._deadline_mono = deadline_mono
        self._deadline_run_id = self._run["id"]
        self._account_at = None
        self._since_rest = self._run["active_seconds"] % options.rest_after_seconds
        self._observing_seconds = 0.0
        self._pending = {}
        self._current_topic = None
        self._diagnostic_visibility = None
        self._attach(self._run["id"], self._generation)

    async def _resume(self, generation):
        run = self._refresh_run()
        if not run or run["state"] not in RESUMABLE or run["mode"] != "reading":
            raise ReaderError("not_running")
        if run["deadline"] <= self.clock():
            raise ReaderError("deadline")
        options = self._parse_options({"options": run["options"]})
        if self.store.active_today(self.clock()) >= options.daily_budget_seconds:
            raise ReaderError("daily_budget")
        if not self.browser.is_open:
            await self._call(self.browser.open_login, generation=generation, timeout=30)
        await self._verify_identity(generation)
        self._activate(options)
        self._set_state("reading")
        self._task = asyncio.create_task(self._read(self._generation))

    async def _summary(self, generation):
        if self._last_summary is not None and self.clock() - self._last_summary < 60:
            raise ReaderError("summary_throttled")
        user = await self._verify_identity(generation)
        self._last_summary = self.clock()
        summary = await self._call(self.browser.summary, user, self.clock(), generation=generation)
        self.store.save_summary(summary)

    async def _try_summary(self, generation):
        if self._last_summary is not None and self.clock() - self._last_summary < 60:
            return
        try:
            await self._summary(generation)
        except ReaderError as error:
            if error.code not in {
                "summary_throttled",
                "summary_unavailable",
                "adapter_unsupported",
            }:
                raise

    def _account(self):
        now = self.monotonic()
        if (
            self._account_at is not None
            and self._run
            and self._run["state"] in {"reading", "settling"}
        ):
            elapsed = max(0.0, min(now, self._deadline_mono) - self._account_at)
            if elapsed:
                self.store.add_active(elapsed, self.clock())
                active = self.store.run(self._run["id"])["active_seconds"] + elapsed
                self.store.update_run(self._run["id"], active_seconds=active)
                self._since_rest += elapsed
                self._observing_seconds += elapsed
        self._account_at = now

    async def _wait(self, seconds, generation):
        target = self.monotonic() + seconds
        while self.monotonic() < target:
            self._eligible(generation)
            await asyncio.sleep(
                min(0.1, max(0.001, target - self.monotonic()), max(0.001, self._remaining()))
            )
            self._account()

    async def _diagnose(self, generation):
        try:
            while self._remaining() > 0:
                self._check_generation(generation)
                self._access_gate()
                async with self._diagnostic_lock:
                    try:
                        snapshot = await self._call(
                            self.browser.snapshot, generation=generation, timeout=2
                        )
                    except (ReaderError, ConnectionError):
                        self._adapter_validated = False
                        raise
                    else:
                        identity = self.store.identity()
                        if identity is None or snapshot.identity is None:
                            self._adapter_validated = False
                            raise ReaderError("identity_unknown")
                        if (snapshot.identity.user_id, snapshot.identity.origin) != (
                            identity.user_id, identity.origin
                        ):
                            self._adapter_validated = False
                            raise ReaderError("identity_mismatch")
                        self._adapter_validated = bool(
                            snapshot.topic_id is not None
                            and snapshot.marker_supported
                            and snapshot.visible_posts
                            and snapshot.visibility == "visible"
                        )
                        self._record_diagnostic_snapshot(snapshot, identity, generation)
                await asyncio.sleep(min(0.5, max(0.001, self._remaining())))
            await self._halt("deadline", "completed", cleanup=False)
        except asyncio.CancelledError:
            pass
        except ReaderError as error:
            await self._halt(error.code, "needs_user", cleanup=False)
        except ConnectionError:
            await self._halt("browser_disconnected", "needs_user", cleanup=False)

    def _record_diagnostic_snapshot(self, snapshot, identity, generation):
        self._check_generation(generation)
        run_id = self._run["id"]
        if snapshot.visibility != self._diagnostic_visibility:
            self.store.record(
                run_id, identity,
                Evidence("visibility", self.clock(), visibility=snapshot.visibility),
            )
            self._diagnostic_visibility = snapshot.visibility
        if snapshot.topic_id is None or snapshot.visibility != "visible":
            return
        records = self.store.post_sets(run_id, snapshot.topic_id)
        visible = set(snapshot.visible_posts)
        observed = visible - {key.post_number for key in records["observed"]}
        if observed:
            self.store.record(
                run_id, identity,
                Evidence("observed", self.clock(), snapshot.topic_id, tuple(sorted(observed))),
            )
        if snapshot.marker_supported:
            known = {key.post_number for key in records["uncertain"] + records["acknowledged"]}
            required = (set(snapshot.unread_posts) & visible) - known
            if required:
                self.store.record(
                    run_id, identity,
                    Evidence(
                        "uncertain", self.clock(), snapshot.topic_id, tuple(sorted(required)),
                        reason="reading_uncertain",
                    ),
                )

    def _checkpoint(self, state="partial"):
        if self._run and self._current_topic:
            saved = next(
                (
                    row
                    for row in self.store.queue(self._run["id"])
                    if row["topic_id"] == self._current_topic
                ),
                None,
            )
            if saved and saved["state"] == "completed" and state != "completed":
                return
            records = self.store.post_sets(self._run["id"], self._current_topic)
            unresolved = sorted(set(records["uncertain"]) - set(records["acknowledged"]))
            observed = records["observed"]
            next_post = (
                unresolved[0].post_number
                if unresolved
                else (observed[-1].post_number if observed else 1)
            )
            self.store.checkpoint(self._run["id"], self._current_topic, next_post, state)

    async def _rest_if_due(self, generation, *, reopen):
        if self._since_rest < self._options.rest_after_seconds:
            return False
        self._eligible(generation)
        self._checkpoint()
        await self._blank()
        self._account()
        self._check_generation(generation)
        previous_state = self._run["state"]
        self._set_state("resting")
        self._account_at = None
        await self._wait(self._options.rest_seconds, generation)
        self._since_rest = 0
        self._eligible(generation)
        if reopen:
            checkpoint = next(
                row
                for row in self.store.queue(self._run["id"])
                if row["topic_id"] == self._current_topic
            )
            await self._navigate_topic(generation, checkpoint)
        self._account_at = self.monotonic() if reopen else None
        self._set_state(previous_state)
        return True

    async def _navigate_topic(self, generation, topic):
        try:
            await self._verify_identity(generation)
            await self._call(
                self.browser.open_topic,
                topic["topic_id"],
                topic["next_post"],
                generation=generation,
            )
        except (ReaderError, ConnectionError, TimeoutError):
            if not self.browser.process_exited():
                raise
            if not await self._recover(generation, topic):
                raise asyncio.CancelledError

    async def _read(self, generation):
        try:
            for topic in self.store.queue(self._run["id"]):
                if topic["state"] in {"completed", "skipped"}:
                    continue
                self._eligible(generation)
                await self._rest_if_due(generation, reopen=False)
                self._current_topic = topic["topic_id"]
                records = self.store.post_sets(self._run["id"], self._current_topic)
                self._pending = {
                    key.post_number: self._observing_seconds
                    for key in set(records["uncertain"]) - set(records["acknowledged"])
                }
                await self._navigate_topic(generation, topic)
                self._account()
                self._set_state("reading")
                settled_at = None
                while True:
                    self._eligible(generation)
                    await self._rest_if_due(generation, reopen=True)
                    try:
                        snapshot = await self._call(
                            self.browser.snapshot,
                            generation=generation,
                            timeout=min(10, self._remaining()),
                        )
                    except (ReaderError, ConnectionError, TimeoutError):
                        if await self._recover(generation, topic):
                            continue
                        return
                    self._account()
                    self._eligible(generation)
                    if snapshot.identity is None:
                        raise ReaderError("identity_unknown")
                    if snapshot.identity.user_id != self.store.identity().user_id:
                        raise ReaderError("identity_mismatch")
                    if snapshot.visibility != "visible":
                        await self._halt("visibility_hidden", "paused")
                        return
                    if snapshot.topic_id != topic["topic_id"] or not snapshot.marker_supported:
                        await self._halt("marker_unsupported", "uncertain")
                        return
                    self._adapter_validated = True
                    self.store.record(
                        self._run["id"],
                        snapshot.identity,
                        Evidence(
                            "observed", self.clock(), snapshot.topic_id, snapshot.visible_posts
                        ),
                    )
                    ack = {
                        key.post_number
                        for key in self.store.post_sets(self._run["id"], snapshot.topic_id)[
                            "acknowledged"
                        ]
                    }
                    newly_pending = set(snapshot.unread_posts) - ack - self._pending.keys()
                    if newly_pending:
                        # Persist required acknowledgements before optimistic markers disappear.
                        self.store.record(
                            self._run["id"],
                            snapshot.identity,
                            Evidence(
                                "uncertain",
                                self.clock(),
                                snapshot.topic_id,
                                tuple(sorted(newly_pending)),
                                reason="reading_uncertain",
                            ),
                        )
                    for post in newly_pending:
                        self._pending[post] = self._observing_seconds
                    self._pending = {
                        post: at for post, at in self._pending.items() if post not in ack
                    }
                    self._checkpoint()
                    if (
                        self._pending
                        and self._observing_seconds - min(self._pending.values()) >= 30
                    ):
                        await self._uncertain()
                        return
                    if snapshot.at_bottom:
                        self._set_state("settling")
                        if settled_at is None:
                            settled_at = self._observing_seconds
                        if (
                            snapshot.stream_complete
                            and not self._pending
                            and snapshot.visible_posts
                        ):
                            self._checkpoint("completed")
                            break
                        if self._observing_seconds - settled_at >= 30:
                            await self._uncertain()
                            return
                        await self._wait(min(1, self._options.dwell_seconds), generation)
                        continue
                    await self._wait(self._options.dwell_seconds, generation)
                    self._eligible(generation)
                    if await self._rest_if_due(generation, reopen=True):
                        continue
                    try:
                        await self._call(self.browser.scroll, generation=generation)
                    except (ReaderError, ConnectionError, TimeoutError):
                        if not self.browser.process_exited():
                            raise
                        if not await self._recover(generation, topic):
                            return
            if self._remaining() > 0:
                await self._try_summary(generation)
            await self._halt("queue_empty", "completed")
        except asyncio.CancelledError:
            pass
        except ReaderError as error:
            target = (
                "completed"
                if error.code in {"deadline", "daily_budget", "post_budget"}
                else "needs_user"
            )
            await self._halt(error.code, target)
        except Exception:
            await self._halt("network_error", "needs_user")

    async def _uncertain(self):
        if self._pending:
            self.store.record(
                self._run["id"],
                self.store.identity(),
                Evidence(
                    "uncertain",
                    self.clock(),
                    self._current_topic,
                    tuple(sorted(self._pending)),
                    reason="reading_uncertain",
                ),
            )
        self._checkpoint("uncertain")
        await self._halt("reading_uncertain", "uncertain")

    async def _recover(self, generation, topic):
        self._account()
        self._eligible(generation)
        if not self._allow_recovery or not self.browser.process_exited():
            await self._halt("browser_disconnected", "needs_user")
            return False
        if not self.store.consume_restart(self._run["id"]):
            await self._halt("recovery_exhausted", "needs_user")
            return False
        self._checkpoint()
        self._account_at = None
        self._set_state("recovering")
        try:
            await self._call(
                self.browser.restart, generation=generation, timeout=min(30, self._remaining())
            )
            self._eligible(generation)
            await self._verify_identity(generation)
            checkpoint = next(
                row
                for row in self.store.queue(self._run["id"])
                if row["topic_id"] == topic["topic_id"]
            )
            await self._call(
                self.browser.open_topic,
                topic["topic_id"],
                checkpoint["next_post"],
                generation=generation,
                timeout=min(15, self._remaining()),
            )
            self._account_at = self.monotonic()
            self._set_state("reading")
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._halt("recovery_failed", "needs_user")
            return False

    async def _blank(self):
        # A disconnected control channel does not prove the document is gone.
        await asyncio.wait_for(self.browser.blank(), timeout=5)

    def _request_halt(self, reason, target, *, cleanup=True, close=False):
        if self._halting():
            self._close_requested |= close
            return self._halt_task
        # Invalidate synchronously; cleanup must not be owned by a response callback
        # or a client request that it may need to cancel.
        self._account()
        self._account_at = None
        self._stop_epoch += 1
        self._generation += 1
        self._attach(None, self._generation)
        current = asyncio.current_task()
        tasks = {
            task
            for task in (self._task, self._operation)
            if task is not None and task is not current and not task.done()
        }
        self._halt_targets = tasks
        waits = {
            self._operation_done if task is self._operation else task for task in tasks
        }
        self._checkpoint("uncertain" if target == "uncertain" else "partial")
        if target == "stopped":
            self._set_state("stopping", reason)
        self._close_requested = close
        self._halt_task = asyncio.create_task(
            self._finish_halt(self._run, reason, target, tasks, waits, cleanup)
        )
        return self._halt_task

    async def _finish_halt(self, run, reason, target, tasks, waits, cleanup):
        for task in tasks:
            task.cancel()
        if waits:
            _, pending = await asyncio.wait(waits, timeout=1)
            if pending:
                target, reason = "needs_user", "manual_close_required"
        if cleanup and run and run["mode"] == "reading":
            try:
                await self._blank()
            except Exception:
                target, reason = "needs_user", "manual_close_required"
        if self._close_requested:
            try:
                await asyncio.wait_for(self.browser.close(), timeout=5)
            except Exception:
                target, reason = "needs_user", "manual_close_required"
        if run:
            self.store.update_run(run["id"], state=target, reason=reason)
            self._refresh_run()

    async def _halt(self, reason, target, *, cleanup=True, close=False):
        task = self._request_halt(reason, target, cleanup=cleanup, close=close)
        # A cancelled browser operation can still raise its own error while
        # unwinding. It must exit, not join the cleanup waiting for that exit.
        if asyncio.current_task() not in self._halt_targets:
            await asyncio.shield(task)

    async def shutdown(self):
        if self._closed:
            if self._halting():
                await asyncio.shield(self._halt_task)
            return
        self._closed = True
        if (
            self._halting()
            or self._busy()
            or (self._run and self._run["state"] in ACTIVE_STATES)
            or (self._operation and not self._operation.done())
        ):
            await self._halt("interrupted", "interrupted", close=True)
        else:
            run = self._refresh_run()
            await self._halt(
                run["reason"] if run else "interrupted",
                run["state"] if run else "interrupted",
                cleanup=False,
                close=True,
            )
