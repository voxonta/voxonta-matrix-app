"""The integration's own logic: which rooms it serves, when a call starts and ends.

The same job the Nextcloud app does for Talk, on Matrix:

* a room is served once a local user invites the bot into it, and stops being
  served when the bot is removed. Calls in rooms without the bot — direct calls
  included — are none of its business;
* a call starts with the first live device in the room's call, and ends once
  nobody has been in it for `call_end_grace_s`. A reconnect, or someone moving
  from laptop to phone, briefly leaves the room empty; ending the call there
  would cut the meeting in two;
* each call gets a session id when it starts and keeps it until it ends, across
  restarts of this service. The capture service streams under it;
* the room is told when a call is being transcribed, and nothing is recorded
  until it has been: the bot is invisible in the call, so the message is the
  only way anyone knows. A room administrator can stop it with !без-записи and
  resume it with !запись, for the rest of the call;
* the gateway is told who is in the room — when the call starts and again when
  it ends — so the archive can file the meeting for each of them. Matrix ids as
  they are: matching them to archive accounts is the gateway's job;
* a Yandex Telemost link posted in the room sends a bot to that meeting
  (telemost.py). Its results are published into the same room, like a call's,
  and the room is told whether the bot got in.

The capture service learns all of this from `calls()`, which it polls.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid

import aiohttp

from voxonta_matrix import commands
from voxonta_matrix.commands import command_in, notice
from voxonta_matrix.livekit import capture_token
from voxonta_matrix.matrix import MatrixError
from voxonta_matrix.rooms import Room
from voxonta_matrix.rtc import MAX_STICKY_MS, RTC_MEMBER_TYPES, livekit_room
from voxonta_matrix.store import Call, Meeting
from voxonta_matrix.telemost import BUSY, LAUNCHED, link_in

logger = logging.getLogger(__name__)

# Transactions are remembered for a day: the homeserver retries a failed one
# within minutes, never a day later.
TXN_MEMORY_S = 24 * 3600
# An announcement that cannot be posted is retried every tick, and said in the
# log this often: the call it belongs to is not being recorded meanwhile.
ANNOUNCE_WARN_EVERY_S = 600
# How long telling the gateway who was in a room is retried. After that the
# gateway still has the call's own roster, by name, to go on.
AUDIENCE_RETRY_S = 3600
# A Telemost bot is asked how it is doing this often, and for this long. The
# bot gives up on its own within about four minutes; past the watch, the room
# simply hears nothing more until the results come.
TELEMOST_POLL_S = 10
TELEMOST_WATCH_S = 15 * 60


class TryAgain(Exception):
    """A failure worth another attempt: the transaction is not acknowledged,
    and the homeserver sends it again later. Joining a room the bot was just
    invited to is the case that matters — dropped, the invite is lost for good."""


def _transient(e: Exception) -> bool:
    if isinstance(e, MatrixError):
        return e.status >= 500 or e.status == 429
    return isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError))


class Integration:
    def __init__(self, config, store, matrix, clock=time.time, gateway=None,
                 telemost=None) -> None:
        self.config = config
        self.store = store
        self.matrix = matrix
        self.gateway = gateway
        # The launch API's client, or None when Telemost links are not acted on.
        self.telemost = telemost
        # Links seen in a transaction, launched once it is applied.
        self._telemost_due: list[tuple[str, str, dict, str]] = []
        self._telemost_tasks: set[asyncio.Task] = set()
        # Launches whose bot has not yet got in: session id → watch.
        self._telemost_watch: dict[str, dict] = {}
        self._clock = clock
        self.bot = config.bot_user_id
        self.rooms: dict[str, Room] = {}
        self.calls: dict[str, Call] = {}
        # Rooms that said !без-записи with no call on; it holds their next call.
        self.opt_outs: set[str] = set()
        self._announce_warned: dict[str, float] = {}
        # Who is in each call's room, waiting to be told to the gateway:
        # session id → (people, when it was first due).
        self._audience: dict[str, tuple[list[dict], float]] = {}
        # Transactions and the periodic check both change calls; one at a time.
        self._lock = asyncio.Lock()
        # Set once start() has read the rooms. The listeners are up before
        # that, and a transaction applied to an empty room list would be
        # acknowledged with its events dropped.
        self._ready = asyncio.Event()

    # ── starting up ───────────────────────────────────────────────────

    async def start(self) -> None:
        """Pick up where the last run left off.

        Calls come from the store, rooms from the homeserver. A call that went
        on while this service was down is still running under its old session
        id; one that ended meanwhile is ended after the grace period, as if its
        last device had just left.
        """
        if not self.config.bot_mode_enabled:
            self._ready.set()
            return
        async with self._lock:
            await self.matrix.ensure_bot(self.config.bot_displayname)
            self.calls = {c.room_id: c for c in await self.store.load_calls()}
            self.opt_outs = await self.store.load_opt_outs()
            for room_id in await self.matrix.joined_rooms():
                try:
                    await self._read_room(room_id)
                except TryAgain as e:
                    # Not fatal at start: the room's next event reads it again.
                    logger.warning("could not read room %s: %s", room_id, e.__cause__)
            logger.info("serving %d room(s), %d call(s) live",
                        len(self.rooms), len(self.calls))
            await self._reconcile()
        self._ready.set()

    async def _read_room(self, room_id: str) -> None:
        widget = getattr(self, "widget", None)
        if widget and room_id in await widget.managed_rooms():
            return
        try:
            state = await self.matrix.room_state(room_id)
        except Exception as e:
            if _transient(e):
                raise TryAgain() from e
            logger.warning("could not read room %s: %s", room_id, e)
            return
        room = Room(room_id)
        for event in state:
            room.apply(event)
        # Devices on MatrixRTC's sticky memberships are not in the state. Each
        # lasts an hour at most, so the last hour of the timeline has them all.
        now_ms = int(self._clock() * 1000)
        try:
            recent = await self.matrix.recent_events(room_id, list(RTC_MEMBER_TYPES),
                                                     now_ms - MAX_STICKY_MS)
        except (MatrixError, aiohttp.ClientError, TimeoutError) as e:
            # Served without them: a device still in a call re-announces
            # itself within the hour, and the next to join is seen at once.
            logger.warning("could not read recent call memberships in %s: %s", room_id, e)
            recent = []
        for event in recent:
            room.apply_rtc(event, now_ms)
        self.rooms[room_id] = room

    # ── events from the homeserver ────────────────────────────────────

    async def on_transaction(self, txn_id: str, events: list[dict]) -> None:
        """Apply one transaction, once.

        The homeserver repeats a transaction until it is acknowledged, so the
        same one can arrive twice. Applying state twice is harmless; announcing
        twice would not be, so a seen id is skipped.

        Raises TryAgain, leaving the transaction unacknowledged, when something
        failed that a later attempt can fix. The events before it are applied
        again then, which state allows.

        A call this transaction started is announced before answering, not on
        the next tick: nothing is recorded until the room has been told, and
        waiting for the timer kept a call on 28.10 unrecorded for its first
        4 s — it can be five. The homeserver holds its next transaction for
        that one round trip, and only while a call waits to be announced.
        """
        await self._ready.wait()
        async with self._lock:
            if await self.store.txn_seen(txn_id):
                return
            # A transaction retried after TryAgain finds its links again.
            self._telemost_due = []
            for event in events:
                try:
                    await self._on_event(event)
                except TryAgain:
                    raise
                except Exception:
                    # One bad event must not stall the stream: the homeserver
                    # would retry this transaction forever.
                    logger.exception("could not handle %s in %s",
                                     event.get("type"), event.get("room_id"))
            await self._reconcile()
            now = self._clock()
            await self.store.mark_txn(txn_id, now)
            await self.store.prune_txns(now - TXN_MEMORY_S)
            due, self._telemost_due = self._telemost_due, []
        # In the background: starting a bot takes seconds, and the homeserver
        # must not hold the room's next events for it.
        for launch in due:
            task = asyncio.create_task(self._launch_telemost(*launch))
            self._telemost_tasks.add(task)
            task.add_done_callback(self._telemost_tasks.discard)
        await self._announce()

    async def _on_event(self, event: dict) -> None:
        room_id = event.get("room_id")
        if not room_id:
            return
        if event.get("type") == "m.room.member" and event.get("state_key") == self.bot:
            # Taken in widget rooms too: the widget runs their calls, but the
            # bot can still be invited there to act on Telemost links.
            await self._on_bot_membership(room_id, event)
            return
        widget = getattr(self, "widget", None)
        if widget and room_id in await widget.managed_rooms():
            # The widget's room: its calls are none of the bot's business, a
            # shared Telemost link is.
            self._telemost_link(room_id, "", event)
            return
        room = self.rooms.get(room_id)
        if room is None:
            return
        action = command_in(event)
        if action is not None and event.get("sender") != self.bot:
            await self._on_command(room, event, action)
            return
        if event.get("type") in RTC_MEMBER_TYPES:
            room.apply_rtc(event, int(self._clock() * 1000))
            return
        if self._telemost_link(room.room_id, room.display_name(self.bot), event):
            return
        room.apply(event)

    def _telemost_link(self, room_id: str, room_name: str, event: dict) -> bool:
        """Queue a launch if this is a Telemost link someone posted."""
        if self.telemost is None or event.get("sender") == self.bot:
            return False
        link = link_in(event)
        if link:
            self._telemost_due.append((room_id, room_name, event, link))
        return bool(link)

    async def _on_bot_membership(self, room_id: str, event: dict) -> None:
        membership = (event.get("content") or {}).get("membership")
        sender = str(event.get("sender") or "")
        if membership == "invite":
            if not self._is_local(sender):
                # A room on another server is a room whose people never agreed
                # to this installation's terms; refuse rather than sit there.
                logger.warning("declining invite to %s from %s: not a local user",
                               room_id, sender)
                try:
                    await self.matrix.leave(room_id)
                except (TimeoutError, MatrixError, aiohttp.ClientError) as e:
                    logger.warning("could not decline invite to %s: %s", room_id, e)
                return
            try:
                await self.matrix.join(room_id)
            except Exception as e:
                if _transient(e):
                    raise TryAgain() from e
                logger.warning("could not join %s (invited by %s): %s", room_id, sender, e)
                return
            logger.info("joined %s, invited by %s", room_id, sender)
            await self._read_room(room_id)
        elif membership == "join":
            if room_id not in self.rooms:
                await self._read_room(room_id)
        elif membership in ("leave", "ban") and self.rooms.pop(room_id, None) is not None:
            logger.info("no longer in %s (%s by %s)", room_id, membership, sender)

    def _is_local(self, user_id: str) -> bool:
        return user_id.split(":", 1)[-1] == self.config.server_name

    # ── call lifecycle ────────────────────────────────────────────────

    async def reconcile(self) -> None:
        """Start, keep or end calls from what the rooms say right now.

        Run after every transaction and on a timer: a device that disappears
        without leaving only stops counting when its membership expires, and
        nothing pushes an event for that.
        """
        await self._ready.wait()
        async with self._lock:
            await self._reconcile()
        await self._announce()
        # Here and not after each transaction: the gateway is another service,
        # and the homeserver should not wait on it.
        await self._report_audience()
        await self._watch_telemost()

    async def _reconcile(self) -> None:
        now = self._clock()
        now_ms = int(now * 1000)
        widget = getattr(self, "widget", None)
        managed = await widget.managed_rooms() if widget else set()
        for room_id, room in self.rooms.items():
            if room_id in managed:
                continue
            active = room.active(now_ms)
            call = self.calls.get(room_id)
            if not active:
                if call is None:
                    continue
                if call.empty_since is None:
                    call.empty_since = now
                    await self.store.save_call(call)
                elif now - call.empty_since >= self.config.call_end_grace_s:
                    await self._end(call, room, now)
                continue

            changed = consumed = False
            if call is None:
                consumed = room_id in self.opt_outs
                call = Call(room_id, str(uuid.uuid4()), int(now), recording=not consumed)
                self.calls[room_id] = call
                changed = True
                logger.info("call started in %s (%s) [%s]%s",
                            room.display_name(self.bot), room_id, call.session_id[:8],
                            ", not recorded: the room opted out beforehand" if consumed else "")
                self._queue_audience(call.session_id, room, now)
            if call.empty_since is not None:
                call.empty_since = None
                changed = True
            for membership in active:
                entry = {"name": room.name_of(membership.user_id),
                         "user": membership.user_id}
                for identity in membership.identities():
                    if call.members.get(identity) != entry:
                        call.members[identity] = entry
                        changed = True
            if changed:
                await self.store.save_call(call)
            if consumed:
                # Used up by this call, after the call is saved: a crash in
                # between leaves it for the next call too, which errs the
                # right way.
                await self.store.set_opt_out(room_id, False, now)
                self.opt_outs.discard(room_id)

        # Rooms the bot has left: whatever was being captured there is over.
        for room_id in [r for r in self.calls if r not in self.rooms]:
            await self._end(self.calls[room_id], None, now)

    async def _end(self, call: Call, room: Room | None, now: float) -> None:
        name = room.display_name(self.bot) if room is not None else call.room_id
        if room is not None:
            # The room as it is at the end: whoever joined during the call too.
            self._queue_audience(call.session_id, room, now)
        await self.store.end_call(call, Meeting(call.session_id, call.room_id, name,
                                                call.started_at, int(now)))
        del self.calls[call.room_id]
        logger.info("call ended in %s (%s) [%s] after %d min", name, call.room_id,
                    call.session_id[:8], (int(now) - call.started_at) // 60)

    # ── telling the gateway who was there ─────────────────────────────

    def _queue_audience(self, session_id: str, room: Room, now: float) -> None:
        people = [{"id": user, "name": room.members.get(user, "")}
                  for user in room.people(self.bot)]
        since = self._audience.get(session_id, (None, now))[1]
        self._audience[session_id] = (people, since)

    async def _report_audience(self) -> None:
        """Send what is waiting. A failure is retried on later ticks, for a while."""
        if self.gateway is None:
            return
        async with self._lock:
            due = list(self._audience.items())
        for session_id, (people, since) in due:
            sent = await self.gateway.audience(session_id, people)
            async with self._lock:
                if self._audience.get(session_id, (None,))[0] is not people:
                    continue  # replaced meanwhile: the newer list goes next tick
                if sent:
                    del self._audience[session_id]
                elif self._clock() - since >= AUDIENCE_RETRY_S:
                    del self._audience[session_id]
                    logger.warning("gave up telling the gateway who is in [%s]; the "
                                   "archive will go by the call's roster", session_id[:8])

    # ── telling the room ──────────────────────────────────────────────

    async def _announce(self) -> None:
        """Tell each room whose call has started that it is being transcribed.

        Outside the lock: posting is a network round trip, and transactions
        should not wait for it. The call is marked announced only after the
        homeserver has the message; until then /calls says it is not to be
        recorded. The transaction id is the session's, so a retry after a
        lost answer is the same message, not a second one.
        """
        async with self._lock:
            due = [(c.room_id, c.session_id, c.recording)
                   for c in self.calls.values() if not c.announced]
        for room_id, session_id, recording in due:
            text = commands.ANNOUNCE if recording else commands.ANNOUNCE_OPTED_OUT
            try:
                await self.matrix.send(room_id, notice(text),
                                       txn_id=f"voxonta.{session_id}.start")
            except (MatrixError, aiohttp.ClientError, TimeoutError) as e:
                now = self._clock()
                if now - self._announce_warned.get(session_id, 0.0) >= ANNOUNCE_WARN_EVERY_S:
                    self._announce_warned[session_id] = now
                    logger.warning("cannot tell %s that its call is transcribed, so it is "
                                   "not being recorded [%s]: %s", room_id, session_id[:8], e)
                continue
            async with self._lock:
                call = self.calls.get(room_id)
                if call is not None and call.session_id == session_id and not call.announced:
                    call.announced = True
                    await self.store.save_call(call)
            self._announce_warned.pop(session_id, None)
            logger.info("announced the call in %s [%s]", room_id, session_id[:8])

    async def _on_command(self, room: Room, event: dict, action: str) -> None:
        """!без-записи or !запись from someone in the room.

        Only an administrator changes anything. The new state is stored
        before the answer is posted: a room told recording has stopped while
        it has not is the one order of events this must never produce. If
        storing fails, the answer says so.
        """
        stop = action == commands.STOP
        sender = str(event.get("sender") or "")
        if not room.is_admin(sender):
            await self._answer(room.room_id, event, commands.ONLY_ADMIN_STOPS if stop
                               else commands.ONLY_ADMIN_RESUMES)
            return
        call = self.calls.get(room.room_id)
        try:
            if call is not None:
                if call.recording == stop:
                    call.recording = not stop
                    try:
                        await self.store.save_call(call)
                    except Exception:
                        call.recording = stop
                        raise
                text = commands.STOPPED if stop else commands.RESUMED
            else:
                await self.store.set_opt_out(room.room_id, stop, self._clock())
                (self.opt_outs.add if stop else self.opt_outs.discard)(room.room_id)
                text = commands.STOPPED_NEXT if stop else commands.RESUMED_NEXT
        except Exception:
            logger.exception("could not apply %s in %s", action, room.room_id)
            await self._answer(room.room_id, event, commands.COULD_NOT_STOP if stop
                               else commands.COULD_NOT_RESUME)
            return
        logger.info("%s %s recording in %s%s", sender, "stopped" if stop else "resumed",
                    room.room_id, "" if call is not None else " (for the next call)")
        await self._answer(room.room_id, event, text)

    async def _answer(self, room_id: str, event: dict, text: str) -> None:
        """Reply to a command. A transient failure leaves the transaction
        unacknowledged: the homeserver sends it again, the command is applied
        again (which changes nothing), and the reply goes out under the same
        transaction id — once."""
        event_id = str(event.get("event_id") or "")
        try:
            await self.matrix.send(room_id, notice(text, reply_to=event_id or None),
                                   txn_id=f"voxonta.reply.{event_id}")
        except Exception as e:
            if _transient(e):
                raise TryAgain() from e
            logger.warning("could not answer in %s: %s", room_id, e)

    # ── Telemost links ────────────────────────────────────────────────

    async def launches_settled(self) -> None:
        """Wait for the launches started so far (tests, shutdown)."""
        while self._telemost_tasks:
            await asyncio.gather(*list(self._telemost_tasks), return_exceptions=True)

    async def _launch_telemost(self, room_id: str, room_name: str, event: dict,
                               link: str) -> None:
        """Ask for a bot, and remember the meeting so its files come to this room.

        A link posted twice gets the same session back from the launch API and
        no second bot; the meeting is then already remembered too.
        """
        event_id = str(event.get("event_id") or "")
        try:
            result = await self.telemost.launch(link, room_id)
        except Exception:
            logger.exception("asking for a Telemost bot failed")
            result = None
        if result is None or result.outcome != LAUNCHED:
            text = commands.TELEMOST_BUSY if result is not None and result.outcome == BUSY \
                else commands.TELEMOST_NOT_SENT
            await self._tell(room_id, event_id, text, "telemost")
            return
        sid = result.session_id
        now = self._clock()
        try:
            await self.store.add_meeting(Meeting(sid, room_id, room_name, int(now), int(now)))
        except Exception:
            # The bot is on its way regardless; the gateway's list of
            # undelivered meetings is not where this one would be found again.
            logger.exception("could not remember Telemost meeting %s for %s",
                             sid[:8], room_id)
        logger.info("sent a bot to a Telemost meeting from %s [%s] by %s", room_id,
                    sid[:8], event.get("sender"))
        if sid not in self._telemost_watch:
            self._telemost_watch[sid] = {"room": room_id, "event": event_id,
                                         "since": now, "next": now + TELEMOST_POLL_S}
        await self._tell(room_id, event_id, commands.TELEMOST_JOINING, "telemost")

    async def _watch_telemost(self) -> None:
        """Tell each room whether its bot got in.

        Asked of the launch API, which keeps every launch's stage. A service
        that cannot say — unreachable, or older than its journal — is asked
        until the watch runs out, then left: the results still come.
        """
        if self.telemost is None or not self._telemost_watch:
            return
        now = self._clock()
        for sid, watch in list(self._telemost_watch.items()):
            if now < watch["next"]:
                continue
            watch["next"] = now + TELEMOST_POLL_S
            status = await self.telemost.status(sid)
            if status is not None and status.state == "in_meeting":
                del self._telemost_watch[sid]
                await self._tell(watch["room"], watch["event"], commands.TELEMOST_IN,
                                 "telemost-in")
                await self._collect_soon(sid)
            elif status is not None and status.state == "ended":
                del self._telemost_watch[sid]
                if status.failed:
                    logger.warning("the Telemost bot for %s [%s] did not get in: %s",
                                   watch["room"], sid[:8], status.reason)
                    await self._tell(watch["room"], watch["event"],
                                     commands.TELEMOST_FAILED.format(
                                         why=commands.telemost_why(status.reason)),
                                     "telemost-failed")
                    await self._forget_meeting(sid, now)
            elif now - watch["since"] >= TELEMOST_WATCH_S:
                del self._telemost_watch[sid]

    async def _collect_soon(self, session_id: str) -> None:
        """The bot is in: the gateway knows the meeting now, so asking about
        it is no longer backed off as if it never would."""
        meeting = await self.store.get_meeting(session_id)
        if meeting is not None and (meeting.misses or meeting.next_try):
            meeting.misses, meeting.next_try = 0, 0.0
            await self.store.save_meeting(meeting)

    async def _forget_meeting(self, session_id: str, now: float) -> None:
        """A bot that never got in leaves nothing to collect."""
        meeting = await self.store.get_meeting(session_id)
        if meeting is not None and meeting.done_at is None:
            meeting.done_at = now
            await self.store.save_meeting(meeting)

    async def _tell(self, room_id: str, event_id: str, text: str, what: str) -> None:
        """A reply to the message with the link. Best effort: nothing waits on
        it, and the transaction id makes a retry the same message."""
        try:
            await self.matrix.send(room_id, notice(text, reply_to=event_id or None),
                                   txn_id=f"voxonta.{what}.{event_id}")
        except (MatrixError, aiohttp.ClientError, TimeoutError) as e:
            logger.warning("could not answer in %s: %s", room_id, e)

    # ── what the capture service sees ─────────────────────────────────

    def calls_listing(self) -> list[dict]:
        """The live calls in the shape the capture service reads from /calls.

        The same fields the Nextcloud app sends, plus what a LiveKit call
        needs: where to connect, a token signed for this call alone, and who
        each LiveKit identity is. A fresh token on every poll, so one that is
        about to expire is never what the capture service connects with.
        """
        now = self._clock()
        out = []
        for call in sorted(self.calls.values(), key=lambda c: c.started_at):
            room = self.rooms.get(call.room_id)
            if room is None:
                continue
            lk_room = livekit_room(call.room_id)
            out.append({
                "token": call.room_id,
                "name": room.display_name(self.bot),
                "type": room.kind(self.bot),
                "started_at": call.started_at,
                "session_id": call.session_id,
                # Not before the room has been told.
                "recording": call.recording and call.announced,
                "platform": "livekit",
                "livekit": {
                    "url": self.config.livekit_url,
                    "room": lk_room,
                    "token": capture_token(
                        self.config.livekit_api_key, self.config.livekit_api_secret,
                        identity=f"voxonta:{call.session_id}", room=lk_room, now=now),
                },
                "members": dict(call.members),
            })
        return out
