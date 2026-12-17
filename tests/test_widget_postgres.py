import asyncio
import base64
import os
import uuid

import pytest
from conftest import ROOM
from psycopg_pool import AsyncConnectionPool
from test_widget import ALICE, BOB, finish, setup

from voxonta_matrix.widget import Widget
from voxonta_matrix.widget_store import PostgresWidgetStore


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Postgres not configured")
def test_postgres_serializes_two_replicas_and_preserves_commands_after_restart():
    async def go():
        schema = "widget_" + uuid.uuid4().hex
        async with AsyncConnectionPool(os.environ["TEST_DATABASE_URL"], open=False) as admin:
            async with admin.connection() as conn:
                await conn.execute(f"CREATE SCHEMA {schema}")
            try:
                async with AsyncConnectionPool(
                    os.environ["TEST_DATABASE_URL"],
                    open=False,
                    kwargs={"options": f"-c search_path={schema}"},
                ) as pool:
                    db = PostgresWidgetStore(pool)
                    await db.open()
                    s = setup()
                    one = Widget(s.w.config, db, s.access, s.gw, clock=s.clock)
                    two = Widget(s.w.config, db, s.access, s.gw, clock=s.clock)
                    answers = await asyncio.gather(
                        one.command(ROOM, ALICE, "start", "one"),
                        two.command(ROOM, ALICE, "start", "two"),
                    )
                    assert answers[0]["session_id"] == answers[1]["session_id"]
                    retry = await two.command(ROOM, ALICE, "start", "one")
                    assert retry == answers[0]
                    with pytest.raises(RuntimeError):
                        async with db.transaction() as state:
                            state["rooms"].clear()
                            raise RuntimeError("rollback")
                    await two.tick()
                    assert (await two.calls_listing())[0]["session_id"] == retry["session_id"]
                    s.w = two
                    sid = retry["session_id"]
                    s.gw.put(sid, "complete", {"01_Executive_Summary.md": ("summary", b"durable")})
                    await finish(s)
                    assert not s.gw.acked
                    restarted = Widget(
                        s.w.config, PostgresWidgetStore(pool), s.access, s.gw, clock=s.clock
                    )
                    assert await restarted.result(ROOM, BOB, sid, "summary") == b"durable"
                    async with restarted.store.transaction() as state:
                        artifact = state["rooms"][ROOM]["meetings"][0]["artifacts"]["summary"]
                        assert "content" not in artifact
                    await restarted.tick()
                    assert s.gw.acked
                    await restarted.command(ROOM, ALICE, "publish", "publish-durable", sid)
                    await restarted.tick()
                    assert base64.b64decode(s.access.sent[sid]["files"]["summary"]["content"]) == b"durable"
                    s.access.room.memberships.clear()
                    await restarted.command(ROOM, ALICE, "auto_transcribe", "enable-auto", True)
                    await restarted.command(ROOM, ALICE, "settings", "enable-publish", True)
                    another = Widget(
                        s.w.config, PostgresWidgetStore(pool), s.access, s.gw, clock=s.clock
                    )
                    status = await another.status(ROOM, BOB)
                    assert status["auto_transcribe"] and status["auto_publish"]
                    from conftest import device

                    s.access.room.apply(device(ALICE, "AUTO", created_s=s.clock()))
                    await asyncio.gather(restarted.tick(), another.tick())
                    [automatic] = await another.calls_listing()
                    assert automatic["session_id"] != sid

            finally:
                async with admin.connection() as conn:
                    await conn.execute(f"DROP SCHEMA {schema} CASCADE")

    asyncio.run(go())


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Postgres not configured")
def test_the_single_state_row_is_moved_to_rows_once_and_quiet_reads_write_nothing():
    """0.5.2 kept every room and meeting in one JSON row; 0.5.3 moves them out
    on start, keeps them in order, and leaves only commands and reports."""
    from psycopg.types.json import Jsonb

    old = {
        "rooms": {ROOM: {"call": None, "settings": {}, "auto_transcribe": True,
                         "meetings": [{"session_id": "m1", "artifacts": {}},
                                      {"session_id": "m2", "artifacts": {}}]}},
        "commands": {"k": {"fingerprint": ["start", None], "result": {}, "at": 1.0}},
        "reports": {},
    }

    async def go():
        schema = "widget_" + uuid.uuid4().hex
        async with AsyncConnectionPool(os.environ["TEST_DATABASE_URL"], open=False) as admin:
            async with admin.connection() as conn:
                await conn.execute(f"CREATE SCHEMA {schema}")
            try:
                async with AsyncConnectionPool(
                    os.environ["TEST_DATABASE_URL"],
                    open=False,
                    kwargs={"options": f"-c search_path={schema}"},
                ) as pool:
                    async with pool.connection() as conn:
                        await conn.execute(
                            "CREATE TABLE voxonta_widget_state ("
                            "id INTEGER PRIMARY KEY, state JSONB NOT NULL)")
                        await conn.execute(
                            "INSERT INTO voxonta_widget_state VALUES (1, %s)", (Jsonb(old),))
                    db = PostgresWidgetStore(pool)
                    await db.open()
                    await PostgresWidgetStore(pool).open()  # a second start: nothing left to move
                    state = await db.read()
                    record = state["rooms"][ROOM]
                    assert [m["session_id"] for m in record["meetings"]] == ["m1", "m2"]
                    assert record["auto_transcribe"] is True
                    assert state["commands"] == old["commands"]
                    async with pool.connection() as conn:
                        row = await (await conn.execute(
                            "SELECT state FROM voxonta_widget_state WHERE id=1")).fetchone()
                        assert row[0]["rooms"] == {}
                    assert await db.room_ids() == {ROOM}

                    async def row_versions():
                        async with pool.connection() as conn:
                            rows = await (await conn.execute(
                                "SELECT xmin::text FROM voxonta_widget_rooms "
                                "UNION ALL SELECT xmin::text FROM voxonta_widget_meetings "
                                "UNION ALL SELECT xmin::text FROM voxonta_widget_state "
                                "ORDER BY 1")).fetchall()
                            return rows

                    before = await row_versions()
                    async with db.transaction():
                        pass
                    async with db.transaction(rooms=[ROOM]) as state:
                        state["rooms"][ROOM]["meetings"][1]["phase"] = "ready"
                    after = await row_versions()
                    # Exactly one row rewritten: the meeting that changed.
                    assert len([x for x in after if x not in set(before)]) == 1
                    state = await db.read(rooms=[ROOM])
                    assert state["rooms"][ROOM]["meetings"][1]["phase"] == "ready"
            finally:
                async with admin.connection() as conn:
                    await conn.execute(f"DROP SCHEMA {schema} CASCADE")

    asyncio.run(go())
