"""Durable widget state: a room per row, a meeting per row, written only when changed.

Until 0.5.3 the whole state — every room with every meeting it ever had — was
one JSON row, locked and rewritten by every request, reads included: the
capture service's poll each second, each Synapse event, the widget's own tick,
and a separate transaction per archived meeting every minute. On the pilot that
was ~620 KB rewritten more than once a second, 1.2 CPU cores between the
integration and Postgres, and every request queued on one row lock (2026-12-17).

Now:

* ``voxonta_widget_rooms`` holds each room's settings and live call, without
  its meetings; ``voxonta_widget_meetings`` holds each meeting; the old row
  keeps only ``commands`` and ``reports``.
* ``transaction(rooms=..., meetings=...)`` loads only what it is asked for and
  writes only rows whose content changed. Writers are still serialized on the
  old row's lock, but they are short now.
* ``read(...)`` is for answers that change nothing: no lock, no write.

The state handed to callers has the same shape as before — ``state["rooms"]``
maps a room id to its record, with ``record["meetings"]`` when meetings were
loaded — so the widget's logic did not have to change. A record loaded without
meetings has no "meetings" key, and its meetings are left as they are.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import logging
from contextlib import asynccontextmanager

from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)


def empty_state():
    return {"rooms": {}, "commands": {}, "reports": {}}


def _slim(record):
    """A room record without its meetings, as it is stored in its own row."""
    return {k: v for k, v in record.items() if k != "meetings"}


def _wanted(room_ids):
    return None if room_ids is None else set(room_ids)


class MemoryWidgetStore:
    """The same contract in memory, for tests and trying the service out.

    Counts the rows it would write, so tests can tell a request that changed
    nothing from one that did.
    """

    def __init__(self):
        self.meta = {"commands": {}, "reports": {}}
        self.rooms: dict[str, dict] = {}
        self.meetings: dict[str, list[dict]] = {}
        self.lock = asyncio.Lock()
        self.writes = 0

    @property
    def state(self):
        """Everything, in the old one-blob shape (tests read it)."""
        rooms = {r: {**copy.deepcopy(rec), "meetings": copy.deepcopy(self.meetings.get(r, []))}
                 for r, rec in self.rooms.items()}
        return {"rooms": rooms, **copy.deepcopy(self.meta)}

    def _load(self, room_ids, meetings):
        wanted = _wanted(room_ids)
        state = {"rooms": {}, **copy.deepcopy(self.meta)}
        for room_id, record in self.rooms.items():
            if wanted is not None and room_id not in wanted:
                continue
            loaded = copy.deepcopy(record)
            if meetings:
                loaded["meetings"] = copy.deepcopy(self.meetings.get(room_id, []))
            state["rooms"][room_id] = loaded
        return state

    @asynccontextmanager
    async def transaction(self, rooms=None, meetings=True):
        async with self.lock:
            state = self._load(rooms, meetings)
            before = copy.deepcopy(state)
            yield state
            meta = {"commands": state["commands"], "reports": state["reports"]}
            if meta != {"commands": before["commands"], "reports": before["reports"]}:
                self.meta = copy.deepcopy(meta)
                self.writes += 1
            for room_id in set(before["rooms"]) - set(state["rooms"]):
                self.rooms.pop(room_id, None)
                self.meetings.pop(room_id, None)
                self.writes += 1
            for room_id, record in state["rooms"].items():
                old = before["rooms"].get(room_id)
                if old is None or _slim(old) != _slim(record):
                    self.rooms[room_id] = copy.deepcopy(_slim(record))
                    self.writes += 1
                if "meetings" in record and (
                    old is None or old.get("meetings") != record["meetings"]
                ):
                    self.meetings[room_id] = copy.deepcopy(record["meetings"])
                    self.writes += 1

    async def read(self, rooms=None, meetings=True):
        async with self.lock:
            return self._load(rooms, meetings)

    async def room_ids(self):
        return set(self.rooms)


class PostgresWidgetStore:
    """Rows per room and per meeting; the old state row is the writers' lock.

    Two administrators and two service replicas are still serialized: every
    transaction takes the state row FOR UPDATE first. Files are committed in a
    separate BYTEA table in the same transaction as their metadata.
    """

    def __init__(self, pool):
        self.pool = pool

    async def open(self):
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS voxonta_widget_state ("
                "id INTEGER PRIMARY KEY, state JSONB NOT NULL)"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS voxonta_widget_artifacts ("
                "room_id TEXT NOT NULL, session_id TEXT NOT NULL, kind TEXT NOT NULL, "
                "sha256 TEXT NOT NULL, content BYTEA NOT NULL, "
                "PRIMARY KEY (room_id, session_id, kind))"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS voxonta_widget_rooms ("
                "room_id TEXT PRIMARY KEY, record JSONB NOT NULL)"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS voxonta_widget_meetings ("
                "room_id TEXT NOT NULL, session_id TEXT NOT NULL, ord INTEGER NOT NULL, "
                "meeting JSONB NOT NULL, PRIMARY KEY (room_id, session_id))"
            )
            await conn.execute(
                "INSERT INTO voxonta_widget_state VALUES (1, %s) ON CONFLICT DO NOTHING",
                (Jsonb(empty_state()),),
            )
            await self._move_rooms_out(conn)

    async def _move_rooms_out(self, conn):
        """One-time: rooms and meetings from the single state row into rows.

        Done in the same transaction as the schema, under the state row's lock,
        so a second replica starting at the same time finds it done.
        """
        row = await (
            await conn.execute("SELECT state FROM voxonta_widget_state WHERE id=1 FOR UPDATE")
        ).fetchone()
        state = row[0]
        rooms = state.get("rooms") or {}
        if not rooms:
            return
        meetings = 0
        for room_id, record in rooms.items():
            await conn.execute(
                "INSERT INTO voxonta_widget_rooms VALUES (%s, %s) ON CONFLICT (room_id) "
                "DO UPDATE SET record=excluded.record",
                (room_id, Jsonb(_slim(record))),
            )
            for ord_, meeting in enumerate(record.get("meetings") or []):
                await conn.execute(
                    "INSERT INTO voxonta_widget_meetings VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (room_id, session_id) DO UPDATE SET "
                    "ord=excluded.ord, meeting=excluded.meeting",
                    (room_id, meeting["session_id"], ord_, Jsonb(meeting)),
                )
                meetings += 1
        state["rooms"] = {}
        await conn.execute(
            "UPDATE voxonta_widget_state SET state=%s WHERE id=1", (Jsonb(state),)
        )
        logger.warning(
            "widget state moved to per-room rows: %d room(s), %d meeting(s)",
            len(rooms), meetings,
        )

    async def _load(self, conn, room_ids, meetings, *, lock):
        row = await (
            await conn.execute(
                "SELECT state FROM voxonta_widget_state WHERE id=1"
                + (" FOR UPDATE" if lock else "")
            )
        ).fetchone()
        meta = row[0]
        state = {"rooms": {}, "commands": meta.get("commands") or {},
                 "reports": meta.get("reports") or {}}
        wanted = _wanted(room_ids)
        if wanted is not None and not wanted:
            return state
        where, args = ("", ()) if wanted is None else (
            " WHERE room_id = ANY(%s)", (list(wanted),))
        for room_id, record in await (
            await conn.execute("SELECT room_id, record FROM voxonta_widget_rooms" + where, args)
        ).fetchall():
            if meetings:
                record["meetings"] = []
            state["rooms"][room_id] = record
        if meetings and state["rooms"]:
            for room_id, meeting in await (
                await conn.execute(
                    "SELECT room_id, meeting FROM voxonta_widget_meetings"
                    + where + " ORDER BY room_id, ord", args)
            ).fetchall():
                record = state["rooms"].get(room_id)
                if record is not None:
                    record["meetings"].append(meeting)
        return state

    @asynccontextmanager
    async def transaction(self, rooms=None, meetings=True):
        async with self.pool.connection() as conn, conn.transaction():
            state = await self._load(conn, rooms, meetings, lock=True)
            before = copy.deepcopy(state)
            yield state
            await self._write(conn, before, state)

    async def _write(self, conn, before, state):
        if (state["commands"], state["reports"]) != (before["commands"], before["reports"]):
            await conn.execute(
                "UPDATE voxonta_widget_state SET state=%s WHERE id=1",
                (Jsonb({"rooms": {}, "commands": state["commands"],
                        "reports": state["reports"]}),),
            )
        for room_id in set(before["rooms"]) - set(state["rooms"]):
            for table in ("voxonta_widget_meetings", "voxonta_widget_rooms"):
                await conn.execute(f"DELETE FROM {table} WHERE room_id=%s", (room_id,))
        for room_id, record in state["rooms"].items():
            old = before["rooms"].get(room_id)
            if "meetings" in record:
                await self._write_meetings(conn, room_id, old, record["meetings"])
            if old is None or _slim(old) != _slim(record):
                await conn.execute(
                    "INSERT INTO voxonta_widget_rooms VALUES (%s, %s) ON CONFLICT (room_id) "
                    "DO UPDATE SET record=excluded.record",
                    (room_id, Jsonb(_slim(record))),
                )

    async def _write_meetings(self, conn, room_id, old, meetings):
        previous = {m["session_id"]: (i, m) for i, m in enumerate((old or {}).get("meetings", []))}
        for ord_, meeting in enumerate(meetings):
            # Files go to their own table; the meeting keeps their digests.
            for kind, artifact in meeting["artifacts"].items():
                content = artifact.pop("content", None)
                if content is not None:
                    await conn.execute(
                        "INSERT INTO voxonta_widget_artifacts VALUES "
                        "(%s,%s,%s,%s,%s) ON CONFLICT (room_id,session_id,kind) "
                        "DO UPDATE SET sha256=excluded.sha256, content=excluded.content",
                        (room_id, meeting["session_id"], kind, artifact["sha256"],
                         base64.b64decode(content)),
                    )
            if previous.get(meeting["session_id"]) == (ord_, meeting):
                continue
            await conn.execute(
                "INSERT INTO voxonta_widget_meetings VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (room_id, session_id) DO UPDATE SET "
                "ord=excluded.ord, meeting=excluded.meeting",
                (room_id, meeting["session_id"], ord_, Jsonb(meeting)),
            )
        gone = set(previous) - {m["session_id"] for m in meetings}
        for session_id in gone:
            await conn.execute(
                "DELETE FROM voxonta_widget_meetings WHERE room_id=%s AND session_id=%s",
                (room_id, session_id),
            )

    async def read(self, rooms=None, meetings=True):
        async with self.pool.connection() as conn, conn.transaction():
            return await self._load(conn, rooms, meetings, lock=False)

    async def room_ids(self):
        async with self.pool.connection() as conn:
            rows = await (await conn.execute("SELECT room_id FROM voxonta_widget_rooms")).fetchall()
            return {r[0] for r in rows}

    async def artifact(self, room_id, session_id, kind):
        async with self.pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT content FROM voxonta_widget_artifacts "
                    "WHERE room_id=%s AND session_id=%s AND kind=%s",
                    (room_id, session_id, kind),
                )
            ).fetchone()
            if row is None:
                raise ValueError("Материал не найден")
            return bytes(row[0])
