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
from google.genai import types

from api.models.document_chunk import DocumentChunk
from api.services.embedder import embed, embed_batch


def _error(code: int, status: str, message: str) -> httpx.Response:
    return httpx.Response(
        code, json={"error": {"code": code, "message": message, "status": status}}
    )


@pytest.fixture
def google():
    """Batches of texts the fake server received; one list of parts per entry."""
    batches: list[list[list[str]]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        model = request.url.path.split("/")[-1].split(":")[0]
        if model != "gemini-embedding-2":
            return _error(404, "NOT_FOUND", f"models/{model} is not found")
        entries = json.loads(request.content)["requests"]
        batches.append([[p["text"] for p in e["content"]["parts"]] for e in entries])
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


async def test_more_than_100_texts_are_split_and_stay_in_order(google):
    vectors = await embed_batch([f"text {i}" for i in range(250)])
    assert [len(b) for b in google] == [100, 100, 50]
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
