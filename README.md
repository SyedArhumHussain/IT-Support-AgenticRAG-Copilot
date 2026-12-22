# NovaRetail IT Support Copilot

An agentic RAG copilot for NovaRetail's IT Service Desk. NovaRetail is a fictional company with 3,000 employees. Staff ask IT questions in a web chat and the copilot:

- answers from the **private company knowledge base (KB) first**
- **grades** the retrieved evidence before answering
- **searches the web** (Tavily) only when the KB evidence is weak, and labels those answers as external information
- **rewrites the query and retries once** when web evidence is weak too
- **says it doesn't know** and refers the user to the Service Desk, instead of guessing
- shows **numbered citations** and the **decision trace** for every answer
- lets an admin **upload new documents** (PDF, DOCX, Markdown, TXT)

Two rules drive the design: an ungrounded answer is never presented as company policy, and company data is never lost or exposed.

## Architecture

```text
 Browser (HTML/CSS/JS, no framework)
     │  POST /api/chat   POST /api/ingest (X-Admin-Key)
     ▼
 FastAPI (src/it_copilot/main.py, api/routes.py)
  ├─ request ID, security headers, error shape, per-IP rate limit
  ├─ /api/chat ──► LangGraph workflow (rag/graph.py) ──► SQLite audit log (services/audit.py)
  │                 ├─ OpenAI chat model : route, grade, rewrite, answer (rag/nodes.py)
  │                 ├─ OpenAI text-embedding-3-small + Pinecone serverless (rag/vectorstore.py)
  │                 └─ Tavily web search (rag/nodes.py)
  └─ /api/ingest ─► load + chunk (services/ingestion.py) ──► embeddings ──► Pinecone upsert
```

| Part | Technology |
|---|---|
| LLM | OpenAI chat model through `langchain-openai`, default `gpt-4o-mini` (`OPENAI_CHAT_MODEL`) |
| Embeddings | OpenAI `text-embedding-3-small`, 1536 dimensions, through `langchain-openai` |
| Vector DB | Pinecone serverless (cosine), official `pinecone` SDK |
| Web search | Tavily, official `tavily-python` SDK |
| Workflow | LangGraph |
| Backend | FastAPI + Jinja2 on Python 3.11, managed with `uv` |
| Audit | SQLite at `data/audit.db` |

FastAPI, LangGraph Studio (`langgraph dev`) and the tests all use the same compiled graph, `graph` in `src/it_copilot/rag/graph.py`. Importing it needs no keys and makes no network calls, because all clients are created on first use.

## Workflow

```text
START → route_question
  direct → direct_answer → END
  kb     → retrieve_kb → grade_kb
             good → generate_from_kb → END
             weak → search_web → grade_web
                      good → generate_from_web → END
                      weak, retry_count < MAX_RETRIES  → rewrite_query → retrieve_kb
                      weak, retry_count >= MAX_RETRIES → insufficient → END
```

```mermaid
flowchart TD
    S([START]) --> R[route_question]
    R -- direct --> D[direct_answer] --> E([END])
    R -- kb --> K[retrieve_kb] --> GK{grade_kb}
    GK -- good --> AK[generate_from_kb] --> E
    GK -- weak --> W[search_web] --> GW{grade_web}
    GW -- good --> AW[generate_from_web] --> E
    GW -- "weak, retries left" --> Q[rewrite_query] --> K
    GW -- "weak, no retries left" --> I[insufficient] --> E
```

- With `WEB_FALLBACK_ENABLED=false`, weak KB evidence skips `search_web` and goes straight to `rewrite_query` or `insufficient` under the same retry rule.
- The router chooses `direct` only for greetings, thanks and small talk. Every factual question goes to the KB, including "What is NovaRetail?".
- Grading always uses the **original question**, never the rewritten query. Zero documents counts as `weak` without an LLM call.
- `insufficient` returns a fixed message pointing to the IT Service Desk, makes no LLM call and returns no citations.
- The graph's input schema is `question` only. Every node falls back to a default for every other field.

### Trace format

Each trace entry is `"{node_name}: {outcome}"`. The API returns these strings unchanged, and the UI turns them into friendly labels.

| Node | Outcomes |
|---|---|
| `route_question` | `kb`, `direct` |
| `retrieve_kb` | `{n} chunks` |
| `grade_kb`, `grade_web` | `good`, `weak` |
| `search_web` | `{n} results`, `failed` |
| `rewrite_query` | `rewritten`, `unchanged` |
| `generate_from_kb`, `generate_from_web`, `direct_answer`, `insufficient` | `done` |

### Failure handling

