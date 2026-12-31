# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

NovaRetail IT Support Copilot: a FastAPI web app plus a LangGraph agentic RAG workflow. It answers from a private Pinecone KB first, grades the evidence, falls back to Tavily web search, rewrites and retries once, and otherwise refuses with a fixed Service Desk message. With a PostgreSQL `DATABASE_URL` it also runs a second LangGraph workflow, the IT operations agent (investigate a ticket, propose an action, wait for human approval, run it simulated, verify), with a staff dashboard. `README.md` is the full spec of behaviour (workflow, trace strings, failure table, API, security); keep it in sync with the code.

## Commands

```bash
uv sync                                              # install from uv.lock (Python 3.11)
uv run pytest                                        # all tests: offline, no keys
uv run pytest tests/test_graph_routing.py::test_kb_answer   # single test
uv run ruff check . && uv run ruff format --check .  # lint and format check
uv run pip-audit --skip-editable                     # dependency vulnerabilities (needs network)
uv run uvicorn it_copilot.main:app --reload --port 8000
uv run langgraph dev                                 # Studio, both graphs; uses .env, so runs are live and paid
uv run alembic upgrade head                          # operations tables; writes to the DATABASE_URL database
uv run python scripts/create_admin.py --email E --name N   # staff account, prompts for the password
uv run python -m it_copilot.operations.worker        # agent worker as its own process
uv run python scripts/test_crash_recovery.py         # kills real workers; offline
uv run python scripts/ingest_sample_kb.py            # live: calls OpenAI + Pinecone (paid)
```

**Starting the app is not read-only.** With `DATABASE_URL` in `.env`, `uvicorn` also starts the agent worker in the web process, which claims queued runs from that database (the Neon production branch) and makes paid model calls; new tickets start the agent too. To run only the UI and API, prefix the command with `OPERATIONS_WORKER_ENABLED=false OPERATIONS_AUTO_START=false`. Also set the first one to `false` for the web app when running the worker as its own process.

Add dependencies with `uv add` (or `uv add --dev`), never by hand-pinning versions. Check installed SDK signatures before using an API: e.g. Pinecone v11 data calls take `timeout=`, not `_request_timeout=`.

## Architecture notes (cross-file)

- **One RAG graph everywhere.** `rag/graph.py` compiles `graph` at import; FastAPI (`api/routes.py`), Studio (`langgraph.json`) and tests all use it. Input schema is `GraphInput` (question only); nodes must default every other state field. `route_question` picks its next node with `Command(goto=...)`; the grade routers are plain conditional-edge functions in `nodes.py`.
- **No work at import.** Clients are lazy `lru_cache` factories: `nodes.get_chat_model`, `nodes.get_tavily_client`, `vectorstore.get_embeddings/get_pinecone_client/get_knowledge_base`, `audit.get_audit_log`, `database.get_engine`, `observability.get_langfuse`, `auth_routes.get_auth_client`. Keep it that way; a test asserts importing makes no network calls.
- **Settings access.** Always call `config.get_settings()` through the module (`from it_copilot.core import config`), never `from ...config import get_settings`. Tests replace `config.get_settings`. Production key validation lives in `Settings._check_production` and is triggered in the FastAPI lifespan, not at import.
- **Outage vs. weak evidence.** `ProviderUnavailable` / `KnowledgeBaseNotReady` (in `rag/state.py`) are raised by nodes/vectorstore for OpenAI (chat and embeddings) and Pinecone failures and missing keys, pass through the graph, and become HTTP 503 in `main.py`. Never convert them to `weak` or fall back to web. Invalid model output (parse/schema errors, truncated or filtered replies) is not an outage: router → `kb`, grader → `weak`. All Tavily failures → `search_web: failed`.
- **Trace strings are an API contract** (`"{node}: {outcome}"`), asserted exactly in tests and mapped to labels in `frontend/static/js/app.js`.
- **Prompts** in `rag/prompts.py` wrap untrusted text with `<question>/<query>/<evidence>` tags via helpers that neutralise those tags. The test fake LLM identifies the calling node by the exact system-prompt constant, so each node must use its own constant.
- **Ingestion IDs** are `{doc_id}#{chunk_index}`; `doc_id` derives from the normalised file name (`services/ingestion.make_doc_id`). Re-upload = upsert new, then list by prefix and delete leftovers. Never delete a Pinecone index.
- **Errors** always use `{"error", "message", "request_id"}`; never return exception text. `/api/ingest` admin-key and Content-Length checks run in the `request_context` middleware before the body is read.
- **One web process.** The rate limiters keep their state in memory, so the Docker image runs uvicorn with `--workers 1`. Agent workers can be scaled separately.
- **Static links are path-only.** In `index.html` use `url_for('static', path=...).path`; the full URL comes out as `http://` behind an HTTPS proxy and the CSS and JS fail to load. CSS, JS and icon links also carry `?v={{ version }}` (a content hash), so browsers never run old files after a deploy; add new files to `main.asset_version`.

