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

Use Google Gemini Embedding API (768-dim) via the `google-genai` SDK.

Implementation in `api/services/embedder.py`:
- Single and batch embedding functions with configurable task types (`RETRIEVAL_DOCUMENT` for ingestion, `RETRIEVAL_QUERY` for search)
- Output dimensionality fixed at 768
- Input truncation at 2,000 characters per chunk
- Client singleton with `lru_cache` to avoid repeated initialization

## Consequences

**Benefits:**
- 768-dim vectors use 50% less storage than OpenAI's 1536-dim, reducing pgvector index size and memory usage
- Decouples embedding provider from LLM provider (Claude for generation, Gemini for embeddings) -- no single-vendor dependency
- Task-type-aware embeddings (RETRIEVAL_DOCUMENT vs RETRIEVAL_QUERY) are meant for searches where the query is much shorter than the document

**Tradeoffs:**
- Retrieval quality has not been compared with the other options.
- Google API dependency for a critical pipeline component. Mitigated by the embedding interface being one small file -- swapping to OpenAI or a local model requires changing one function.
- 2,000 character truncation limit is conservative. Longer chunks would require splitting or a model with larger context. Current chunk size (about 400 characters plus up to 50 words of overlap) stays well within this limit.

**Configuration:**
- RAG confidence threshold: 0.7 cosine distance (`rag_low_confidence_threshold` in `api/config.py`)

**Not measured:** retrieval precision and embedding latency.