| Failure | Behaviour |
|---|---|
| Router output invalid | Treated as `kb` |
| Grader output invalid (unparseable, schema-breaking, truncated or filtered reply) | Treated as `weak` |
| Tavily error, timeout or unexpected response | Web evidence `weak`, trace `search_web: failed` |
| Tavily returns no results | Web evidence `weak`, trace `search_web: 0 results` |
| Pinecone or OpenAI (chat or embeddings) unavailable, rate-limited or missing a key | HTTP 503, `service_unavailable` |
| Pinecone index does not exist yet | HTTP 503, `kb_not_ready` |
| Index exists but nothing matches | Not an error: zero documents, so `weak` |

An outage never turns into `weak` or `insufficient_evidence` and never triggers a web search, because that would imply the KB had no answer.

| Client | Timeout per attempt | Retries |
|---|---|---|
| OpenAI chat | 30 s | 2 |
| OpenAI embeddings | 15 s | 2 |
| Tavily | 10 s | 1 (not for auth, quota or bad-request errors) |
| Pinecone query | 3 s | SDK's own retries only |
| Pinecone upsert, list, delete | 10 s | SDK's own retries only |

These are constants in `src/it_copilot/core/config.py`.

## Setup

Requirements: [uv](https://docs.astral.sh/uv/). uv installs Python 3.11 if it isn't already present.

```bash
uv sync                                    # create .venv from uv.lock
cp .env.example .env                       # skip if .env already exists
# edit .env: add OPENAI_API_KEY, PINECONE_API_KEY, TAVILY_API_KEY, ADMIN_API_KEY
uv run python scripts/ingest_sample_kb.py  # creates the Pinecone index if needed and loads data/sample_kb
uv run uvicorn it_copilot.main:app --reload --port 8000
```

Open http://localhost:8000. API docs are at http://localhost:8000/docs in development only.

The app starts without keys in development: `/` and `/health` work, and features that need a missing key return HTTP 503 with a message naming the variable. With `APP_ENV=production` the app refuses to start unless the required keys are set and `ADMIN_API_KEY` has at least 32 characters.

## Commands

```bash
uv sync                                              # install dependencies from uv.lock
uv run python scripts/ingest_sample_kb.py            # load the sample KB (calls OpenAI + Pinecone)
uv run uvicorn it_copilot.main:app --reload --port 8000   # run the web app
uv run langgraph dev                                 # LangGraph Studio with the same graph
uv run pytest                                        # tests: offline, no keys, ignore .env
uv run pytest tests/test_graph_routing.py::test_kb_answer   # a single test
uv run ruff check .                                  # lint
docker build -t it-copilot .                         # build the image
docker run --env-file .env -p 8000:8000 it-copilot   # run it
```

`langgraph dev` reads `.env` (see `langgraph.json`). In Studio, send input such as `{"question": "How do I connect to the VPN?"}`.

## Environment variables

All variables are listed with comments in `.env.example`. Keys are stored as `SecretStr` and never logged.

| Variable | Default | Purpose |
|---|---|---|
| `OPENAI_API_KEY` | — | OpenAI key, used for the chat LLM and for embeddings |
| `OPENAI_CHAT_MODEL` | `gpt-4o-mini` | Chat model; must support strict `json_schema` output |
| `EMBEDDING_MODEL` | `text-embedding-3-small` | Embedding model |
| `EMBEDDING_DIMENSION` | `1536` | Vector size; must match the Pinecone index |
| `PINECONE_API_KEY` | — | Pinecone key |
| `PINECONE_INDEX_NAME` | `it-copilot-kb` | Index name, created on first ingestion if missing |
| `PINECONE_NAMESPACE` | `novaretail` | Namespace that holds the KB |
| `PINECONE_CLOUD` / `PINECONE_REGION` | `aws` / `us-east-1` | Where a new serverless index is created |
| `TAVILY_API_KEY` | — | Tavily key. If unset, web search fails safely (`search_web: failed`) |
| `ADMIN_API_KEY` | — | Required in `X-Admin-Key` for `/api/ingest`. Empty disables uploads |
| `APP_ENV` | `development` | `production` enforces keys, disables `/docs` and adds HSTS |
| `TOP_K` | `4` | KB chunks retrieved (also the maximum number of web results) |
| `MAX_RETRIES` | `1` | Query rewrites before giving up |
| `WEB_FALLBACK_ENABLED` | `true` | Search the web when KB evidence is weak |
| `MAX_UPLOAD_MB` | `10` | Upload size limit |
| `CHAT_RATE_LIMIT_PER_MINUTE` | `20` | Chat requests per client IP per minute |
| `AUDIT_RETENTION_DAYS` | `30` | Audit rows older than this are deleted at startup |
| `LOG_LEVEL` | `INFO` | Python log level |

`FORWARDED_ALLOW_IPS` is read by uvicorn, not by the app. See the security notes.

## Demo questions

After loading the sample KB, try these. The path depends on the model's judgement, so treat these as the expected path, not a guarantee.

| Question | Expected `source_used` | Expected trace |
|---|---|---|
| `Hi there!` | `direct` | `route_question: direct` → `direct_answer: done` |
| `What is NovaRetail?` | `private_kb` | `route_question: kb` → `retrieve_kb: 4 chunks` → `grade_kb: good` → `generate_from_kb: done` |
| `How do I connect to the VPN from home?` | `private_kb` | same as above |
| `What is the response target for a P2 ticket?` | `private_kb` | same as above |
| `IT called and asked for my MFA code. Should I give it?` | `private_kb` | same as above (the answer is no) |
| `How do I freeze the top row in Microsoft Excel?` | `web_search` | `… grade_kb: weak` → `search_web: 4 results` → `grade_web: good` → `generate_from_web: done` |
| `Who is NovaRetail's current CFO?` | `insufficient_evidence` | KB weak → web weak → `rewrite_query: rewritten` → KB weak → web weak → `insufficient: done` |

## API

Every error, validation errors included, has the same shape:

```json
{"error": "<code>", "message": "<safe text>", "request_id": "..."}
```

Codes: `validation_error` (422), `rate_limited` (429, with `Retry-After`), `service_unavailable` (503), `kb_not_ready` (503), `unauthorized` (401), `ingest_disabled` (403), `file_too_large` (413), `length_required` (411), `unsupported_file_type` (415), `empty_file` / `invalid_filename` (400), `corrupt_file` / `password_protected` / `no_text` / `invalid_text` (422), `index_dimension_mismatch` (409), `not_found` (404), `method_not_allowed` (405), `internal_error` (500). Every response carries an `X-Request-ID` header.

### `GET /health`

Liveness only, with no external calls: `{"status": "ok"}`.

### `POST /api/chat`

The question is trimmed and must be 2 to 2,000 characters.

```bash
curl -s http://localhost:8000/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"question": "How do I connect to the VPN from home?"}'
```

```json
{
  "request_id": "5b0c…",
  "answer": "Open GlobalProtect, confirm the portal is vpn.novaretail.example … [1]",
  "source_used": "private_kb",
  "trace": ["route_question: kb", "retrieve_kb: 4 chunks", "grade_kb: good", "generate_from_kb: done"],
  "citations": [{"id": 1, "title": "company_it_handbook.md", "url": "", "type": "private_kb"}],
  "final_query": "How do I connect to the VPN from home?"
}
```

- `source_used` is one of `private_kb`, `web_search`, `direct` or `insufficient_evidence`.
- `final_query` is the query used last, which differs from the question after a rewrite.
- Citations contain only the items the answer cites. If it cites none, they contain every evidence item used.
- The model's `[1]`, `[1, 2]` and `【1】` markers are all rewritten as `[n]`, and numbers that don't exist are dropped.
- KB titles are file names, with `(page n)` for PDFs. Web citations carry the URL.

### `POST /api/ingest`

```bash
curl -s http://localhost:8000/api/ingest \
  -H "X-Admin-Key: $ADMIN_API_KEY" \
  -F "file=@data/sample_kb/company_it_handbook.md"
```

```json
{"request_id": "…", "doc_id": "company-it-handbook-md-57a9001142da", "source": "company_it_handbook.md", "chunks": 16, "removed_stale": 0}
```

- Accepted file types are `.pdf`, `.txt`, `.md` and `.docx`. DOCX table text is included.
- Empty, corrupt, password-protected and image-only (scanned) files are rejected with a 4xx error.
- Chunks are about 900 characters with 120 overlap. Each Markdown chunk keeps its section heading.
- Vector IDs are `{doc_id}#{chunk_index}`, where `doc_id` is `{slug}-{first 12 hex chars of sha256(normalised name)}`. This keeps `vpn.pdf` and `vpn.md` apart and works for names in any script.
- Uploading the same file name replaces the old version. The new chunks are upserted first, then leftover chunks from the old version are listed by prefix and deleted.
- The index is created on first ingestion if it doesn't exist. **The app never deletes an index.** If the index dimension doesn't match `EMBEDDING_DIMENSION`, ingestion stops with an error that explains how to fix it.

## Security notes

- **No user login on `/api/chat`.** A real deployment must sit behind the company's SSO or an authenticating reverse proxy.
- **Untrusted input.** Questions, KB chunks and web results go to the model inside delimiters. The model is told not to follow instructions found in them, and delimiter tags inside the content are neutralised.
- **Redaction.** Email addresses, IP addresses and credential-like strings (password/token assignments, API-key formats, JWTs, long random tokens) are removed before a query goes to Tavily. Only the redacted query leaves for the web.
- **Admin uploads.** The key is compared with `secrets.compare_digest`, and the endpoint is disabled when `ADMIN_API_KEY` is empty. The key and size checks run before the body is read: a missing `Content-Length` or an oversized request is rejected at once. The exact size limit is enforced again while the file is copied.
- **File handling.** Uploads go to a temporary file named by the server, which is always deleted. The client's file name is only reduced to a display name and never used as a path.
- **Rate limit.** `/api/chat` has an in-memory sliding window per client IP. The IP comes from `request.client.host`, and `X-Forwarded-For` is never parsed by the app.
  - Behind a reverse proxy, start uvicorn with `FORWARDED_ALLOW_IPS=<proxy IP>` so that uvicorn applies the forwarded client address from that proxy only.
  - **Without this setting, every user behind the proxy shares one rate limit.**
- **Errors.** Responses never contain exception text or stack traces. Details are logged on the server with the request ID. Keys, the admin header and document contents are never logged.
- **Headers.** Every response carries a strict Content-Security-Policy (same-origin scripts and styles only, no inline code), plus `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and HSTS in production.
  - `/docs` has a looser CSP so that Swagger UI's CDN assets load, and it exists only in development.
- **Frontend.** All dynamic text is inserted with `textContent`. Only `http`/`https` URLs become links, and they open with `rel="noopener noreferrer"`. The admin key is held in memory only, never in browser storage.
- **Audit.** SQLite stores the time, request ID, question, source, trace and latency for each answered chat, using parameterised SQL. Rows older than `AUDIT_RETENTION_DAYS` are deleted at startup. Questions are stored in plain text, so protect `data/audit.db` accordingly. Audit failures are logged and never break a response.
- **Docker.** The image runs as a non-root user and never contains `.env` (it is excluded in `.dockerignore` and never copied).

## Known limitations

- **One process only.** The rate limiter is in memory, so run a single worker (the Dockerfile does). Several workers or replicas would each keep their own limits.
- **No streaming.** The trace and answer arrive together when the workflow finishes. The UI shows the trace for the last answer and doesn't present it as live.
- **No conversation memory.** Each question is answered on its own. There are no user accounts, SSO, ticketing integration or LangSmith tracing (out of scope).
- **No OCR.** Scanned or image-only PDFs are rejected. Legacy `.doc` files and protected Office files must be re-saved as unprotected `.docx`.
- **Pinecone listing is eventually consistent.** After a re-upload, leftover chunks are normally removed immediately. A chunk written moments earlier might not be listed yet; uploading the file again removes it.
- **Redaction is pattern-based.** It catches common formats, not every possible secret.
- **Model judgement.** Routing and grading depend on the model. The prompts are conservative (factual questions go to the KB, and "when unsure, weak") but can still misjudge.
- **Pinecone timeout parameter.** In the installed Pinecone SDK (v11), the per-request timeout parameter on `query`, `upsert`, `list` and `delete` is called `timeout`; older SDKs called it `_request_timeout`. Every data call passes it.

## Project layout

```text
frontend/                 templates/index.html, static/css/style.css, static/js/app.js,
                          static/img/ (Loriva AI logo mark, icon sprite)
src/it_copilot/
  api/routes.py           /api/chat, /api/ingest, /health, rate limiter, admin checks
  core/config.py          settings (pydantic-settings), timeouts and paths
  core/logging.py         logging setup
  rag/state.py            graph state, structured outputs, ProviderUnavailable / KnowledgeBaseNotReady
  rag/prompts.py          all prompts and untrusted-data delimiters
  rag/vectorstore.py      Pinecone + OpenAI embeddings
  rag/nodes.py            nodes, routing functions, citations, redaction, Tavily
  rag/graph.py            builds the workflow (`graph`)
  services/audit.py       SQLite decision log
  services/ingestion.py   loading, chunking, stable IDs
  main.py                 FastAPI app, error handlers, security headers, web UI
data/sample_kb/           two sample NovaRetail documents (31 chunks)
scripts/ingest_sample_kb.py
tests/                    offline tests with fakes in conftest.py
```
# IT-Support-AgenticRAG-Copilot
