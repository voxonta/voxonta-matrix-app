"""What the widget costs when nothing happens.

2026-12-17, the pilot: the whole widget state was one ~620 KB row, locked and
rewritten by every request — the capture poll each second, each Synapse event,
each tick — and every archived meeting asked Synapse and the gateway about
itself once a minute. 1.2 CPU cores between the integration and Postgres, and
~1.4 requests/s to the Synapse adapter, for a room or two in a call.

These tests pin the quiet case down: answers that change nothing write nothing,
and an archived meeting with nothing new costs no request at all.
"""
import asyncio

from conftest import ROOM
from test_widget import ALICE, BOB, finish, setup, start

from voxonta_matrix.widget_store import MemoryWidgetStore


class CountingAccess:
    """Wraps the fake Synapse adapter and counts room snapshots."""

    def __init__(self, inner):
        self.inner = inner
        self.snapshots = 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def snapshot(self, room, now):
        self.snapshots += 1
        return await self.inner.snapshot(room, now)


def test_reading_writes_nothing():
    async def go():
        s = setup()
        await start(s)
        before = s.db.writes
        await s.w.calls_listing()
        await s.w.managed_rooms()
        await s.w.unconfirmed_calls()
        await s.w.status(ROOM, ALICE)
        assert s.db.writes == before

    asyncio.run(go())


def test_a_room_without_a_call_is_not_rewritten_by_the_tick():
    async def go():
        s = setup()
        sid = await start(s)
        await finish(s)
        s.gw.put(sid, "complete", {"01_Executive_Summary.md": ("summary", b"x")})
        for _ in range(3):  # archive, acknowledge, settle
            await s.w.tick()
        before = s.db.writes
        for _ in range(5):
            s.clock.now += 1
            await s.w.tick()
        assert s.db.writes == before

    asyncio.run(go())


def test_an_archived_meeting_with_nothing_new_costs_no_request():
    async def go():
        s = setup()
        s.access = s.w.access = CountingAccess(s.access)
        sid = await start(s)
        await finish(s)
        s.gw.put(sid, "complete", {"01_Executive_Summary.md": ("summary", b"x")})
        for _ in range(3):
            await s.w.collect()
        audiences, acks, snapshots = len(s.gw.audiences), len(s.gw.acked), s.access.snapshots
        writes = s.db.writes
        for _ in range(5):
            s.clock.now += 60
            await s.w.collect()
        assert len(s.gw.audiences) == audiences
        assert len(s.gw.acked) == acks == 1
        assert s.access.snapshots == snapshots
        assert s.db.writes == writes
        # And the result is still there for the people who were in it.
        assert await s.w.result(ROOM, BOB, sid, "summary") == b"x"

    asyncio.run(go())


def test_old_reports_and_commands_are_forgotten():
    async def go():
        s = setup()
        sid = await start(s)
        await s.w.report([{"session_id": sid, "revision": 1, "phase": "transcribing"}])
        assert sid in s.db.meta["reports"]
        assert s.db.meta["commands"]
        s.clock.now += 31 * 86400
        await s.w.tick()
        assert sid not in s.db.meta["reports"]
        assert not s.db.meta["commands"]

    asyncio.run(go())


def test_a_transaction_on_one_room_leaves_the_others_alone():
    async def go():
        db = MemoryWidgetStore()
        async with db.transaction() as state:
            state["rooms"]["!a"] = {"call": None, "meetings": [{"session_id": "m1"}]}
            state["rooms"]["!b"] = {"call": None, "meetings": []}
        async with db.transaction(rooms=["!b"]) as state:
            assert set(state["rooms"]) == {"!b"}
            state["rooms"]["!b"]["call"] = {"session_id": "c"}
        async with db.transaction(meetings=False) as state:
            assert "meetings" not in state["rooms"]["!a"]
            state["rooms"]["!a"]["rtc_live"] = True
        rooms = (await db.read())["rooms"]
        assert rooms["!a"]["meetings"] == [{"session_id": "m1"}]  # kept as they were
        assert rooms["!a"]["rtc_live"] is True
        assert rooms["!b"]["call"] == {"session_id": "c"}

    asyncio.run(go())
