# ADR 0004: Gemini Embedding over OpenAI for Vectors

**Status:** Accepted
**Date:** 2025-12-15
**Decision Makers:** Cayman Roden

## Context

The RAG pipeline requires an embedding model to convert document chunks and user queries into vectors for similarity search. Two primary options were evaluated:

| Model | Dimensions | Runs where | Provider |
|-------|-----------|------|---------|
| **Gemini Embedding** | 768 | API | Google |
| **OpenAI text-embedding-3-small** | 1536 | API | OpenAI |
| **Sentence Transformers (local)** | Variable | Own hardware | None |

## Decision

Use Google's `gemini-embedding-2` (768-dim) via the `google-genai` SDK.

Implementation in `api/services/embedder.py`:
- One function for a search query and one for document chunks. Each puts the task in the text, in the format Google documents for `gemini-embedding-2`
- Each chunk is sent as its own `Content`, at most 100 per request, and a response with a different number of vectors is an error
- Output dimensionality fixed at 768
- Input truncation at 2,000 characters per text, including the task format (about 20 to 30 characters)
- Client singleton with `lru_cache` to avoid repeated initialization

## Consequences

**Benefits:**
- 768-dim vectors use 50% less storage than OpenAI's 1536-dim, reducing pgvector index size and memory usage
- Decouples embedding provider from LLM provider (Claude for generation, Gemini for embeddings) -- no single-vendor dependency
- Separate query and document formats are meant for searches where the query is much shorter than the document

**Tradeoffs:**
- Retrieval quality has not been compared with the other options.
- Google API dependency for a critical pipeline component. Mitigated by the embedding interface being one small file -- swapping to OpenAI or a local model requires changing one function.
- 2,000 character truncation limit is conservative. Longer chunks would require splitting or a model with larger context. Current chunk size (about 400 characters plus up to 50 words of overlap) usually stays within this limit, but text without sentence ends, such as a long table, is not split and is cut off when embedded.

**Configuration:**
- RAG confidence threshold: 0.7 cosine distance (`rag_low_confidence_threshold` in `api/config.py`)

**Not measured:** retrieval precision and embedding latency.

## Update, 2026-12-24: `gemini-embedding-2-preview` to `gemini-embedding-2`

Google lists the preview model as [shut down on 2026-11-06](https://ai.google.dev/gemini-api/docs/deprecations). The same page says requests for it are routed to `gemini-embedding-2`, but our test request on 2026-12-24 (`google-genai` 3.12.0, API version `v1`) got 404, and a document uploaded that way fails.

The name was not the only problem. For version 2 models, the SDK (tested with `google-genai` 3.12.0) merges a list of plain strings into one input, and the API returns one vector for all of them. A document with several chunks was then marked as processed with only its first chunk stored.

**Existing documents:** Google says [both names share one embedding space](https://ai.google.dev/gemini-api/docs/changelog), so the change of name alone does not need new vectors. Documents embedded by the older code still do, because chunks can be missing and the text format has changed. Delete them and upload them again; there is no migration.

**Checked:** three sentences and one question were sent to the live API, and the returned vectors were searched in PostgreSQL with pgvector. The matching sentence came first (cosine distance 0.247, the others 0.335 and 0.360). This is one example, not a measure of retrieval quality. The 0.7 confidence threshold has not been checked against unrelated questions.
