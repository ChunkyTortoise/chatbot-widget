# Case Study: Embeddable AI Chatbot Widget SaaS

**One-liner:** A historical learning project: a FastAPI chat API with pgvector retrieval, a Shadow DOM widget, Stripe subscriptions and a Next.js dashboard.

There is no hosted version now. The test counts are in the [README](README.md#tests).

---

## Problem

A site owner wants an AI chat on an existing page without rebuilding the page, and without the chat and the page breaking each other's styles.

## Solution

A single `<script>` tag adds a Shadow DOM widget to a page. The widget connects over a WebSocket (`/api/v1/ws/chat/{id}`) to a FastAPI backend with a RAG pipeline (pgvector + Gemini embeddings), Stripe billing, and a Next.js dashboard for management.

---

## Architecture

```
End User's Website
  Widget (Shadow DOM, vanilla JS)
  WebSocket streaming  |  session persistence  |  mobile responsive
        |
        v  WS / REST
FastAPI Backend (Python 3.12, async)
  Auth (Supabase JWT)  |  Billing (Stripe)  |  Quota Enforcement
  RAG Pipeline: chunk -> embed -> retrieve -> Claude LLM
        |
  PostgreSQL 16 + pgvector  |  Redis 7  |  Gemini Embedding (768-dim)
        ^
  Next.js 16.2 Dashboard (TypeScript, Tailwind, Recharts)
```

---

## Key Decisions and Tradeoffs

### 1. Shadow DOM vs. iframe for Widget Isolation

**Chose:** Shadow DOM
**Alternatives considered:** iframe (also isolates JavaScript, needs message passing), plain DOM injection (no isolation)

Shadow DOM keeps the widget's styles and the page's styles apart without a second document. The tradeoff is no JavaScript isolation from the host page: the shadow root is open, so page scripts can read and change the widget.

Load time against an iframe has not been measured.

### 2. pgvector vs. ChromaDB vs. Pinecone for Vector Storage

**Chose:** pgvector on PostgreSQL 16
**Alternatives considered:** ChromaDB (simpler, no managed hosting), Pinecone (managed, expensive)

pgvector runs as a PostgreSQL extension, meaning one database handles both relational data (chatbots, conversations, users, billing) and vector similarity search. No additional infrastructure to manage. ChromaDB and Pinecone would each add a second service to run or pay for.

Result: one database and 768-dim Gemini embeddings searched by cosine distance. Migration 004 adds an HNSW index; a database created by the API at startup, without the migrations, does not have it.

### 3. Gemini Embedding vs. OpenAI Embedding

**Chose:** Google `gemini-embedding-2` (768-dim)
**Alternatives considered:** OpenAI `text-embedding-3-small` (1536-dim), Sentence Transformers (local)

At 768 dimensions the vectors take half the storage of 1536-dimension ones. A local model would remove the API dependency but needs its own compute. Retrieval quality has not been compared between the options.

Result: smaller vectors, and separate providers for the answer (Claude) and the embeddings (Gemini).

### 4. WebSocket Streaming vs. SSE vs. REST Polling

**Chose:** WebSocket for real-time token streaming
**Alternatives considered:** Server-Sent Events (simpler, one-directional), REST polling (highest latency)

One connection carries the messages, the streamed answer and a heartbeat. SSE would also work for one-way streaming. The widget implements automatic reconnection with exponential backoff for reliability.

Result: the answer appears as it is generated. Time to first token has not been measured.

### 5. Webhook delivery

Not built. The chat flow logs `conversation.started` and `message.created` at the point where a delivery step could be added (`api/services/webhook_dispatcher.py`).

---

## RAG Pipeline Deep Dive

**Ingestion Flow:**
1. User uploads PDF/TXT via dashboard
2. `pdf_text.py` reads PDF text with PyMuPDF in a separate process with page, text and time limits
3. `chunker.py` splits at sentence ends into chunks of about 400 characters, with up to 50 words of overlap
4. `embedder.py` generates one 768-dim vector per chunk with `gemini-embedding-2`, up to 50 chunks per request
5. Chunks stored in `document_chunks` table with pgvector

**Retrieval Flow:**
1. User sends message via widget
2. Message embedded via Gemini (same model as ingestion)
3. `retriever.py` performs cosine similarity search against chatbot's chunks
4. Top-5 chunks added as context in front of the user message sent to Claude
5. If the best chunk distance is above 0.7, the question cannot be embedded, or the user asks for a person, the chat code marks the conversation for human review in memory only. No table stores the mark, and nobody is notified

---

## Multi-Tenant Security Model

- **Tenant isolation**: Documents, chunks and conversations carry a `chatbot_id` foreign key, and the owner routes check that the caller owns the chatbot.
- **Auth layers**: Supabase JWT for dashboard users, SHA-256 hashed API keys for widget embed authentication.
- **API key design**: Raw keys are never stored. The key in the embed snippet is public and optional: a wrong key is refused, a missing one is not. Chat is limited to 30 messages per 60 seconds per client address, 10 per session, and by month: the owner's plan (100 to 50,000), or 5,000 for a chatbot with no owner. A message is at most 4,000 characters and counts before the model is called.
- **Admin separation**: `X-Admin-Key` header for management endpoints, JWT bearer for user-scoped endpoints.

---

## SaaS Billing Architecture

Three tiers enforced via Redis-cached plan state:

| | Free | Pro | Business |
|---|---|---|---|
| Messages/month | 100 | 5,000 | 50,000 |
| Chatbots | 1 | 5 | Unlimited |
| Knowledge base | 10MB | 500MB | Unlimited |

- **Stripe Checkout** creates subscription sessions
- **Stripe Customer Portal** handles plan changes and cancellations
- **Webhook handler** processes `customer.subscription.created/updated/deleted` events
- **Quota enforcement**: Redis TTL-based monthly counters
- **Knowledge base quota**: Per-plan document size limits checked at upload time

---

## Testing Strategy

Python (pytest) and TypeScript (Vitest):

- **Unit tests**: chat service, chunker, document processor, quotas, settings
- **Route tests**: mock database, Redis and model; the chat connection, conversation and migration tests also run on PostgreSQL in CI
- **Contract tests**: the widget's WebSocket path and the README's route table are checked against the routes the API serves
- **Security tests**: rate limiting, quotas, JWT checks, API key checks, deploy defaults
- **CI gates**: 80% coverage floor (`--cov-fail-under=80`), mypy type-checking, bandit security scan, pip-audit dependency audit

---

## Limits and sizes

| Item | Value |
|--------|-------|
| Widget script | 11.3 KB minified with terser, 4.0 KB gzipped |
| Widget isolation method | Shadow DOM |
| Embedding dimensions | 768 (Gemini) |
| RAG retrieval | pgvector cosine distance, top 5 chunks |
| Rate limiting | 30 messages per 60 seconds per client address, 10 per session (Redis-backed) |
| Quota check | Redis counter per message |

---

## What I Would Improve

1. **Multi-provider LLM routing**: Add configurable primary/fallback providers (Claude -> Gemini -> GPT) with automatic failover and per-provider cost tracking.
2. **Conversation handoff UI**: Build a live agent interface where support staff can take over from the AI mid-conversation, with socket-based real-time messaging.
3. **Widget A/B testing**: Test different welcome messages, system prompts, or chat flows to optimize conversion rates.
4. **Response quality evaluation**: Integrate RAGAS or custom evaluation framework to measure RAG retrieval quality and answer accuracy at scale.
5. **Horizontal scaling**: Current architecture is single-process. Add Redis pub/sub for WebSocket fanout across multiple API instances behind a load balancer.

---

## Links

- **GitHub**: [ChunkyTortoise/chatbot-widget](https://github.com/ChunkyTortoise/chatbot-widget)
- **Demo**: local only (`DEMO_MODE=true` + `GET /demo`); no public hosted dashboard currently
- **License**: MIT
