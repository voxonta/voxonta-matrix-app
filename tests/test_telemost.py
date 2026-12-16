"""A Telemost link posted in a served room sends a bot to that meeting.

What the room sees: an answer to the link at once, then whether the bot got in.
What the integration keeps: the meeting, so its results are published in the
room the link came from.
"""
from __future__ import annotations

import asyncio

from conftest import BOT, ROOM, SERVER, Clock, FakeMatrix, make_config, member, room_name

from voxonta_matrix import commands
from voxonta_matrix.integration import TELEMOST_POLL_S, TELEMOST_WATCH_S, Integration
from voxonta_matrix.store import MemoryStore
from voxonta_matrix.telemost import BUSY, LAUNCHED, Launch, Status, link_in

ALICE = f"@alice:{SERVER}"
LINK = "https://telemost.yandex.ru/j/12345678901234"


def message(body: str, *, sender: str = ALICE, event_id: str = "$link",
            msgtype: str = "m.text", **content) -> dict:
    return {"type": "m.room.message", "room_id": ROOM, "sender": sender,
            "event_id": event_id, "content": {"msgtype": msgtype, "body": body, **content}}


class FakeTelemost:
    def __init__(self, outcome: str = LAUNCHED) -> None:
        self.outcome = outcome
        self.launched: list[tuple[str, str]] = []
        self.states: dict[str, Status | None] = {}

    async def launch(self, meeting_url: str, room_id: str) -> Launch:
        self.launched.append((meeting_url, room_id))
        if self.outcome != LAUNCHED:
            return Launch(self.outcome)
        return Launch(LAUNCHED, "sess-1")

    async def status(self, session_id: str) -> Status | None:
        return self.states.get(session_id)


class Setup:
    def __init__(self, telemost: FakeTelemost | None = None) -> None:
        self.clock = Clock()
        self.store = MemoryStore()
        self.matrix = FakeMatrix({ROOM: [room_name("Планёрка"), member(BOT), member(ALICE)]})
        self.telemost = telemost or FakeTelemost()
        self.integration = Integration(make_config(), self.store, self.matrix,
                                       clock=self.clock, telemost=self.telemost)
        self._txn = 0

    async def start(self) -> Setup:
        await self.integration.start()
        return self

    async def send(self, *events: dict) -> None:
        self._txn += 1
        await self.integration.on_transaction(f"txn-{self._txn}", list(events))
        await self.integration.launches_settled()

    async def after(self, seconds: float) -> None:
        self.clock.now += seconds
        await self.integration.reconcile()

    def said(self) -> list[str]:
        return [content["body"] for _, content, _, _ in self.matrix.sent]


def run(coro):
    return asyncio.run(coro)


# ── recognising a link ────────────────────────────────────────────────

def test_a_link_is_found_in_what_people_actually_paste():
    body = f"Созвон тут: {LINK}?utm=calendar, подключайтесь"
    assert link_in(message(body)) == LINK + "?utm=calendar,"[:-1]
    assert link_in(message("https://telemost.360.yandex.ru/j/42")) == \
        "https://telemost.360.yandex.ru/j/42"


def test_notices_edits_and_other_links_are_not_requests():
    assert link_in(message(LINK, msgtype="m.notice")) == ""
    assert link_in(message(LINK, **{"m.relates_to": {"rel_type": "m.replace"}})) == ""
    assert link_in(message("https://example.org/j/42")) == ""


# ── launching ─────────────────────────────────────────────────────────

def test_a_link_sends_a_bot_and_its_meeting_is_kept_for_this_room():
    async def go():
        s = await Setup().start()
        await s.send(message(f"встреча {LINK}"))
        assert s.telemost.launched == [(LINK, ROOM)]
        assert s.said() == [commands.TELEMOST_JOINING]
        _, content, _, _ = s.matrix.sent[0]
        assert content["m.relates_to"]["m.in_reply_to"]["event_id"] == "$link"
        meeting = await s.store.get_meeting("sess-1")
        assert meeting.room_id == ROOM and meeting.room_name == "Планёрка"
    run(go())


