"""Limits on chat, sessions, accounts and uploads, through the routes that apply them."""

import runpy
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from jose import jwt
from starlette.datastructures import UploadFile
from starlette.testclient import TestClient

from api.config import settings
from api.dependencies import get_db, get_redis, get_session_factory
from api.main import app
from tests.conftest import session_factory

ROOT = Path(__file__).resolve().parent.parent
MB = 1024 * 1024


class CountingRedis:
    """The few Redis commands the limits use, with real counting."""

    def __init__(self):
        self.values = {}

    async def get(self, key):
        value = self.values.get(key)
        return None if value is None else str(value)

    async def incr(self, key):
        self.values[key] = int(self.values.get(key, 0)) + 1
        return self.values[key]

    async def expire(self, key, seconds):
        return True

    async def ttl(self, key):
        return 60


@pytest.fixture
def redis():
    return CountingRedis()


@pytest.fixture
def bot(mock_db):
    chatbot = MagicMock()
    chatbot.id = uuid.uuid4()
    chatbot.owner_email = None
    chatbot.is_active = True
    chatbot.api_key_hash = "x"
    mock_db.execute.return_value.scalar_one_or_none.return_value = chatbot
    return chatbot


@pytest.fixture
def model():
    """Stands in for the model call and records (session_id, message)."""
    calls = []

    async def answer(chatbot_id, session_id, message, db):
        calls.append((session_id, message))
        yield "ok"

    with patch("api.routes.chat.stream_response", side_effect=answer):
        yield calls


@pytest.fixture
def overrides(mock_db, redis):
    async def override_get_db():
        yield mock_db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_session_factory] = lambda: session_factory(mock_db)
    app.dependency_overrides[get_redis] = lambda: redis
    yield
    app.dependency_overrides.clear()


def _client(address="203.0.113.7", **kwargs):
    return AsyncClient(
        transport=ASGITransport(app=app, client=(address, 5000)),
        base_url="http://test",
        **kwargs,
    )


async def _send(client, bot, session_id=None, message="hi", headers=None):
    body = {"message": message}
    if session_id is not None:
        body["session_id"] = session_id
    return await client.post(f"/api/v1/chat/{bot.id}", json=body, headers=headers)


# --- Chat limits ------------------------------------------------------------


async def test_new_session_ids_do_not_reset_the_address_limit(
    overrides, bot, model, monkeypatch
):
    monkeypatch.setitem(vars(settings), "chat_messages_per_address", 3)
    async with _client() as client:
        codes = [
            (await _send(client, bot, f"s{i}")).status_code for i in range(5)
        ]
    assert codes == [200, 200, 200, 429, 429]
    assert len(model) == 3


async def test_the_address_limit_is_per_address(overrides, bot, model, monkeypatch):
    monkeypatch.setitem(vars(settings), "chat_messages_per_address", 1)
    async with _client("203.0.113.7") as one, _client("203.0.113.8") as two:
        codes = [(await _send(c, bot)).status_code for c in (one, one, two)]
    assert codes == [200, 429, 200]


async def test_a_forwarded_header_alone_does_not_change_the_address(
    overrides, bot, model, monkeypatch
):
    monkeypatch.setitem(vars(settings), "chat_messages_per_address", 1)
    async with _client() as client:
        codes = [
            (
                await _send(client, bot, headers={"X-Forwarded-For": f"198.51.100.{i}"})
            ).status_code
            for i in range(2)
        ]
    assert codes == [200, 429]


async def test_behind_a_proxy_the_proxy_entry_is_used(
    overrides, bot, model, monkeypatch
):
    """The proxy appends the real address on the right; the rest is caller input."""
    monkeypatch.setitem(vars(settings), "chat_messages_per_address", 1)
    monkeypatch.setitem(vars(settings), "trusted_proxy_hops", 1)
    sent = ["1.1.1.1, 198.51.100.1", "2.2.2.2, 198.51.100.1", "198.51.100.2"]
    async with _client("172.18.0.1") as client:
        codes = [
            (await _send(client, bot, headers={"X-Forwarded-For": value})).status_code
            for value in sent
        ]
    assert codes == [200, 429, 200]