## Website accounts (cross-file)

- On only when `NEON_AUTH_BASE_URL` is set; keep the site working without it. The code is at the end of `api/auth_routes.py`; FastAPI proxies Neon Auth's Better Auth endpoints because the SDK is JavaScript only and the CSP allows only same-origin requests.
- Staff access must need `email_verified` or the staff account's own password: anyone can sign up with an admin's address. There is no admin sign-up. Roles stay in `it_ops.admin_users`.
- `get_auth_client()` is shared by all users, so its cookie jar must keep refusing cookies.
- An endpoint that visitors use needs `Depends(require_account)`, unless a ticket access code protects it.
- In a live test, sign-ups create real users on the Neon production branch.

## Operations agent (cross-file)

- Optional: everything in `operations/` needs `DATABASE_URL`. Without it, tickets use SQLite and operations endpoints return 503. Keep both paths working.
- `operations_runs` is the durable queue. API handlers only change rows; only `operations/worker.py` runs the graph. It decides what to resume from the checkpoint plus rows, never from memory.
- Lock the ticket before the run. Use `with database.transaction()` in routes so the commit finishes before the response. Read-only endpoints use `database.read()` (no BEGIN/COMMIT). Neon is about 200 ms away, so avoid extra statements; a test in `test_sla.py` limits them.
- Node writes must be safe to repeat (deterministic IDs), because a step can run again after a crash. Nodes that wait for a person (`analyze_response`, `human_approval`) must have no side effects before `interrupt()`.
- `operations/graph.py` exports `graph` without a checkpointer (Studio adds its own); the worker calls `build_graph(checkpointer)`. LangGraph's `checkpoint*` tables are created by the worker's `checkpointer.setup()`, not by Alembic, which only owns the `it_ops` schema.
- Keep `prepare_threshold=None` on every PostgreSQL connection: Neon's pooled endpoint shares connections, so server-side prepared statements break.
- Actions go only through `services/action_executor.py`: record, commit, send, record the result. Never re-send an action without asking the target first; unclear means `uncertain` and escalate. Never delete approvals or executions.
- The model picks an action name from `tools.REGISTRY`; risk and permissions come from code. New actions stay simulated unless the user authorises a real one.
- `observability.span` must never carry ticket text or exception text.
- Dashboard: `frontend/static/js/operations.js`, hash routes `#ops-…`. Requests with a ticket access code omit cookies, or a signed-in staff cookie makes them fail the CSRF check.
- `app.js` loads first and shares its helpers with `operations.js` through `window.LorivaUI`.
- Schema changes need a new Alembic revision, and `alembic check` must be clean. Alembic connects to whatever `DATABASE_URL` is in `.env` (the Neon production branch, through `database.migration_url()`), so point it at a scratch PostgreSQL (the `pixeltable-pgserver` dev dependency provides one) while developing.

## Tests

Fakes live in `tests/conftest.py` (`FakeChatModel`, `FakeEmbeddings`, `FakePinecone`/`FakeIndex`, `FakeTavily`, `FakeAgentModel`, PDF/DOCX builders). An autouse fixture clears env vars, swaps `config.get_settings` (use the `use_settings(**overrides)` fixture to change values), points the audit DB at `tmp_path` and clears the factory caches. Operations tests use a real embedded PostgreSQL (`ops_db`, `ops`, `api` fixtures); `TEST_DATABASE_URL` may point only to an empty server, because the tests clear its `it_ops` tables. Tests must stay offline and independent of `.env`. Never weaken a test to make it pass.

## Constraints from the project spec

- Keep the file structure in `README.md` → "Project layout". The only extra files allowed are `__init__.py`, `.dockerignore`, `tests/conftest.py`, `migrations/script.py.mako` and the UI assets in `frontend/static/img/`; ask before adding others.
- `package.json` and `neon.ts` are only Neon CLI configuration (`auth: true` turns on Neon Auth). There is no Node build step; the frontend is plain JS served as is.
- UI is branded Loriva Assist (light workspace, deep-green sidebar). Icons come from the same-origin sprite `static/img/icons.svg` (`<use href>`), which keeps the strict CSP: no inline styles/scripts, no CDN.
- The LLM was switched from Groq to OpenAI at the user's request (spec originally said Groq).
- Don't use `langchain-community`, `langchain-pinecone`, `langchain-tavily`, HuggingFace or `sentence-transformers`. Call the Pinecone and Tavily SDKs directly.
- Chat and ingest handlers stay sync `def`. Don't set `max_tokens` or `temperature` on the chat model (reasoning models reject temperature and a low cap truncates answers).
- Never open, print or commit `.env`. Don't call paid APIs, run live ingestion, migrate the user's database, commit or push unless asked.