def test_the_bots_own_messages_and_a_disabled_launcher_send_nobody():
    async def go():
        s = await Setup().start()
        await s.send(message(LINK, sender=BOT))
        assert s.telemost.launched == []

        off = Setup()
        off.integration.telemost = None
        await off.start()
        await off.send(message(LINK))
        assert off.matrix.sent == []
    run(go())


def test_no_free_bot_is_said_plainly_and_nothing_is_kept():
    async def go():
        s = await Setup(FakeTelemost(BUSY)).start()
        await s.send(message(LINK))
        assert s.said() == [commands.TELEMOST_BUSY]
        assert await s.store.pending_meetings() == []
    run(go())


def test_an_unreachable_launcher_is_said_too():
    async def go():
        s = await Setup(FakeTelemost("unavailable")).start()
        await s.send(message(LINK))
        assert s.said() == [commands.TELEMOST_NOT_SENT]
    run(go())


# ── whether it got in ─────────────────────────────────────────────────

def test_the_room_hears_when_the_bot_is_in_and_collection_is_not_held_back():
    async def go():
        s = await Setup().start()
        await s.send(message(LINK))
        meeting = await s.store.get_meeting("sess-1")
        meeting.misses, meeting.next_try = 2, s.clock.now + 999
        await s.store.save_meeting(meeting)

        s.telemost.states["sess-1"] = Status("joining", False, "")
        await s.after(TELEMOST_POLL_S)
        assert s.said() == [commands.TELEMOST_JOINING]

        s.telemost.states["sess-1"] = Status("in_meeting", False, "")
        await s.after(TELEMOST_POLL_S)
        assert s.said()[-1] == commands.TELEMOST_IN
        assert (await s.store.get_meeting("sess-1")).next_try == 0.0

        await s.after(TELEMOST_POLL_S)  # said once
        assert s.said().count(commands.TELEMOST_IN) == 1
    run(go())


def test_a_bot_that_could_not_get_in_says_why_and_nothing_is_awaited():
    async def go():
        s = await Setup().start()
        await s.send(message(LINK))
        s.telemost.states["sess-1"] = Status("ended", True, "yandex_session_expired")
        await s.after(TELEMOST_POLL_S)
        assert s.said()[-1] == commands.TELEMOST_FAILED.format(
            why=commands.telemost_why("yandex_session_expired"))
        assert (await s.store.get_meeting("sess-1")).done_at is not None
    run(go())


def test_a_launcher_that_cannot_say_is_left_alone_after_a_while():
    async def go():
        s = await Setup().start()
        await s.send(message(LINK))
        await s.after(TELEMOST_WATCH_S + 1)
        assert s.integration._telemost_watch == {}
        assert s.said() == [commands.TELEMOST_JOINING]
        assert (await s.store.get_meeting("sess-1")).done_at is None
    run(go())


# ── rooms run by the widget ───────────────────────────────────────────

class _Widget:
    def __init__(self, rooms: set[str]) -> None:
        self.rooms = rooms

    async def managed_rooms(self) -> set[str]:
        return self.rooms


def test_in_a_widget_room_the_bot_joins_and_acts_on_links_but_not_on_calls():
    async def go():
        s = Setup()
        s.matrix.state = {}
        s.matrix.joined = set()
        s.integration.widget = _Widget({ROOM})
        await s.start()
        await s.send(member(BOT, "invite", sender=ALICE))
        assert ("join", ROOM) in s.matrix.log
        assert ROOM not in s.integration.rooms  # its calls stay the widget's

        await s.send(message(LINK))
        assert s.telemost.launched == [(LINK, ROOM)]
        assert s.said() == [commands.TELEMOST_JOINING]
        assert (await s.store.get_meeting("sess-1")).room_id == ROOM
    run(go())