@pytest.mark.parametrize("owner_email", [None, ""])
async def test_a_chatbot_without_an_owner_has_a_monthly_limit(
    overrides, bot, model, monkeypatch, owner_email
):
    monkeypatch.setitem(vars(settings), "unowned_chatbot_monthly_messages", 2)
    bot.owner_email = owner_email
    codes = []
    for i in range(3):  # a new address each time
        async with _client(f"203.0.113.{i}") as client:
            codes.append((await _send(client, bot, f"s{i}")).status_code)
    assert codes == [200, 200, 429]
    assert len(model) == 2


async def test_usage_is_counted_before_the_model_is_called(overrides, bot, redis):
    bot.owner_email = "owner@example.com"
    seen = []

    async def answer(*args):
        seen.append([k for k in redis.values if k.startswith("quota:owner@")])
        yield "ok"

    with patch("api.routes.chat.stream_response", side_effect=answer):
        async with _client() as client:
            assert (await _send(client, bot)).status_code == 200
    assert len(seen) == 1 and len(seen[0]) == 1


async def test_message_length_limit_over_rest(overrides, bot, model):
    async with _client() as client:
        assert (await _send(client, bot, message="a" * 4000)).status_code == 200
        assert (await _send(client, bot, message="a" * 4001)).status_code == 422
    assert len(model) == 1


@pytest.fixture
def ws_client(overrides):
    # Without the lifespan, which needs a database.
    return TestClient(app)


def _answer(ws):
    frames = []
    while not frames or frames[-1]["type"] not in ("end", "error"):
        frames.append(ws.receive_json())
    return frames[-1]


def test_websocket_reconnects_do_not_reset_the_limits(
    ws_client, bot, model, monkeypatch
):
    monkeypatch.setitem(vars(settings), "chat_messages_per_address", 2)
    results = []
    for i in range(3):
        with ws_client.websocket_connect(
            f"/api/v1/ws/chat/{bot.id}?session_id=s{i}"
        ) as ws:
            ws.send_text("hi")
            results.append(_answer(ws)["type"])
    assert results == ["end", "end", "error"]
    assert len(model) == 2


def test_websocket_unowned_monthly_limit(ws_client, bot, model, monkeypatch):
    monkeypatch.setitem(vars(settings), "unowned_chatbot_monthly_messages", 1)
    with ws_client.websocket_connect(f"/api/v1/ws/chat/{bot.id}?session_id=s") as ws:
        ws.send_text("one")
        assert _answer(ws)["type"] == "end"
        ws.send_text("two")
        assert _answer(ws)["type"] == "error"
    assert len(model) == 1


def test_websocket_message_length_limit_keeps_the_connection(ws_client, bot, model):
    with ws_client.websocket_connect(f"/api/v1/ws/chat/{bot.id}?session_id=s") as ws:
        ws.send_text("a" * 4001)
        assert _answer(ws)["type"] == "error"
        ws.send_text("short")
        assert _answer(ws)["type"] == "end"
    assert [message for _, message in model] == ["short"]


# --- Sessions ---------------------------------------------------------------


@pytest.mark.parametrize("sent", [None, "", "   ", "default"])
async def test_callers_without_a_session_get_separate_ones(
    overrides, bot, model, sent
):
    async with _client() as client:
        replies = [(await _send(client, bot, sent)).json() for _ in range(2)]
    returned = [reply["session_id"] for reply in replies]
    assert returned[0] != returned[1]
    assert [session for session, _ in model] == returned
    assert all(value.strip() and len(value) <= 100 for value in returned)


async def test_null_session_id_gets_a_new_session(overrides, bot, model):
    async with _client() as client:
        reply = await client.post(
            f"/api/v1/chat/{bot.id}", json={"message": "hi", "session_id": None}
        )
    assert reply.status_code == 200
    assert reply.json()["session_id"]


async def test_a_returned_session_id_continues_the_conversation(overrides, bot, model):
    async with _client() as client:
        first = (await _send(client, bot)).json()["session_id"]
        assert (await _send(client, bot, first)).json()["session_id"] == first
    assert [session for session, _ in model] == [first, first]


async def test_session_id_fits_the_column(overrides, bot, model):
    async with _client() as client:
        assert (await _send(client, bot, "s" * 100)).status_code == 200
        assert (await _send(client, bot, "s" * 101)).status_code == 422


