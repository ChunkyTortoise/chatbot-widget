> Historical learning project, not representative of current production work. Start here: [llm-reviewer-path](https://github.com/ChunkyTortoise/llm-reviewer-path) and [DocExtract](https://github.com/ChunkyTortoise/docextract).

![Tests](https://img.shields.io/badge/CI%20tests-316%20passing-brightgreen)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-0.141-009688)
![Next.js](https://img.shields.io/badge/Next.js-16.2-000000)
![Claude](https://img.shields.io/badge/Claude-Sonnet-blueviolet)
![CI](https://github.com/ChunkyTortoise/chatbot-widget/actions/workflows/ci.yml/badge.svg)

# Chatbot Widget SaaS

Embeddable AI chat widget with a FastAPI backend: auth, billing, RAG knowledge base, analytics, and a Next.js 16 dashboard. The widget is added with a `<script>` tag. The backend uses Claude, pgvector retrieval, and Stripe subscriptions.

The widget opens a WebSocket to `/api/v1/ws/chat/{id}` on the host its script was loaded from, and the answer streams back into the chat window.

```html
<script src="https://your-api.com/widget/chatbot.min.js"
        data-chatbot-id="YOUR_CHATBOT_ID"
        data-api-key="YOUR_API_KEY"
        data-primary-color="#2563EB"
        data-title="Chat with us"></script>
```

## Try it without an API key

Run the Python tests. They need Python 3.12 and no database, key or network service (the few that need PostgreSQL or Linux are skipped):

```bash
git clone https://github.com/ChunkyTortoise/chatbot-widget.git
cd chatbot-widget
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest tests -q
```

Then chat through the widget. PostgreSQL and Redis run in Docker, and a small stub ([`tests/stub_model.py`](tests/stub_model.py)) stands in for Claude, so the answer is a fixed sentence that repeats your message:

```bash
docker compose up -d --wait db redis
python tests/stub_model.py &
ANTHROPIC_BASE_URL=http://127.0.0.1:8099 ANTHROPIC_API_KEY=stub \
  ENVIRONMENT=development DEMO_MODE=true uvicorn api.main:app
# open http://localhost:8000/demo and click the chat bubble
```

Leave out `ANTHROPIC_BASE_URL` and set a real `ANTHROPIC_API_KEY` to get answers from Claude.

---

## Architecture

```mermaid
graph TB
    Widget["Widget (Shadow DOM, zero deps)"] -->|"WebSocket / REST"| API
    Dashboard["Next.js 16.2 Dashboard"] -->|"Supabase JWT"| API

    subgraph Backend["FastAPI Backend · Python 3.12"]
        API["Auth (Supabase JWT) · Billing (Stripe) · Quota Enforcement"]
        RAG["RAG Pipeline: chunk → embed → retrieve → Claude LLM"]
        API --- RAG
    end

    RAG --> PG[("PostgreSQL 16 + pgvector<br/>768-dim Gemini Embeddings")]
    RAG --> Redis[("Redis 7<br/>Rate limits · Quotas · Plans")]
    RAG --> Claude["Claude Sonnet + Gemini Embedding API"]
```

See [Architecture Decision Records](docs/adr/) for detailed rationale behind key technical choices.

### Shadow DOM Widget Isolation

The embeddable chat widget uses Shadow DOM so its styles and the host page's styles stay separate:
- No framework dependency
- Not a security boundary: the shadow root is open, so scripts on the host page can read and change the widget
- Embed: `<script src="https://your-api.com/widget/chatbot.min.js" data-chatbot-id="..."></script>`

### Dashboard chatbot page

Each chatbot has a page in the dashboard with:
- A settings form for name, system prompt, welcome message, primary color, and widget title
- A copy button for the `<script>` embed snippet (the snippet does not include the API key)
- Conversation and message counts, and a daily message chart
- Links to the knowledge base and conversation pages

## Where to look

| Area | Files | What is there |
|------|-------|---------------|
| **SaaS features** | Widget embed ([`widget/src/chatbot.js`](widget/src/chatbot.js)), REST and WebSocket chat routes, Stripe billing | Embed script, auth, billing, RAG, analytics |
| **RAG / Retrieval** | Embedder service ([`api/services/embedder.py`](api/services/embedder.py)), chunker, pgvector retrieval | RAG pipeline with Gemini embeddings and cosine similarity |
| **Backend / API** | FastAPI app ([`api/main.py`](api/main.py)), async SQLAlchemy models, Redis rate limits and quotas | Async Python, Pydantic validation, WebSocket streaming |
| **Widget** | [`widget/src/chatbot.js`](widget/src/chatbot.js) | Vanilla JS, Shadow DOM, no dependencies |

---

## Tech Stack

| Layer | Technology |
|-------|-----------|
| **API** | FastAPI, Python 3.12+, async SQLAlchemy, Pydantic v2 |
| **LLM** | Claude Sonnet (Anthropic) |
| **Embeddings** | Google `gemini-embedding-2` via `google-genai` (768-dim) |
| **Vector Store** | pgvector on PostgreSQL 16 |
| **Cache / State** | Redis 7 (rate limits, quotas, subscription state) |
| **Auth** | Supabase JWT (signup/login/me) |
| **Billing** | Stripe Checkout + Customer Portal + Webhooks |
| **Dashboard** | Next.js 16.2, TypeScript, Tailwind CSS |
| **Widget** | Vanilla JS, Shadow DOM |
| **CI** | GitHub Actions |

## API Reference

### Health

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| `GET` | `/health` | -- | Health check (db + redis status) |

### Auth

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| `POST` | `/auth/signup` | -- | Create account (Supabase), returns JWT |
| `POST` | `/auth/login` | -- | Login, returns JWT |
| `GET` | `/auth/me` | Bearer JWT | Current user info |

### Chatbots

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| `GET` | `/api/v1/chatbots` | Bearer JWT | List user's chatbots |
| `POST` | `/api/v1/chatbots` | `X-Admin-Key` | Create chatbot (admin) |
| `POST` | `/api/v1/chatbots/me` | Bearer JWT | Create chatbot (user) |
| `GET` | `/api/v1/admin/check` | `X-Admin-Key` | `204` if the key is right |
| `GET` | `/api/v1/chatbots/{id}` | `X-Admin-Key` | Get chatbot details |
| `PUT` | `/api/v1/chatbots/{id}` | `X-Admin-Key` or owner JWT | Update chatbot |
| `DELETE` | `/api/v1/chatbots/{id}` | `X-Admin-Key` or owner JWT | Soft-delete chatbot |
| `GET` | `/api/v1/chatbots/{id}/widget-config` | -- | Public widget display config |

### Documents (RAG Knowledge Base)

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| `POST` | `/api/v1/chatbots/{id}/documents` | `X-Admin-Key` or owner JWT | Upload PDF/TXT (max 10MB; any request body over 11MB is refused as it arrives) |
| `GET` | `/api/v1/chatbots/{id}/documents` | `X-Admin-Key` or owner JWT | List knowledge base docs |
| `DELETE` | `/api/v1/chatbots/{id}/documents/{doc_id}` | `X-Admin-Key` or owner JWT | Delete document + chunks |

A PDF can have up to 500 pages and 2,000,000 characters of text, and is read in a separate process for at most 15 seconds; over a limit the answer is `413`. Two PDFs are read at a time, and another one gets `503` with `Retry-After`.

### Chat

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| `POST` | `/api/v1/chat/{id}` | API key (optional) | REST chat (non-streaming) |
| `WS` | `/api/v1/ws/chat/{id}?session_id=&api_key=` | API key (optional) | WebSocket streaming chat |

The API key is public once it is in a page, so it is optional and is not what limits use: a wrong key is refused, a missing one is not. The limits below do not depend on it.

- **Rate**: 30 messages per 60 seconds per client address (an IPv6 /64 counts as one address), and 10 per session. Over REST the answer is `429` with `Retry-After`; over the WebSocket it is an error frame and close code 4029.
- **Month**: the owner's plan, or 5,000 messages for a chatbot with no owner. A message counts when it is accepted, before the model is called.
- **Length**: 4,000 characters per message. The Docker, Compose and Render start commands also close a WebSocket that sends a frame over 64 KB.
- **Session**: leave out `session_id`, or send a blank one or `default`, to start a new conversation. The REST response returns the new id; send it back to continue. An id is at most 100 characters. Anyone who has the id can continue that conversation, so treat it as private.

### Analytics

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| `GET` | `/api/v1/chatbots/{id}/analytics` | Bearer JWT | Message count, conversation count, avg messages |
| `GET` | `/api/v1/chatbots/{id}/analytics/timeseries` | Bearer JWT | Daily message counts for last N days |
| `GET` | `/api/v1/chatbots/{id}/conversations` | Bearer JWT | Recent conversations (`limit` query parameter, default 20) |
| `GET` | `/api/v1/chatbots/{id}/conversations/{conversation_id}/messages` | Bearer JWT | Messages in one conversation |

### Billing

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| `GET` | `/billing/status` | Bearer JWT | Current plan and usage |
| `POST` | `/billing/checkout` | Bearer JWT | Create Stripe Checkout session |
| `POST` | `/billing/portal` | Bearer JWT | Open Stripe Customer Portal |
| `POST` | `/billing/webhook` | Stripe signature | Handle subscription lifecycle events |

### Widget

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| `GET` | `/widget/chatbot.js` | -- | Serve widget source |
| `GET` | `/widget/chatbot.min.js` | -- | Serve `widget/dist/chatbot.min.js` if built, otherwise the unminified source |
| `GET` | `/widget/demo` | -- | Plain page with the widget embedded (chat needs `DEMO_MODE=true`) |
| `GET` | `/demo` | -- | Demo page with the widget embedded (chat needs `DEMO_MODE=true`) |
| `POST` | `/auth/demo-login` | -- | Demo login (returns `demo-token`; requires `DEMO_MODE=true`) |

## Plan Tiers

| | **Free** | **Pro** | **Business** |
|---|---------|-----------------|----------------------|
| Messages/month | 100 | 5,000 | 50,000 |
| Chatbots | 1 | 5 | Unlimited |
| Knowledge base | 10MB | 500MB | Unlimited |

Prices come from your own Stripe price IDs.

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `DATABASE_URL` | Yes | PostgreSQL connection string (`postgresql+asyncpg://...`) |
| `REDIS_URL` | Yes | Redis connection string |
| `ANTHROPIC_API_KEY` | Yes | Anthropic API key for Claude |
| `GEMINI_API_KEY` | Yes* | Gemini API key for embeddings (required for RAG). On Google's free tier our key was limited to 100 texts a minute, shared by uploads and chat questions. A document is sent 50 chunks at a time. A rate-limited request is retried up to 5 times over at least a minute, then the document shows as failed; if Google asks for more than a minute, it fails at once. A large document can take minutes, during which chat questions share the same quota, and uploads at the same time can make each other fail. A chat question is not retried: it is answered without the documents. After an upgrade from an older version, [upload documents again](docs/adr/0004-gemini-embedding.md) |
| `ADMIN_KEY` | Yes | Protects admin management endpoints (`X-Admin-Key` header) |
| `SECRET_KEY` | Yes | Application secret key |
| `SUPABASE_URL` | Yes* | Supabase project URL (required for auth) |
| `SUPABASE_SERVICE_ROLE_KEY` | Yes* | Supabase service role key (required for auth) |
| `SUPABASE_JWT_SECRET` | Yes* | JWT secret for token verification (required for auth) |
| `STRIPE_SECRET_KEY` | Yes* | Stripe secret key (required for billing) |
| `STRIPE_WEBHOOK_SECRET` | Yes* | Stripe webhook signing secret (required for billing) |
| `STRIPE_PRO_PRICE_ID` | No | Stripe Price ID for Pro plan |
| `STRIPE_BUSINESS_PRICE_ID` | No | Stripe Price ID for Business plan |
| `DEMO_MODE` | No | Enable demo login + demo chatbot resolution (`true`/`false`, default `false`). Development only: with any other `ENVIRONMENT` the API does not start |
| `CHAT_MESSAGES_PER_ADDRESS` | No | Chat messages per client address per 60 seconds (default `30`) |
| `UNOWNED_CHATBOT_MONTHLY_MESSAGES` | No | Monthly messages for a chatbot with no owner email (default `5000`) |
| `MAX_MESSAGE_LENGTH` | No | Characters per chat message (default `4000`, at most `16384`, so that a message always fits the 64 KB WebSocket frame limit) |
| `TRUSTED_PROXY_HOPS` | No | Number of reverse proxies in front of the API (default `0`). See [Behind a proxy](#behind-a-proxy) |
| `NEXT_PUBLIC_DEMO_MODE` | No | Show "Try Demo" button on dashboard login page (`true`/`false`) |
| `NEXT_PUBLIC_API_URL` | No | Backend API URL for the dashboard (set it, for example to `http://localhost:8000`; only the embed snippet has a default) |

*Needed for the feature named. Several variables have local development defaults (see [`api/config.py`](api/config.py)). `ENVIRONMENT` defaults to `development` when you run `uvicorn` directly, and to `production` in the Docker image and `.env.example`. Outside development, startup fails if `ADMIN_KEY`, `SECRET_KEY` or `SUPABASE_JWT_SECRET` is blank, shorter than 16 characters or a default or example value from this repo, or if `STRIPE_SECRET_KEY` is set without `STRIPE_WEBHOOK_SECRET`. The billing webhook returns 503 until its secret is set.

## Demo (local)

No public hosted dashboard right now (prior Vercel/Render URLs are down). Run locally:

```bash
ENVIRONMENT=development DEMO_MODE=true uvicorn api.main:app --reload
# then open http://localhost:8000/demo
```

- **Widget demo page**: `GET /demo` - widget bubble, embed snippet, cold-start indicator
- **Dashboard**: set `NEXT_PUBLIC_DEMO_MODE=true` and run the Next.js app; login page shows "Try Demo"

### Dashboard Login (with demo button)
![Dashboard Login](docs/screenshots/dashboard-login.png)

### Demo Page
![Demo Page](docs/screenshots/demo-page.png)


## Self-Hosting

```bash
git clone https://github.com/ChunkyTortoise/chatbot-widget.git
cd chatbot-widget
cp .env.example .env
# Fill in ADMIN_KEY and SECRET_KEY (openssl rand -hex 32), SUPABASE_JWT_SECRET
# (from your Supabase project; a random value if you do not use Supabase login)
# and the provider keys you use. The API does not start while those three are blank.

docker compose up -d
```

This starts PostgreSQL 16 (with pgvector), Redis 7, and the FastAPI API on port 8000. All three listen on `127.0.0.1` only; put a reverse proxy with TLS in front of the API to serve other machines.

### Update a database

On an empty database the API creates its tables at startup. It does not change tables that already exist: those changes are Alembic migrations, and nothing in this repo runs them for you. Back up the database and stop the API first, because migration 006 locks the conversations table while it runs:

```bash
docker compose stop api
# Once, for a database whose tables the API created (it has no alembic_version table):
docker compose run --rm api python -m alembic stamp 005
docker compose run --rm api python -m alembic upgrade head
docker compose up -d
```

Without Docker, run the same two `python -m alembic` commands from the repo root with `DATABASE_URL` set. `stamp 005` only records that the tables are there. It does not add the vector index from migration 004.

Migration 006 allows one conversation per chatbot and session. Conversations that share both are merged into the oldest one, which gets all of their messages, and then the unique constraint is added, all in one transaction. The ids of the conversations merged into it no longer exist. The API works before and after it. `alembic downgrade 005` drops the constraint but cannot split merged conversations.

### Behind a proxy

The per-address limit needs the caller's address. With `TRUSTED_PROXY_HOPS=0` the API uses the address that connected to it, so behind a proxy all callers can share one limit. Set it to the number of proxies in front of the API: with `1`, the API uses the last entry of `X-Forwarded-For`, which your proxy writes. If you start `uvicorn` yourself, pass `--no-proxy-headers` as the Dockerfile, Compose file and `render.yaml` do; otherwise uvicorn can replace the connecting address with one from that header. Set the variable only when callers cannot reach the API except through those proxies, and check that yours appends to the header or replaces it.

### Admin page

`streamlit run admin/app.py` (after `pip install -r admin/requirements.txt`) opens a page for managing chatbots. It asks each user for the admin key, opens once the API accepts it, and does not read `ADMIN_KEY` from the environment. Set `API_BASE_URL` to the address of the API (default `http://localhost:8000`).

## Development Setup

### API (Python)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Start infrastructure
docker compose up -d --wait db redis

# Run API
ENVIRONMENT=development uvicorn api.main:app --reload
```

### Dashboard (Next.js 16.2)

```bash
cd dashboard
npm install
npm run dev
```

### Widget

```bash
# Build minified widget
make widget
# Output: widget/dist/chatbot.min.js
```

With the API running, `http://localhost:8000/demo` shows the widget. Chat on that page needs `DEMO_MODE=true`.

## Tests

```bash
# Python
pytest tests/ -v

# Dashboard TypeScript
(cd dashboard && npm install && npm test)

# Widget (not part of CI)
(cd widget && npm install && npm test)

# Counts: 303 Python + 13 dashboard run in CI, plus 22 widget tests.
# Eleven of the Python tests need PostgreSQL (DATABASE_URL set) and one needs Linux.
# One more needs PostgreSQL with pgvector, which CI does not have, so it runs locally.
```

## Widget Embed Options

| Attribute | Default | Description |
|-----------|---------|-------------|
| `data-chatbot-id` | *required* | Chatbot UUID from API |
| `data-api-key` | -- | API key for authenticated access |
| `data-position` | `bottom-right` | `bottom-right` or `bottom-left` |
| `data-primary-color` | `#3B82F6` | Hex color for bubble and header |
| `data-title` | `Chat with us` | Header title text |

## Deploy to Render

1. Connect this repo to [Render](https://render.com)
2. Use `render.yaml`, which provisions API, PostgreSQL, and Redis
3. Set environment variables in the Render dashboard, including `SUPABASE_JWT_SECRET` (the blueprint sets `ENVIRONMENT=production`, so startup fails without it) and `GEMINI_API_KEY`
4. Make sure `DATABASE_URL` starts with `postgresql+asyncpg://`. The blueprint passes the database connection string as is, and the API needs the async driver prefix
5. When you update an existing deployment, run the migrations yourself ([Update a database](#update-a-database)); the blueprint does not
6. Set `TRUSTED_PROXY_HOPS` for the proxies in front of your service ([Behind a proxy](#behind-a-proxy)). The blueprint leaves it at `0`

## License

MIT
