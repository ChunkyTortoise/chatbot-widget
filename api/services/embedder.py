from functools import lru_cache

from google import genai
from google.genai import types

from api.config import settings

MAX_CHARS = 2000
OUTPUT_DIM = 768
MAX_BATCH = 100  # the API answers 400 for more texts in one request


@lru_cache(maxsize=1)
def _get_client() -> genai.Client:
    return genai.Client(api_key=settings.gemini_api_key)


def _vectors(result: types.EmbedContentResponse) -> list[list[float]]:
    """Return every vector in the response; the SDK types both levels as optional."""
    vectors: list[list[float]] = []
    for item in result.embeddings or []:
        if item.values is None:
            raise RuntimeError("Gemini returned no embedding values for an input")
        vectors.append(list(item.values))
    if not vectors:
        raise RuntimeError("Gemini returned no embedding")
    return vectors


async def _embed(texts: list[str]) -> list[list[float]]:
    result = await _get_client().aio.models.embed_content(
        model=settings.embedding_model,
        # One Content per text: gemini-embedding-2 merges a list of plain strings
        # into a single vector.
        contents=[types.Content(parts=[types.Part(text=t[:MAX_CHARS])]) for t in texts],
        config=types.EmbedContentConfig(output_dimensionality=OUTPUT_DIM),
    )
    vectors = _vectors(result)
    if len(vectors) != len(texts):
        raise RuntimeError(
            f"Gemini returned {len(vectors)} embeddings for {len(texts)} texts"
        )
    return vectors


# gemini-embedding-2 has no task_type setting. Google's docs put the task in the
# text, and queries and documents must keep these matching formats:
# https://ai.google.dev/gemini-api/docs/embeddings#task-types-embeddings-2
async def embed(text: str) -> list[float]:
    """Embed a search query."""
    return (await _embed([f"task: search result | query: {text}"]))[0]


async def embed_batch(texts: list[str]) -> list[list[float]]:
    """Embed document chunks, one vector per text, in the same order."""
    documents = [f"title: none | text: {t}" for t in texts]
    vectors: list[list[float]] = []
    for start in range(0, len(documents), MAX_BATCH):
        vectors += await _embed(documents[start : start + MAX_BATCH])
    return vectors
