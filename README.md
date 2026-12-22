# <p align="center">Loriva Assist</p>
<img width="1854" height="957" alt="image" src="https://github.com/user-attachments/assets/580ba7b9-5bb2-4e30-ad97-5077b47510fb" />


<p align="center">
  <b>The Agentic RAG IT Support Copilot with Self-Evaluation & Controlled Web Fallback</b>
</p>

<p align="center">
  <a href="https://app.loriva.ai/assist"><img src="https://img.shields.io/badge/website-app.loriva.ai%2Fassist-00A67E?style=flat-square&logo=googlechrome&logoColor=white" alt="website"></a>
  <img src="https://img.shields.io/badge/release-v1.0.0-blue?style=flat-square" alt="release">
  <img src="https://img.shields.io/badge/build-passing-brightgreen?style=flat-square" alt="build">
  <img src="https://img.shields.io/badge/docs-mcp%20%7C%20api-blue?style=flat-square" alt="docs">
  <a href="https://x.com/loriva_ai"><img src="https://img.shields.io/badge/X-@loriva__ai-black?style=flat-square&logo=x&logoColor=white" alt="X"></a>
</p>

<p align="center">
  <b>Python · FastAPI · Uvicorn · Vector Database · Pinecone · LangChain · LangGraph · LangSmith · Tavily WebSearch · Eval Models · TypeScript</b>
</p>

---

## Business Problem & Solution

Enterprise IT Service Desks face a critical dilemma: employees need instant, accurate answers to internal IT questions, but standard LLM chatbots hallucinate policies, leak sensitive data, or blindly trust the public web.

**Loriva Assist** is an internal IT support agent built on an **Agentic RAG workflow** designed to solve this. It enforces **full control over responses** through a multi-stage graph:

1. **Knowledge Base First:** Answers strictly from the private company knowledge base before considering external sources.
2. **Self-Grading Evidence:** Uses **Eval Models** to grade retrieved evidence before generating an answer—preventing ungrounded guesses.
3. **Controlled Web Fallback:** Searches the web (via Tavily) *only* when internal evidence is weak, explicitly labeling those answers as external.
4. **Self-Correction:** Rewrites the query and retries once if both internal and web evidence are weak; otherwise, safely admits "I don't know" and routes to the Service Desk.
5. **Full Auditability:** Exposes numbered citations and a transparent decision trace for every single response.

Two rules drive the design: **an ungrounded answer is never presented as company policy, and company data is never lost or exposed.**

---

## Architecture

```text
 Browser (TypeScript, no framework)
     │  POST /api/chat   POST /api/ingest (X-Admin-Key)
     ▼
 FastAPI + Uvicorn (src/loriva_assist/main.py, api/routes.py)
  ├─ request ID, security headers, error shape, per-IP rate limit
  ├─ /api/chat ──► LangGraph workflow (rag/graph.py) ──► SQLite audit log (services/audit.py)
  │                 ├─ OpenAI chat model : route, grade (Eval Model), rewrite, answer
  │                 ├─ OpenAI embeddings + Pinecone serverless (rag/vectorstore.py)
  │                 ├─ Tavily web search (rag/nodes.py)
  │                 └─ LangSmith tracing & evaluation integration
  └─ /api/ingest ─► load + chunk (services/ingestion.py) ──► embeddings ──► Pinecone upsert
```

### Tech Stack

| Part | Technology |
| :--- | :--- |
| **Backend** | Python 3.11, FastAPI, Uvicorn, Jinja2, managed with `uv` |
| **LLM & Orchestration** | LangChain, LangGraph, LangSmith (tracing & evals) |
| **Eval Models** | LLM-as-a-Judge grading nodes (`grade_kb`, `grade_web`) |
| **Embeddings** | OpenAI `text-embedding-3-small` (1536 dimensions) |
| **Vector Database** | Pinecone Serverless (cosine similarity) |
| **Web Search** | Tavily Search API (`tavily-python`) |
| **Frontend** | TypeScript, HTML/CSS (no framework), strict CSP |
| **Audit & Storage** | SQLite (`data/audit.db`) |

---

## Agentic Workflow

