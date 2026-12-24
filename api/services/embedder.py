import asyncio
import logging
import math
from functools import lru_cache

from google import genai
from google.genai import errors, types

from api.config import settings

MAX_CHARS = 2000
OUTPUT_DIM = 768
# The API takes 100 texts in one request. Half that, so that chat questions counted
# in the same minute cannot keep a batch over a 100-texts-a-minute quota.
MAX_BATCH = 50
# Waits before each retry of a rate-limited document batch. Together they pass the
# one-minute quota window even when Google asks for only a few seconds.
BACKOFF_SECONDS = (2, 4, 8, 16, 32)
MAX_WAIT_SECONDS = 60  # a longer retryDelay is not a per-minute limit

logger = logging.getLogger(__name__)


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


def _retry_delay(error: errors.APIError) -> float:
    """Seconds in the error's RetryInfo.retryDelay ("2s"), or 0 if unreadable."""
    try:
        for detail in error.details["error"]["details"]:
            if detail.get("@type", "").endswith("google.rpc.RetryInfo"):
                seconds = float(detail["retryDelay"].removesuffix("s"))
                return seconds if math.isfinite(seconds) else 0.0
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    return 0.0


async def _embed_with_retry(texts: list[str]) -> list[list[float]]:
    """Embed one document batch, waiting out Google's rate limit a few times.

    Written here because the SDK's retry_options backs off without reading retryDelay.
    """
    for retry, backoff in enumerate(BACKOFF_SECONDS):
        try:
            return await _embed(texts)
        except errors.APIError as e:
            if e.code != 429:
                raise
            asked = _retry_delay(e)
            if asked > MAX_WAIT_SECONDS:
                raise RuntimeError(
                    f"Gemini asked to wait {asked:.0f} seconds. "
                    f"Upload the document again later. {e}"
                ) from e
            wait = max(asked, backoff)
            logger.warning(
                f"Gemini rate limit, retry {retry + 1} in {wait:.0f} seconds"
            )
            await asyncio.sleep(wait)
    try:
        return await _embed(texts)
    except errors.APIError as e:
        if e.code != 429:
            raise
        raise RuntimeError(
            f"Gemini still answered 429 after {len(BACKOFF_SECONDS)} retries. "
            f"Upload the document again later. {e}"
        ) from e


# gemini-embedding-2 has no task_type setting. Google's docs put the task in the
# text, and queries and documents must keep these matching formats:
# https://ai.google.dev/gemini-api/docs/embeddings#task-types-embeddings-2
async def embed(text: str) -> list[float]:
    """Embed a search query."""
    return (await _embed([f"task: search result | query: {text}"]))[0]


async def embed_batch(texts: list[str]) -> list[list[float]]:
    """Embed document chunks, one vector per text, in the same order.

    Retries a rate limit. embed() does not, so a chat question never waits.
    """
    documents = [f"title: none | text: {t}" for t in texts]
    vectors: list[list[float]] = []
    for start in range(0, len(documents), MAX_BATCH):
        vectors += await _embed_with_retry(documents[start : start + MAX_BATCH])
    return vectors