@pytest.mark.parametrize("query", ["", "?session_id=", "?session_id=default"])
def test_websockets_without_a_session_get_separate_ones(ws_client, bot, model, query):
    for _ in range(2):
        with ws_client.websocket_connect(f"/api/v1/ws/chat/{bot.id}{query}") as ws:
            ws.send_text("hi")
            assert _answer(ws)["type"] == "end"
    sessions = [session for session, _ in model]
    assert len(set(sessions)) == 2


def test_websocket_rejects_a_session_id_longer_than_the_column(ws_client, bot, model):
    with pytest.raises(Exception) as closed:
        with ws_client.websocket_connect(
            f"/api/v1/ws/chat/{bot.id}?session_id={'s' * 101}"
        ) as ws:
            ws.send_text("hi")
            ws.receive_json()
    assert getattr(closed.value, "code", None) == 4000


# --- Accounts ---------------------------------------------------------------


def _token(**claims):
    payload = {
        "sub": str(uuid.uuid4()),
        "role": "authenticated",
        "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        **claims,
    }
    return {
        "Authorization": f"Bearer {jwt.encode(payload, 'dev-jwt-secret', 'HS256')}"
    }


NO_EMAIL = [{}, {"email": ""}, {"email": "  "}, {"email": None}, {"email": 7}]


@pytest.mark.parametrize("claims", NO_EMAIL)
@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/api/v1/chatbots"),
        ("POST", "/api/v1/chatbots/me"),
        ("GET", "/api/v1/chatbots/{id}/documents"),
        ("DELETE", "/api/v1/chatbots/{id}"),
        ("GET", "/api/v1/chatbots/{id}/conversations"),
        ("GET", "/billing/status"),
    ],
)
async def test_account_routes_need_an_email_in_the_token(
    overrides, bot, mock_db, claims, method, path
):
    body = {"name": "n", "system_prompt": "p"} if method == "POST" else None
    async with _client(headers=_token(**claims)) as client:
        reply = await client.request(method, path.format(id=bot.id), json=body)
    assert reply.status_code == 403
    mock_db.execute.assert_not_called()


# --- Uploads ----------------------------------------------------------------


@pytest.fixture
def reads():
    """Bytes returned by each UploadFile.read call."""
    sizes = []
    original = UploadFile.read

    async def read(self, size=-1):
        data = await original(self, size)
        sizes.append(len(data))
        return data

    with patch.object(UploadFile, "read", read):
        yield sizes


async def test_a_file_just_over_the_limit_is_refused_unread(
    overrides, bot, admin_headers, reads
):
    async with _client(headers=admin_headers) as client:
        reply = await client.post(
            f"/api/v1/chatbots/{bot.id}/documents",
            files={"file": ("big.txt", b"x" * (10 * MB + 1), "text/plain")},
        )
    assert reply.status_code == 413
    assert reads == []


async def test_a_body_over_the_limit_stops_before_it_is_received(
    overrides, bot, admin_headers
):
    """No Content-Length: the bytes are counted as they arrive."""
    sent = 0

    async def body():
        nonlocal sent
        yield (
            b'--b\r\nContent-Disposition: form-data; name="file"; '
            b'filename="big.txt"\r\n\r\n'
        )
        for _ in range(40):
            sent += 1
            yield b"x" * MB
        yield b"\r\n--b--\r\n"

    headers = {**admin_headers, "Content-Type": "multipart/form-data; boundary=b"}
    async with _client(headers=headers) as client:
        reply = await client.post(
            f"/api/v1/chatbots/{bot.id}/documents", content=body()
        )
    assert reply.status_code == 413
    assert sent < 15


async def test_a_declared_length_over_the_limit_is_refused_without_reading():
    from api.main import app as whole_app

    received = 0
    status = []

    async def receive():
        nonlocal received
        received += 1
        return {"type": "http.request", "body": b"x", "more_body": True}

    async def send(message):
        if message["type"] == "http.response.start":
            status.append(message["status"])

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"/api/v1/chatbots/{uuid.uuid4()}/documents",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"multipart/form-data; boundary=b"),
            (b"content-length", str(40 * MB).encode()),
        ],
        "client": ("203.0.113.7", 1),
        "server": ("test", 80),
    }

    async def bounded_receive():
        if received > 100:
            return {"type": "http.disconnect"}
        return await receive()

    await whole_app(scope, bounded_receive, send)
    assert status == [413]
    assert received <= 1


