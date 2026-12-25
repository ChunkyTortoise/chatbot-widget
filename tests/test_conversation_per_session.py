"""One conversation per chatbot and session, in the chat routes and in migration 006.

These run on PostgreSQL. CI sets DATABASE_URL; without it they are skipped. Each test
gets its own database, because Alembic works on a whole database.
"""

import asyncio
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from starlette.testclient import TestClient

from api.models.base import Base
from tests import test_chat_connections
from tests.test_chat_connections import (
    DATABASE_URL,
    TABLES,
    _answer,
    _app,
    needs_postgres,
)

pytestmark = needs_postgres
model = test_chat_connections.model  # the fixture, on this file's `postgres`

ROOT = Path(__file__).parent.parent
CONSTRAINT = "uq_conversations_chatbot_session"
DROP_CONSTRAINT = f"ALTER TABLE conversations DROP CONSTRAINT {CONSTRAINT}"
CALLERS = 6
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
WAITING = (
    "SELECT count(*) FROM pg_locks JOIN pg_database d ON d.oid = database"
    " WHERE NOT granted AND datname = current_database()"
)


def sql(url, *statements, **values):
    """Run the statements in one transaction and return the rows of the last one."""

    async def run():
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as conn:
                for statement in statements:
                    result = await conn.execute(text(statement), values)
                return result.all() if result.returns_rows else None
        finally:
            await engine.dispose()

    return asyncio.run(run())


def alembic_command(*args):
    return [sys.executable, "-m", "alembic", *args]


def alembic(url, *args):
    return subprocess.run(
        alembic_command(*args),
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=60,
    )


def migrate(url, *args):
    done = alembic(url, *args)
    assert done.returncode == 0, done.stderr


@pytest.fixture
def empty_database():
    """The URL of a new database, which is dropped afterwards."""
    name = f"test_{uuid.uuid4().hex}"

    def admin(statement):
        async def run():
            engine = create_async_engine(DATABASE_URL, isolation_level="AUTOCOMMIT")
            async with engine.connect() as conn:
                await conn.execute(text(statement))
            await engine.dispose()

        asyncio.run(run())

    admin(f"CREATE DATABASE {name}")
    try:
        url = make_url(DATABASE_URL).set(database=name)
        yield url.render_as_string(hide_password=False)
    finally:
        admin(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
def database(empty_database):
    """A database as the API creates it at startup (the tables chat uses)."""

    async def create():
        engine = create_async_engine(empty_database)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=TABLES)
        await engine.dispose()

    asyncio.run(create())
    return empty_database


def add_chatbot(url):
    bot_id = uuid.uuid4()
    sql(
        url,
        "INSERT INTO chatbots (id, name, system_prompt, welcome_message, primary_color,"
        " position, title, api_key_hash, is_active, created_at)"
        " VALUES (:id, 'n', 'p', 'w', '#000000', 'left', 't', 'x', true, :at)",
        id=bot_id,
        at=START,
    )
    return bot_id


def add_conversation(url, bot_id, session_id, minute, contents=(), count=None):
    """Add a conversation created at `minute`, with messages one second apart."""
    conversation_id = uuid.uuid4()
    created_at = START + timedelta(minutes=minute)
    sql(
        url,
        "INSERT INTO conversations (id, chatbot_id, session_id, message_count,"
        " created_at) VALUES (:id, :bot, :session, :count, :at)",
        id=conversation_id,
        bot=bot_id,
        session=session_id,
        count=len(contents) if count is None else count,
        at=created_at,
    )
    for second, content in enumerate(contents):
        add_message(url, conversation_id, content, created_at, second)
    return conversation_id


def add_message(url, conversation_id, content, created_at, second=0):
    sql(
        url,
        "INSERT INTO messages (id, conversation_id, role, content, created_at)"
        " VALUES (:id, :conversation, 'user', :content, :at)",
        id=uuid.uuid4(),
        conversation=conversation_id,
        content=content,
        at=created_at + timedelta(seconds=second),
    )


def conversations(url):
    """{id: (message_count, message contents in order)}"""
    rows = sql(
        url,
        "SELECT c.id, c.message_count, array_remove(array_agg(m.content"
        " ORDER BY m.created_at), NULL) FROM conversations c"
        " LEFT JOIN messages m ON m.conversation_id = c.id GROUP BY c.id",
    )
    return {row[0]: (row[1], row[2]) for row in rows}


def has_constraint(url):
    query = "SELECT 1 FROM pg_constraint WHERE conname = :name"
    return bool(sql(url, query, name=CONSTRAINT))


