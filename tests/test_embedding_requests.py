"""What the embedder sends to Google, through the real SDK and a fake server.

The fake server answers the way the live API did on 2026-12-24: one vector per
entry in `requests`, 404 for a retired model name and 400 for over 100 entries.
From Google's docs, not seen live: 3072 numbers unless a size is asked for. Refusing
`taskType` is stricter than the live API, which accepted it; the docs say not to use it.
"""

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from google import genai
from google.genai import errors, types

from api.models.document_chunk import DocumentChunk
from api.services.embedder import embed, embed_batch


def _error(code: int, status: str, message: str, details=None) -> httpx.Response:
    error = {"code": code, "message": message, "status": status}
    if details is not None:
        error["details"] = details
    return httpx.Response(code, json={"error": error})


def _rate_limited(retry_delay: object = "2s") -> httpx.Response:
    """The live 429 on 2026-12-24 carried a `retryDelay` of about 2 seconds."""
    return _error(
        429,
        "RESOURCE_EXHAUSTED",
        "You exceeded your current quota",
        [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay}],
    )


class Batches(list):
    """The batches received; `refusals` are answered first, one per request."""

    def __init__(self) -> None:
        super().__init__()
        self.refusals: list[httpx.Response | None] = []
        self.room = 100  # texts left in the minute's quota


@pytest.fixture
def waits():
    """Seconds the embedder asked to sleep, without sleeping."""
    with patch("api.services.embedder.asyncio.sleep", new_callable=AsyncMock) as sleep:
        seconds: list[float] = []
        sleep.side_effect = seconds.append
        yield seconds


@pytest.fixture
def google():
    """Batches of texts the fake server received; one list of parts per entry."""
    batches = Batches()

    def answer(request: httpx.Request) -> httpx.Response:
        model = request.url.path.split("/")[-1].split(":")[0]
        if model != "gemini-embedding-2":
            return _error(404, "NOT_FOUND", f"models/{model} is not found")
        entries = json.loads(request.content)["requests"]
        batches.append([[p["text"] for p in e["content"]["parts"]] for e in entries])
        if batches.refusals:
            refusal = batches.refusals.pop(0)
            if refusal is not None:
                return refusal
        if batches.room < len(entries) <= 100:
            return _rate_limited()
        if len(entries) > 100:
            return _error(
                400, "INVALID_ARGUMENT", "at most 100 requests can be in one batch"
            )
        if any("taskType" in e for e in entries):
            return _error(400, "INVALID_ARGUMENT", "taskType is not supported")
        first = sum(len(b) for b in batches[:-1])
        return httpx.Response(
            200,
            json={
                "embeddings": [
                    {"values": [float(first + i)] * e.get("outputDimensionality", 3072)}
                    for i, e in enumerate(entries)
                ]
            },
        )

    client = genai.Client(
        api_key="test",
        http_options=types.HttpOptions(
            async_client_args={"transport": httpx.MockTransport(answer)}
        ),
    )
    with patch("api.services.embedder._get_client", return_value=client):
        yield batches


async def test_each_text_gets_its_own_vector(google):
    vectors = await embed_batch(["one", "two", "three"])
    assert [v[0] for v in vectors] == [0.0, 1.0, 2.0]
    assert {len(v) for v in vectors} == {DocumentChunk.__table__.c.embedding.type.dim}
    assert google == [
        [
            ["title: none | text: one"],
            ["title: none | text: two"],
            ["title: none | text: three"],
        ]
    ]


async def test_a_question_is_marked_as_a_search_query(google):
    assert len(await embed("When are you open?")) == 768
    assert google == [[["task: search result | query: When are you open?"]]]


async def test_more_than_50_texts_are_split_and_stay_in_order(google):
    vectors = await embed_batch([f"text {i}" for i in range(250)])
    assert [len(b) for b in google] == [50] * 5
    assert [v[0] for v in vectors] == [float(i) for i in range(250)]


async def test_a_missing_vector_is_an_error():
    client = MagicMock()
    client.aio.models.embed_content = AsyncMock(
        return_value=MagicMock(embeddings=[MagicMock(values=[0.1] * 768)])
    )
    with patch("api.services.embedder._get_client", return_value=client):
        with pytest.raises(RuntimeError, match="1 embeddings for 3 texts"):
            await embed_batch(["one", "two", "three"])


def _db_with_document(text: str) -> AsyncMock:
    doc = MagicMock(id=uuid.uuid4(), chatbot_id=uuid.uuid4(), content_text=text)
    db = AsyncMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=lambda: doc)
    db.add_all = MagicMock()
    return db


def _last_update(db: AsyncMock) -> dict:
    return db.execute.call_args.args[0].compile().params


async def test_every_chunk_of_a_document_is_stored(google):
    from api.services.doc_processor import process_document

    db = _db_with_document("This sentence is part of the document. " * 60)
    await process_document(uuid.uuid4(), db)

    stored = db.add_all.call_args.args[0]
    assert len(stored) > 1
    assert _last_update(db)["status"] == "processed"
    assert _last_update(db)["chunk_count"] == len(stored)