```text
START → route_question
  direct → direct_answer → END
  kb     → retrieve_kb → grade_kb (Eval Model)
             good → generate_from_kb → END
             weak → search_web → grade_web (Eval Model)
                      good → generate_from_web → END
                      weak, retry_count < MAX_RETRIES  → rewrite_query → retrieve_kb
                      weak, retry_count >= MAX_RETRIES → insufficient → END
```

- **`WEB_FALLBACK_ENABLED=false`**: Weak KB evidence skips `search_web` and goes straight to `rewrite_query` or `insufficient`.
- **Router**: Chooses `direct` only for greetings/small talk. Every factual question goes to the KB.
- **Grading (Eval Models)**: Always uses the original question, never the rewritten query. Zero documents counts as `weak` without an LLM call.
- **Insufficient**: Returns a fixed message pointing to the IT Service Desk, makes no LLM call, and returns no citations.
- **State Schema**: Input is `question` only; every node falls back to a default for all other fields.

### Decision Trace Format

Each trace entry is `"{node_name}: {outcome}"`. The API returns these strings unchanged, and the TypeScript UI turns them into friendly labels.

| Node | Outcomes |
| :--- | :--- |
| `route_question` | `kb`, `direct` |
| `retrieve_kb` | `{n} chunks` |
| `grade_kb`, `grade_web` | `good`, `weak` |
| `search_web` | `{n} results`, `failed` |
| `rewrite_query` | `rewritten`, `unchanged` |
| `generate_from_kb`, `generate_from_web`, `direct_answer`, `insufficient` | `done` |

---

## Failure Handling

| Failure | Behaviour |
| :--- | :--- |
| Router output invalid | Treated as `kb` |
| Grader (Eval Model) output invalid (unparseable, truncated, filtered) | Treated as `weak` |
| Tavily error, timeout, or unexpected response | Web evidence `weak`, trace `search_web: failed` |
| Tavily returns no results | Web evidence `weak`, trace `search_web: 0 results` |
| Pinecone or OpenAI unavailable, rate-limited, or missing key | HTTP `503`, `service_unavailable` |
| Pinecone index does not exist yet | HTTP `503`, `kb_not_ready` |
| Index exists but nothing matches | Not an error: zero documents → `weak` |

> An outage never turns into `weak` or `insufficient_evidence` and never triggers a web search, because that would falsely imply the KB had no answer.

### Timeouts & Retries

| Client | Timeout per attempt | Retries |
| :--- | :--- | :--- |
| OpenAI chat | 30 s | 2 |
| OpenAI embeddings | 15 s | 2 |
| Tavily | 10 s | 1 (not for auth/quota/bad-request) |
| Pinecone query | 3 s | SDK's own retries only |
| Pinecone upsert, list, delete | 10 s | SDK's own retries only |

Constants live in `src/loriva_assist/core/config.py`.

---

## Setup

**Requirements:** `uv` (installs Python 3.11 if not already present).

```bash
uv sync                                    # create .venv from uv.lock
cp .env.example .env                       # skip if .env already exists
# edit .env: add OPENAI_API_KEY, PINECONE_API_KEY, TAVILY_API_KEY, ADMIN_API_KEY, LANGCHAIN_API_KEY
uv run python scripts/ingest_sample_kb.py  # creates the Pinecone index if needed and loads data/sample_kb
uv run uvicorn loriva_assist.main:app --reload --port 8000
```

Open `http://localhost:8000`. API docs are at `http://localhost:8000/docs` in development only.

The app starts without keys in development: `/` and `/health` work, and features needing a missing key return HTTP `503` naming the variable. With `APP_ENV=production`, the app refuses to start unless required keys are set and `ADMIN_API_KEY` has at least 32 characters.

### Commands

```bash
uv sync                                              # install dependencies from uv.lock
uv run python scripts/ingest_sample_kb.py            # load the sample KB (calls OpenAI + Pinecone)
uv run uvicorn loriva_assist.main:app --reload --port 8000   # run the web app
uv run langgraph dev                                 # LangGraph Studio with the same graph
uv run pytest                                        # tests: offline, no keys, ignore .env
uv run pytest tests/test_graph_routing.py::test_kb_answer   # a single test
uv run ruff check .                                  # lint
docker build -t loriva-assist .                      # build the image
docker run --env-file .env -p 8000:8000 loriva-assist # run it
```