# --- Chat routes ---


@pytest.fixture
def postgres(database):
    """The chatbot and the engine the routes use, with a connection per caller."""
    bot_id = add_chatbot(database)
    engine = create_async_engine(database, pool_size=CALLERS, max_overflow=0)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    with patch("api.dependencies.AsyncSessionLocal", factory):
        yield bot_id, engine


@pytest.fixture
def events():
    with patch(
        "api.services.chat_service.dispatch_event", new_callable=AsyncMock
    ) as dispatch:
        yield lambda: [call.kwargs["event_type"] for call in dispatch.call_args_list]


@contextmanager
def inserts_held(client, url, waiting):
    """Let every caller look for its conversation before any of them can insert one."""
    engine = create_async_engine(url, poolclass=NullPool)

    async def hold():
        conn = await engine.connect()
        await conn.execute(text("LOCK TABLE conversations IN SHARE MODE"))
        return conn

    async def release(conn):
        try:
            for _ in range(200):
                count = await conn.scalar(text(WAITING))
                if count >= waiting:
                    return
                await asyncio.sleep(0.05)
            raise AssertionError(f"{count} of {waiting} callers reached the insert")
        finally:
            await conn.close()
            await engine.dispose()

    conn = client.portal.call(hold)
    try:
        yield
    finally:
        client.portal.call(release, conn)


def ask_over_rest(client, url, bot_id):
    def ask(number):
        body = {"message": f"q{number}", "session_id": "s"}
        return client.post(f"/chat/{bot_id}", json=body)

    with ThreadPoolExecutor(CALLERS) as pool:
        with inserts_held(client, url, CALLERS):
            replies = [pool.submit(ask, number) for number in range(CALLERS)]
        replies = [reply.result() for reply in replies]
    assert [reply.status_code for reply in replies] == [200] * CALLERS
    assert [reply.json()["response"] for reply in replies] == ["ok"] * CALLERS


def ask_over_websocket(client, url, bot_id):
    path = f"/ws/chat/{bot_id}?session_id=s"
    sockets = [client.websocket_connect(path) for _ in range(CALLERS)]
    entered = []
    try:
        for socket in sockets:
            entered.append(socket.__enter__())
        with inserts_held(client, url, CALLERS):
            for number, ws in enumerate(entered):
                ws.send_text(f"q{number}")
        assert [_answer(ws) for ws in entered] == [("ok", "end")] * CALLERS
        entered[0].send_text("again")
        assert _answer(entered[0]) == ("ok", "end")
    finally:
        for socket in sockets[: len(entered)]:
            socket.__exit__(None, None, None)


@pytest.mark.parametrize("ask", [ask_over_rest, ask_over_websocket])
def test_first_messages_at_once_share_a_conversation(
    ask, database, postgres, model, events, mock_redis
):
    bot_id, engine = postgres
    with TestClient(_app(mock_redis)) as client:
        ask(client, database, bot_id)
        client.portal.call(engine.dispose)
    [(count, contents)] = conversations(database).values()
    assert {f"q{number}" for number in range(CALLERS)} <= set(contents)
    assert count == len(contents)
    assert events().count("conversation.started") == 1


@pytest.mark.parametrize("ask", [ask_over_rest, ask_over_websocket])
def test_chat_answers_before_the_migration_has_run(
    ask, database, postgres, model, mock_redis
):
    sql(database, DROP_CONSTRAINT)
    bot_id, engine = postgres
    with TestClient(_app(mock_redis)) as client:
        ask(client, database, bot_id)
        client.portal.call(engine.dispose)


def test_chat_continues_the_oldest_conversation(database, postgres, model, mock_redis):
    sql(database, DROP_CONSTRAINT)
    bot_id, engine = postgres
    newer = add_conversation(database, bot_id, "s", 2, ["newer"])
    oldest = add_conversation(database, bot_id, "s", 1, ["oldest"])
    with TestClient(_app(mock_redis)) as client:
        reply = client.post(
            f"/chat/{bot_id}", json={"message": "hi", "session_id": "s"}
        )
        same_time = [add_conversation(database, bot_id, "tie", 1) for _ in range(6)]
        tie = client.post(
            f"/chat/{bot_id}", json={"message": "hi", "session_id": "tie"}
        )
        client.portal.call(engine.dispose)
    assert tie.json()["conversation_id"] == str(min(same_time))
    assert reply.json()["conversation_id"] == str(oldest)
    assert conversations(database) == {
        **dict.fromkeys(same_time, (0, [])),
        min(same_time): (2, ["hi", "ok"]),
        oldest: (3, ["oldest", "hi", "ok"]),
        newer: (1, ["newer"]),
    }


