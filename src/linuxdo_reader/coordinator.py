"""Finite single-worker control, with cancellation ahead of browser actions."""

import asyncio
import time
from dataclasses import asdict, fields

from .adapter import summary_delta
from .models import Evidence, Identity, ReaderError, RunOptions

ACTIVE_STATES = frozenset({"reading", "settling", "resting", "recovering", "diagnosing"})
RESUMABLE = frozenset({"paused", "interrupted", "uncertain", "needs_user", "cooldown"})


class Coordinator:
    def __init__(self, store, browser, *, clock=time.time, monotonic=time.monotonic):
        self.store = store
        self.browser = browser
        self.clock = clock
        self.monotonic = monotonic
        self.store.interrupt_unfinished(clock())
        self._run = store.latest_run()
        self._generation = 0
        self._stop_epoch = 0
        self._task = None
        self._operation = None
        self._control_lock = asyncio.Lock()
        self._halt_lock = asyncio.Lock()
        self._closed = False
        self._adapter_validated = False
        summaries = store.summaries()
        self._last_summary = summaries[-1]["fetched_at"] if summaries else None
        self._options = RunOptions()
        self._deadline_mono = 0.0
        self._account_at = None
        self._since_rest = 0.0
        self._pending = {}
        self._current_topic = None

    def _refresh_run(self):
        if self._run:
            self._run = self.store.run(self._run["id"])
        return self._run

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
            and self._run["mode"] == "reading"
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
        if not isinstance(event, Evidence) or self._closed:
            return
        if event.kind == "restriction":
            self.store.restrict(
                event.reason or "response_unsupported", self.clock(), event.wait_seconds
            )
        if (
            generation != self._generation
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
            await self._halt(
                event.reason or "response_unsupported", target, cleanup=event.reason != "challenge"
            )
        elif event.kind in {"network_error", "uncertain"}:
            await self._halt(event.reason or "response_unsupported", "uncertain")
        elif event.kind == "visibility" and event.visibility != "visible":
            await self._halt("visibility_hidden", "paused")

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

    async def command(self, action, payload=None):
        if action in {"stop", "pause", "close"}:
            if action == "pause" and not self._run:
                raise ReaderError("not_running")
            await self._halt(
                "user_pause" if action == "pause" else "user_stop",
                "paused" if action == "pause" else "stopped",
            )
            if action == "close":
                try:
                    await asyncio.wait_for(self.browser.close(), timeout=5)
                except Exception:
                    self._set_state("needs_user", "manual_close_required")
            return self.status()
        if self._control_lock.locked():
            raise ReaderError("busy")
        async with self._control_lock:
            self._operation = asyncio.current_task()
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
                if self._busy():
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
                elif action in {"diagnostic_refresh", "diagnostic_new_tab", "diagnostic_restart"}:
                    if not self.browser.is_open:
                        raise ReaderError("browser_closed")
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
                if self._run and self._run["state"] in ACTIVE_STATES and not self._busy():
                    target = (
                        "completed"
                        if error.code in {"deadline", "daily_budget", "post_budget"}
                        else "needs_user"
                    )
                    await self._halt(error.code, target)
                raise
            finally:
                if self._operation is asyncio.current_task():
                    self._operation = None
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
        self._deadline_mono = self.monotonic() + max(0, self._run["deadline"] - self.clock())
        self._account_at = None
        self._since_rest = self._run["active_seconds"] % options.rest_after_seconds
        self._pending = {}
        self._current_topic = None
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
                await asyncio.sleep(min(0.2, max(0.001, self._remaining())))
            await self._halt("deadline", "completed", cleanup=False)
        except asyncio.CancelledError:
            pass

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
            unresolved = sorted(set(records["observed"]) - set(records["acknowledged"]))
            observed = records["observed"]
            next_post = (
                unresolved[0].post_number
                if unresolved
                else (observed[-1].post_number if observed else 1)
            )
            self.store.checkpoint(self._run["id"], self._current_topic, next_post, state)

    async def _read(self, generation):
        try:
            for topic in self.store.queue(self._run["id"]):
                if topic["state"] in {"completed", "skipped"}:
                    continue
                self._eligible(generation)
                self._current_topic = topic["topic_id"]
                self._pending = {}
                await self._verify_identity(generation)
                await self._call(
                    self.browser.open_topic,
                    topic["topic_id"],
                    topic["next_post"],
                    generation=generation,
                    timeout=min(15, self._remaining()),
                )
                self._account_at = self.monotonic()
                self._set_state("reading")
                settled_at = None
                while True:
                    self._eligible(generation)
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
                    for post in snapshot.unread_posts:
                        if post not in ack:
                            self._pending.setdefault(post, self.monotonic())
                    self._pending = {
                        post: at for post, at in self._pending.items() if post not in ack
                    }
                    self._checkpoint()
                    if self._pending and self.monotonic() - min(self._pending.values()) >= 30:
                        await self._uncertain()
                        return
                    if snapshot.at_bottom:
                        self._set_state("settling")
                        if settled_at is None:
                            settled_at = self.monotonic()
                        if (
                            snapshot.stream_complete
                            and not self._pending
                            and snapshot.visible_posts
                        ):
                            self._checkpoint("completed")
                            break
                        if self.monotonic() - settled_at >= 30:
                            await self._uncertain()
                            return
                        await self._wait(min(1, self._options.dwell_seconds), generation)
                        continue
                    if self._since_rest >= self._options.rest_after_seconds:
                        await self._blank()
                        self._account()
                        self._check_generation(generation)
                        self._set_state("resting")
                        await self._wait(self._options.rest_seconds, generation)
                        self._since_rest = 0
                        self._eligible(generation)
                        await self._verify_identity(generation)
                        checkpoint = next(
                            row
                            for row in self.store.queue(self._run["id"])
                            if row["topic_id"] == self._current_topic
                        )
                        await self._call(
                            self.browser.open_topic,
                            self._current_topic,
                            checkpoint["next_post"],
                            generation=generation,
                        )
                        self._account_at = self.monotonic()
                        self._set_state("reading")
                    await self._wait(self._options.dwell_seconds, generation)
                    self._eligible(generation)
                    await self._call(self.browser.scroll, generation=generation)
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
        self._eligible(generation)
        if not self.browser.process_exited():
            await self._halt("browser_disconnected", "needs_user")
            return False
        if not self.store.consume_restart(self._run["id"]):
            await self._halt("recovery_exhausted", "needs_user")
            return False
        self._checkpoint()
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
        if self.browser.is_open:
            await asyncio.wait_for(self.browser.blank(), timeout=5)

    async def _halt(self, reason, target, *, cleanup=True):
        async with self._halt_lock:
            self._account()
            self._stop_epoch += 1
            self._generation += 1
            self.browser.set_sink(None)
            current = asyncio.current_task()
            tasks = {
                task
                for task in (self._task, self._operation)
                if task is not None and task is not current and not task.done()
            }
            for task in tasks:
                task.cancel()
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=1)
                if pending:
                    target, reason = "needs_user", "manual_close_required"
            self._checkpoint("uncertain" if target == "uncertain" else "partial")
            if target == "stopped":
                self._set_state("stopping", reason)
            if cleanup and self._run and self._run["mode"] == "reading":
                try:
                    await self._blank()
                except Exception:
                    target, reason = "needs_user", "manual_close_required"
            self._account_at = None
            self._set_state(target, reason)

    async def shutdown(self):
        if self._closed:
            return
        if (
            self._busy()
            or (self._run and self._run["state"] in ACTIVE_STATES)
            or (self._operation and not self._operation.done())
        ):
            await self._halt("interrupted", "interrupted")
        else:
            self._generation += 1
            self.browser.set_sink(None)
        self._closed = True
        try:
            await asyncio.wait_for(self.browser.close(), timeout=5)
        except Exception:
            self._set_state("needs_user", "manual_close_required")