async def test_a_file_at_the_limit_is_accepted(
    overrides, bot, admin_headers, mock_db
):
    async def refresh(doc):
        doc.chunk_count = 0

    mock_db.refresh.side_effect = refresh
    mock_db.add = MagicMock()
    with patch("api.routes.documents._process_document_background", MagicMock()), patch(
        "api.routes.documents.asyncio.create_task"
    ):
        async with _client(headers=admin_headers) as client:
            reply = await client.post(
                f"/api/v1/chatbots/{bot.id}/documents",
                files={"file": ("full.txt", b"x" * (10 * MB), "text/plain")},
            )
    assert reply.status_code == 200


# --- Admin page -------------------------------------------------------------


class Stopped(Exception):
    pass


def test_admin_page_asks_for_the_key(monkeypatch):
    """The page starts with an empty key field whatever the environment holds."""
    monkeypatch.setenv("ADMIN_KEY", "key-from-the-environment")
    page = MagicMock()
    page.sidebar.text_input.side_effect = lambda label, value="", **kwargs: value
    page.stop.side_effect = Stopped
    page.tabs.side_effect = AssertionError("the page opened without a key")
    monkeypatch.setitem(sys.modules, "streamlit", page)

    with pytest.raises(Stopped):
        runpy.run_path(str(ROOT / "admin" / "app.py"))

    assert "key-from-the-environment" not in repr(page.mock_calls)


class Opened(Exception):
    pass


@pytest.fixture
def admin_page(monkeypatch, overrides):
    """Runs the page with these sidebar entries. Its requests go to the real API app."""
    api = TestClient(app)
    monkeypatch.setenv("API_BASE_URL", "http://api.test/")

    def run(typed, get=None):
        sent = []

        def api_get(url, **kwargs):
            sent.append(url)
            if get:
                return get(url)
            path = url.removeprefix("http://api.test")
            return api.get(path, headers=kwargs.get("headers"))

        page = MagicMock()
        page.session_state = {}
        page.sidebar.text_input.side_effect = (
            lambda label, value="", **kwargs: typed.get(label, value)
        )
        page.stop.side_effect = Stopped
        page.tabs.side_effect = Opened
        monkeypatch.setitem(sys.modules, "streamlit", page)
        monkeypatch.setattr(httpx, "get", api_get)
        with pytest.raises((Stopped, Opened)) as result:
            runpy.run_path(str(ROOT / "admin" / "app.py"))
        return result.type, sent, page

    return run


@pytest.mark.parametrize("key", ["wrong", "dev-admin-ke", "clé"])
def test_admin_page_stays_closed_for_a_wrong_key(admin_page, key):
    result, _, _ = admin_page({"Admin Key": key})
    assert result is Stopped


def test_admin_page_opens_for_the_right_key(admin_page):
    result, sent, _ = admin_page({"Admin Key": "dev-admin-key"})
    assert result is Opened
    assert len(sent) == 1


def test_admin_page_stays_closed_when_the_api_does_not_answer(admin_page):
    def fail(url):
        raise httpx.ConnectError(f"cannot connect to {url}")

    result, _, page = admin_page({"Admin Key": "dev-admin-key"}, fail)
    assert result is Stopped
    assert "api.test" not in repr(page.mock_calls)


@pytest.mark.parametrize("status", [200, 302, 404, 500])
def test_admin_page_stays_closed_when_something_else_answers(admin_page, status):
    result, _, _ = admin_page(
        {"Admin Key": "dev-admin-key"}, lambda url: httpx.Response(status)
    )
    assert result is Stopped


def test_admin_page_takes_the_address_from_the_environment_only(admin_page):
    typed = {"Admin Key": "dev-admin-key", "API URL": "http://typed.test/any?x="}
    _, sent, page = admin_page(typed)
    assert sent and all(url.startswith("http://api.test/api/") for url in sent)
    assert "API URL" not in repr(page.mock_calls)


async def test_admin_key_check(overrides):
    async with _client() as client:
        path = "/api/v1/admin/check"
        right = await client.get(path, headers={"X-Admin-Key": "dev-admin-key"})
        wrong = await client.get(path, headers={"X-Admin-Key": "wrong"})
        missing = await client.get(path)
    assert [r.status_code for r in (right, wrong, missing)] == [204, 403, 422]