# --- Migration 006 ---


def add_repeated_conversations(url):
    """Two chatbots with repeated sessions. Returns what the migration should leave."""
    bot, other_bot = add_chatbot(url), add_chatbot(url)
    add_conversation(url, bot, "s", 3, ["c1"])
    add_conversation(url, bot, "s", 2, [])
    kept = add_conversation(url, bot, "s", 1, ["a1", "a2"], count=9)
    alone = add_conversation(url, bot, "alone", 1, ["x"], count=7)
    other = add_conversation(url, other_bot, "s", 1, ["o1"], count=None)
    add_conversation(url, other_bot, "s", 2, ["o2"])
    same_time = [add_conversation(url, bot, "tie", 1) for _ in range(6)]
    return {
        min(same_time): (0, []),
        kept: (3, ["a1", "a2", "c1"]),
        alone: (7, ["x"]),
        other: (2, ["o1", "o2"]),
    }


@pytest.fixture
def older_database(database):
    """A database the API created before the constraint, marked for Alembic."""
    sql(database, DROP_CONSTRAINT)
    migrate(database, "stamp", "005")
    return database


def test_a_new_database_has_the_constraint(database):
    assert has_constraint(database)
    migrate(database, "stamp", "005")
    migrate(database, "upgrade", "head")
    assert has_constraint(database)


def test_migration_merges_a_database_created_at_startup(older_database):
    expected = add_repeated_conversations(older_database)
    migrate(older_database, "upgrade", "head")
    assert conversations(older_database) == expected
    assert has_constraint(older_database)


def test_migration_merges_a_database_built_by_migrations(empty_database):
    """The whole chain, with rows from before 004, which ends its own transaction."""
    vector = "SELECT 1 FROM pg_available_extensions WHERE name = 'vector'"
    if not sql(empty_database, vector):
        pytest.skip("pgvector is not installed")
    migrate(empty_database, "upgrade", "003")
    expected = add_repeated_conversations(empty_database)
    migrate(empty_database, "upgrade", "head")
    assert conversations(empty_database) == expected
    assert has_constraint(empty_database)

    migrate(empty_database, "downgrade", "005")
    assert conversations(empty_database) == expected
    assert not has_constraint(empty_database)
    migrate(empty_database, "upgrade", "head")
    assert conversations(empty_database) == expected


def test_a_migration_that_stops_changes_nothing(older_database):
    add_repeated_conversations(older_database)
    before = conversations(older_database)
    sql(
        older_database,
        "CREATE FUNCTION stop() RETURNS trigger LANGUAGE plpgsql"
        " AS $$ BEGIN RAISE EXCEPTION 'stopped here'; END $$",
        "CREATE TRIGGER stop AFTER DELETE ON conversations"
        " FOR EACH STATEMENT EXECUTE FUNCTION stop()",
    )
    done = alembic(older_database, "upgrade", "head")
    assert done.returncode != 0 and "stopped here" in done.stderr
    assert conversations(older_database) == before
    assert not has_constraint(older_database)
    assert sql(older_database, "SELECT version_num FROM alembic_version") == [("005",)]


def test_migration_keeps_a_message_saved_while_it_waits(older_database):
    url = older_database
    bot_id = add_chatbot(url)
    kept = add_conversation(url, bot_id, "s", 1, ["first"])
    repeated = add_conversation(url, bot_id, "s", 2, ["second"])

    async def save_during_migration():
        engine = create_async_engine(url, poolclass=NullPool)
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    "INSERT INTO messages (id, conversation_id, role, content,"
                    " created_at) VALUES (:id, :conversation, 'user', 'third', now())"
                ),
                {"id": uuid.uuid4(), "conversation": repeated},
            )
            migration = subprocess.Popen(
                alembic_command("upgrade", "head"),
                cwd=ROOT,
                env={**os.environ, "DATABASE_URL": url},
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 30
                while not await conn.scalar(text(WAITING)):
                    assert migration.poll() is None, migration.stderr.read()
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.05)
                await conn.commit()
                _, stderr = await asyncio.to_thread(migration.communicate, timeout=30)
                assert migration.returncode == 0, stderr
            finally:
                migration.kill()
        await engine.dispose()

    asyncio.run(save_during_migration())
    assert conversations(url) == {kept: (3, ["first", "second", "third"])}