async def test_a_refused_embedding_is_shown_on_the_document(google, monkeypatch):
    from api.config import settings
    from api.services.doc_processor import process_document

    monkeypatch.setattr(settings, "embedding_model", "retired-model")
    db = _db_with_document("Some text.")
    await process_document(uuid.uuid4(), db)

    db.add_all.assert_not_called()
    assert _last_update(db)["status"] == "failed"
    assert "404" in _last_update(db)["error_message"]
    assert "retired-model is not found" in _last_update(db)["error_message"]


async def test_a_rate_limited_batch_waits_and_is_sent_again(google, waits):
    google.refusals += [None, _rate_limited("7.5s")]
    vectors = await embed_batch([f"text {i}" for i in range(150)])
    assert [len(b) for b in google] == [50, 50, 50, 50]
    assert waits == [7.5]
    assert len(vectors) == 150


async def test_a_document_finishes_when_questions_use_part_of_the_quota(google, waits):
    google.room = 99  # one chat question was counted in this minute
    assert len(await embed_batch([f"text {i}" for i in range(150)])) == 150
    assert waits == []


async def test_retries_back_off_past_a_one_minute_window_then_stop(google, waits):
    google.refusals += [_rate_limited() for _ in range(20)]
    with pytest.raises(RuntimeError, match="after 5 retries.*exceeded your current"):
        await embed_batch(["one"])
    assert waits == [2, 4, 8, 16, 32]
    assert len(google) == 6


async def test_a_delay_longer_than_a_minute_is_not_waited_for(google, waits):
    google.refusals += [_rate_limited("3600s")]
    with pytest.raises(RuntimeError, match="3600 seconds"):
        await embed_batch(["one"])
    assert waits == []
    assert len(google) == 1


@pytest.mark.parametrize("retry_delay", [None, "", "soon", "nan", "-5s", 30, {}])
async def test_an_unreadable_retry_delay_falls_back_to_backoff(
    google, waits, retry_delay
):
    google.refusals += [_rate_limited(retry_delay)]
    assert len(await embed_batch(["one"])) == 1
    assert waits == [2]


@pytest.mark.parametrize("details", [None, "quota", ["quota"], {"a": 1}])
async def test_a_429_without_retry_info_is_still_retried(google, waits, details):
    google.refusals += [_error(429, "RESOURCE_EXHAUSTED", "quota", details)]
    assert len(await embed_batch(["one"])) == 1
    assert waits == [2]


async def test_other_errors_are_not_retried(google, waits):
    google.refusals += [_error(503, "UNAVAILABLE", "overloaded")]
    with pytest.raises(errors.APIError):
        await embed_batch(["one"])
    assert waits == []


async def test_a_chat_question_is_never_retried(google, waits):
    google.refusals += [_rate_limited()]
    with pytest.raises(errors.APIError):
        await embed("When are you open?")
    assert waits == []
    assert len(google) == 1


async def test_exhausted_retries_are_shown_on_the_document(google, waits):
    from api.services.doc_processor import process_document

    google.refusals += [_rate_limited() for _ in range(20)]
    db = _db_with_document("Some text.")
    await process_document(uuid.uuid4(), db)

    db.add_all.assert_not_called()
    assert _last_update(db)["status"] == "failed"
    assert "429 after 5 retries" in _last_update(db)["error_message"]


async def _ask(question: str) -> tuple[list[str], MagicMock]:
    """Run one chat turn with a stored conversation and a stubbed model."""
    from api.services import chat_service

    conv = MagicMock(id=uuid.uuid4(), message_count=2)
    conv.needs_human_review = False
    conv.escalation_reason = None
    chatbot = MagicMock(system_prompt="Help.", slack_webhook_url=None)
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=lambda: chatbot)

    async def tokens():
        yield "answer"

    stream = AsyncMock()
    stream.__aenter__.return_value = stream
    stream.text_stream = tokens()
    model = MagicMock()
    model.messages.stream.return_value = stream

    with (
        patch.object(
            chat_service, "get_or_create_conversation", AsyncMock(return_value=conv)
        ),
        patch.object(chat_service, "get_history", AsyncMock(return_value=[])),
        patch.object(chat_service, "dispatch_event", AsyncMock()),
        patch.object(chat_service.anthropic, "AsyncAnthropic", return_value=model),
    ):
        reply = [
            t
            async for t in chat_service.stream_response(
                uuid.uuid4(), "s", question, db
            )
        ]
    return reply, conv


@pytest.mark.parametrize(
    "question, reason",
    [
        ("When are you open?", "embedding_failed"),
        ("Let me talk to a human", "explicit_request"),
    ],
)
async def test_a_question_that_cannot_be_embedded_is_marked_for_review(
    google, waits, question, reason
):
    google.refusals += [_rate_limited()]
    reply, conv = await _ask(question)

    assert reply == ["answer"]
    assert conv.needs_human_review is True
    assert conv.escalation_reason == reason
    assert waits == []
    assert len(google) == 1