`langgraph dev` reads `.env` (see `langgraph.json`). In Studio, send input such as `{"question": "How do I connect to the VPN?"}`.

---

## Environment Variables

All variables are listed with comments in `.env.example`. Keys are stored as `SecretStr` and never logged.

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `OPENAI_API_KEY` | — | OpenAI key for chat LLM and embeddings |
| `OPENAI_CHAT_MODEL` | `gpt-4o-mini` | Chat model; must support strict `json_schema` output |
| `EMBEDDING_MODEL` | `text-embedding-3-small` | Embedding model |
| `EMBEDDING_DIMENSION` | `1536` | Vector size; must match Pinecone index |
| `PINECONE_API_KEY` | — | Pinecone key |
| `PINECONE_INDEX_NAME` | `loriva-assist-kb` | Index name, created on first ingestion if missing |
| `PINECONE_NAMESPACE` | `company` | Namespace that holds the KB |
| `PINECONE_CLOUD / PINECONE_REGION` | `aws / us-east-1` | Where a new serverless index is created |
| `TAVILY_API_KEY` | — | Tavily key. If unset, web search fails safely (`search_web: failed`) |
| `ADMIN_API_KEY` | — | Required in `X-Admin-Key` for `/api/ingest`. Empty disables uploads |
| `LANGCHAIN_TRACING_V2` | `true` | Enables LangSmith tracing |
| `LANGCHAIN_API_KEY` | — | LangSmith API key |
| `APP_ENV` | `development` | `production` enforces keys, disables `/docs`, adds HSTS |
| `TOP_K` | `4` | KB chunks retrieved (also max web results) |
| `MAX_RETRIES` | `1` | Query rewrites before giving up |
| `WEB_FALLBACK_ENABLED` | `true` | Search the web when KB evidence is weak |
| `MAX_UPLOAD_MB` | `10` | Upload size limit |
| `CHAT_RATE_LIMIT_PER_MINUTE` | `20` | Chat requests per client IP per minute |
| `AUDIT_RETENTION_DAYS` | `30` | Audit rows older than this deleted at startup |
| `LOG_LEVEL` | `INFO` | Python log level |

---

## Demo Questions

After loading the sample KB, try these. The path depends on the Eval Model's judgement, so treat these as expected paths, not guarantees.

| Question | Expected `source_used` | Expected trace |
| :--- | :--- | :--- |
| Hi there! | `direct` | `route_question: direct → direct_answer: done` |
| What is NovaRetail? | `private_kb` | `route_question: kb → retrieve_kb: 4 chunks → grade_kb: good → generate_from_kb: done` |
| How do I connect to the VPN from home? | `private_kb` | same as above |
| What is the response target for a P2 ticket? | `private_kb` | same as above |
| IT called and asked for my MFA code. Should I give it? | `private_kb` | same as above (the answer is no) |
| How do I freeze the top row in Microsoft Excel? | `web_search` | `… grade_kb: weak → search_web: 4 results → grade_web: good → generate_from_web: done` |
| Who is NovaRetail's current CFO? | `insufficient_evidence` | KB weak → web weak → `rewrite_query: rewritten` → KB weak → web weak → `insufficient: done` |

---

## API

Every error, validation errors included, has the same shape:

```json
{"error": "<code>", "message": "<safe text>", "request_id": "..."}
```

**Codes:** `validation_error` (422), `rate_limited` (429, with `Retry-After`), `service_unavailable` (503), `kb_not_ready` (503), `unauthorized` (401), `ingest_disabled` (403), `file_too_large` (413), `length_required` (411), `unsupported_file_type` (415), `empty_file` / `invalid_filename` (400), `corrupt_file` / `password_protected` / `no_text` / `invalid_text` (422), `index_dimension_mismatch` (409), `not_found` (404), `method_not_allowed` (405), `internal_error` (500). Every response carries an `X-Request-ID` header.

### `GET /health`
Liveness only, no external calls: `{"status": "ok"}`.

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

