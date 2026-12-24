"""Chat takes a database connection only while it is running a query."""

import asyncio
import os
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.testclient import TestClient

from api.dependencies import get_redis
from api.models.base import Base
from api.models.chatbot import Chatbot
from api.models.conversation import Conversation
from api.models.message import Message
from api.models.user import User
from api.routes.chat import router


def _app(redis) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_redis] = lambda: redis
    return app


def _answer(ws):
    frames = []
    while not frames or frames[-1]["type"] not in ("end", "error"):
        frames.append(ws.receive_json())
    return "".join(f.get("content", "") for f in frames), frames[-1]["type"]


def test_an_idle_websocket_holds_no_session(mock_db, mock_redis):
    """Runs without a database: counts the sessions the route opens and closes."""
    bot = MagicMock(id=uuid.uuid4(), owner_email="", is_active=True)
    mock_db.execute.return_value.scalar_one_or_none.return_value = bot
    opened = []
    closed = []

    class Session:
        async def __aenter__(self):
            opened.append(self)
            return mock_db

        async def __aexit__(self, *exc):
            closed.append(self)

    async def answer(*args):
        assert len(opened) - len(closed) == 1
        yield "ok"

    with (
        patch("api.dependencies.AsyncSessionLocal", Session),
        patch("api.routes.chat.stream_response", side_effect=answer),
        TestClient(_app(mock_redis)) as client,
        client.websocket_connect(f"/ws/chat/{bot.id}?session_id=s") as ws,
    ):
        for _ in range(2):
            ws.send_text("ping")
            assert ws.receive_json() == {"type": "pong"}
            assert opened and len(opened) == len(closed)
            ws.send_text("hi")
            assert _answer(ws) == ("ok", "end")


# --- Against PostgreSQL. CI sets DATABASE_URL; without it these are skipped. ---

DATABASE_URL = os.environ.get("DATABASE_URL", "")
needs_postgres = pytest.mark.skipif(
    not DATABASE_URL.startswith("postgresql"), reason="DATABASE_URL is not set"
)
TABLES = [model.__table__ for model in (User, Chatbot, Conversation, Message)]
POOL_SIZE = 2


@pytest.fixture
def postgres():
    """A two-connection engine on a new schema, which is dropped afterwards."""
    schema = f"test_{uuid.uuid4().hex}"
    bot_id = uuid.uuid4()

    def engine(**options):
        search_path = {"server_settings": {"search_path": schema}}
        return create_async_engine(DATABASE_URL, connect_args=search_path, **options)

    async def run(*steps):
        admin = engine()
        async with admin.begin() as conn:
            for step in steps:
                await step(conn)
        await admin.dispose()

    async def create(conn):
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await conn.run_sync(Base.metadata.create_all, tables=TABLES)
        await conn.execute(
            Chatbot.__table__.insert().values(
                id=bot_id,
                name="n",
                system_prompt="p",
                api_key_hash="x",
                is_active=True,
                created_at=datetime.now(timezone.utc),
            )
        )

    async def drop(conn):
        await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))

    asyncio.run(run(create))
    pooled = engine(pool_size=POOL_SIZE, max_overflow=0, pool_timeout=2)
    factory = async_sessionmaker(pooled, class_=AsyncSession, expire_on_commit=False)
    try:
        with patch("api.dependencies.AsyncSessionLocal", factory):
            yield bot_id, pooled
    finally:
        asyncio.run(run(drop))


@pytest.fixture
def model(postgres):
    """Stands in for the model and records the connections in use as it answers."""
    _, engine = postgres
    in_use = []

    async def tokens():
        in_use.append(engine.pool.checkedout())
        yield "ok"

    def stream(**kwargs):
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=MagicMock(text_stream=tokens()))
        context.__aexit__ = AsyncMock(return_value=False)
        return context

    with (
        patch("api.services.chat_service.anthropic.AsyncAnthropic") as client,
        patch("api.services.chat_service.embed", side_effect=RuntimeError("no key")),
    ):
        client.return_value.messages.stream = stream
        yield in_use


@needs_postgres
def test_more_idle_websockets_than_connections(postgres, model, mock_redis):
    bot_id, engine = postgres
    with TestClient(_app(mock_redis)) as client:
        sockets = [
            client.websocket_connect(f"/ws/chat/{bot_id}?session_id=s{i}")
            for i in range(POOL_SIZE * 3)
        ]
        entered = []
        try:
            for socket in sockets:
                entered.append(socket.__enter__())
            assert engine.pool.checkedout() == 0
            for ws in entered:
                ws.send_text("hi")
                assert _answer(ws) == ("ok", "end")
            reply = client.post(f"/chat/{bot_id}", json={"message": "hi"})
            assert reply.json()["response"] == "ok"
        finally:
            for socket in sockets[: len(entered)]:
                socket.__exit__(None, None, None)
            client.portal.call(engine.dispose)


@needs_postgres
def test_no_connection_is_held_while_the_model_answers(postgres, model, mock_redis):
    bot_id, engine = postgres
    with TestClient(_app(mock_redis)) as client:
        reply = client.post(f"/chat/{bot_id}", json={"message": "hi"})
        assert reply.json()["response"] == "ok"
        with client.websocket_connect(f"/ws/chat/{bot_id}") as ws:
            ws.send_text("hi")
            assert _answer(ws) == ("ok", "end")
        client.portal.call(engine.dispose)
    assert model == [0, 0]
