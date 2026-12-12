import asyncio
import time

from daily_checkin.reader.models import Evidence, Identity, PageSnapshot, Topic


class FakeClock:
    def __init__(self):
        self.now = 1_800_000_000.0
        self.mono = 100.0
        self._started = time.monotonic()

    def time(self):
        return self.now

    def monotonic(self):
        return self.mono + time.monotonic() - self._started

    def advance(self, seconds):
        self.now += seconds
        self.mono += seconds


class FakeBrowser:
    def __init__(self, clock=None):
        self.clock = clock
        self.is_open = False
        self.calls = []
        self.sink = None
        self.user = Identity(7, "reader")
        self.topic_list = [Topic(42, 1, 3)]
        self.visible = (1,)
        self.unread = ()
        self.bottom = False
        self.complete = False
        self.visibility = "visible"
        self.marker_supported = True
        self.exited = False
        self.fail_blank = False
        self.fail_restart = False
        self.block_topics = None
        self.block_open = None
        self.snapshot_clock_advance = 0
        self.topic_id = 42

    def set_sink(self, sink):
        self.sink = sink

    async def emit(self, event):
        if self.sink:
            await self.sink(event)

    async def open_login(self):
        self.calls.append("login")
        if self.block_open:
            await self.block_open.wait()
        self.is_open = True

    async def identity(self):
        self.calls.append("identity")
        return self.user

    async def topics(self, options):
        self.calls.append("topics")
        if self.block_topics:
            await self.block_topics.wait()
        return self.topic_list

    async def open_topic(self, topic_id, post_number=1):
        self.calls.append(("topic", topic_id, post_number))
        self.topic_id = topic_id

    async def snapshot(self):
        self.calls.append("snapshot")
        if self.clock and self.snapshot_clock_advance:
            self.clock.advance(self.snapshot_clock_advance)
        if self.exited:
            raise ConnectionError("secret_transport_message")
        return PageSnapshot(
            self.topic_id,
            self.visible,
            self.unread,
            self.marker_supported,
            self.bottom,
            self.complete,
            self.visibility,
            self.user,
        )

    async def scroll(self):
        self.calls.append("scroll")

    async def blank(self):
        self.calls.append("blank")
        if self.fail_blank:
            raise RuntimeError("secret_cleanup_failure")

    async def close(self):
        self.calls.append("close")
        self.is_open = False

    async def summary(self, identity, now):
        self.calls.append("summary")
        return {
            "user_id": identity.user_id,
            "origin": identity.origin,
            "fetched_at": now,
            "window": "lifetime",
            "metrics": {"posts_read_count": 9},
        }

    def process_exited(self):
        return self.exited

    async def restart(self):
        self.calls.append("restart")
        if self.fail_restart:
            raise RuntimeError("secret_restart_failure")
        self.exited = False
        self.is_open = True

    async def diagnostic_action(self, action):
        self.calls.append(("diagnostic", action))

    def ack(self, posts=(1,)):
        return Evidence("acknowledged", self.clock.time() if self.clock else time.time(), 42, posts)


async def eventually(predicate, timeout=2):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition did not converge")
        await asyncio.sleep(0.01)