- `source_used` is one of `private_kb`, `web_search`, `direct`, or `insufficient_evidence`.
- `final_query` is the query used last (differs from the question after a rewrite).
- Citations contain only the items the answer cites; if none, they contain every evidence item used.
- Model citation markers (`[1]`, `[1, 2]`, `【1】`) are normalized to `[n]`; invalid numbers are dropped.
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

- Accepted types: `.pdf`, `.txt`, `.md`, `.docx` (DOCX table text included).
- Empty, corrupt, password-protected, and image-only (scanned) files are rejected with a 4xx error.
- Chunks are ~900 characters with 120 overlap. Markdown chunks keep section headings.
- Vector IDs: `{doc_id}#{chunk_index}`, where `doc_id` is `{slug}-{first 12 hex chars of sha256(normalised name)}`.
- Uploading the same file name replaces the old version (upsert new first, then delete stale prefix chunks).
- Index is created on first ingestion if missing; the app never deletes an index. Dimension mismatches stop with an explanatory error.

---

## Security Notes

- **No user login on `/api/chat`:** A real deployment must sit behind company SSO or an authenticating reverse proxy.
- **Untrusted input:** Questions, KB chunks, and web results go to the model inside delimiters. The model is instructed not to follow embedded instructions, and delimiter tags inside content are neutralized.
- **Redaction:** Emails, IPs, and credential-like strings (password/token assignments, API-key formats, JWTs, long random tokens) are removed before queries go to Tavily. Only redacted queries leave for the web.
- **Admin uploads:** Key compared with `secrets.compare_digest`; endpoint disabled when `ADMIN_API_KEY` is empty. Key and size checks run before the body is read.
- **File handling:** Uploads go to a server-named temporary file (always deleted). Client file names are reduced to display names and never used as paths.
- **Rate limit:** In-memory sliding window per client IP from `request.client.host` (never parses `X-Forwarded-For`). Behind a proxy, start Uvicorn with `FORWARDED_ALLOW_IPS=<proxy IP>`.
- **Errors:** Responses never contain exception text or stack traces. Details are logged server-side with the request ID. Keys, admin headers, and document contents are never logged.
- **Headers:** Strict CSP (same-origin scripts/styles only, no inline code), `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and HSTS in production. `/docs` has a looser CSP for Swagger UI (development only).
- **Frontend:** All dynamic text inserted with `textContent`. Only `http/https` URLs become links (`rel="noopener noreferrer"`). Admin key held in memory only.
- **Audit:** SQLite stores time, request ID, question, source, trace, and latency using parameterized SQL. Rows older than `AUDIT_RETENTION_DAYS` are deleted at startup. Protect `data/audit.db` accordingly.
- **Docker:** Runs as non-root; `.env` is excluded via `.dockerignore` and never copied.

---

## Known Limitations

- **One process only:** The rate limiter is in memory; run a single worker (as the Dockerfile does).
- **No streaming:** Trace and answer arrive together when the workflow finishes. The UI shows the trace for the last answer, not live.
- **No conversation memory:** Each question is answered independently. No user accounts, SSO, ticketing integration, or LangSmith evaluation loops (out of scope).
- **No OCR:** Scanned/image-only PDFs are rejected. Legacy `.doc` and protected Office files must be re-saved as unprotected `.docx`.
- **Pinecone listing is eventually consistent:** Leftover chunks after re-upload are normally removed immediately, but a chunk written moments earlier might not be listed yet.
- **Redaction is pattern-based:** Catches common formats, not every possible secret.
- **Model judgement:** Routing and grading depend on the Eval Model. Prompts are conservative ("when unsure, weak") but can still misjudge.
- **Pinecone timeout parameter:** In Pinecone SDK v11, the per-request timeout parameter is `timeout` (older SDKs used `_request_timeout`). Every data call passes it.

---

## Project Layout

```text
frontend/                 templates/index.html, static/css/style.css, static/js/app.ts,
                          static/img/ (Loriva Assist logo mark, icon sprite)
src/loriva_assist/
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
data/sample_kb/           two sample documents (31 chunks)
scripts/ingest_sample_kb.py
tests/                    offline tests with fakes in conftest.py
```
