# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

NovaRetail IT Support Copilot: a FastAPI web app plus a LangGraph agentic RAG workflow. It answers from a private Pinecone KB first, grades the evidence, falls back to Tavily web search, rewrites and retries once, and otherwise refuses with a fixed Service Desk message. `README.md` is the full spec of behaviour (workflow, trace strings, failure table, API, security); keep it in sync with the code.

## Commands

```bash
uv sync                                              # install from uv.lock (Python 3.11)
uv run pytest                                        # all tests: offline, no keys
uv run pytest tests/test_graph_routing.py::test_kb_answer   # single test
uv run ruff check .                                  # lint (ruff format for formatting)
uv run uvicorn it_copilot.main:app --reload --port 8000
uv run langgraph dev                                 # Studio, loads rag/graph.py:graph
uv run python scripts/ingest_sample_kb.py            # live: calls OpenAI + Pinecone (paid)
```

Add dependencies with `uv add` (or `uv add --dev`), never by hand-pinning versions. Check installed SDK signatures before using an API: e.g. Pinecone v11 data calls take `timeout=`, not `_request_timeout=`.

## Architecture notes (cross-file)

- **One graph everywhere.** `rag/graph.py` compiles `graph` at import; FastAPI (`api/routes.py`), Studio (`langgraph.json`) and tests all use it. Input schema is `GraphInput` (question only); nodes must default every other state field. `route_question` picks its next node with `Command(goto=...)`; the grade routers are plain conditional-edge functions in `nodes.py`.
- **No work at import.** Clients are lazy `lru_cache` factories: `nodes.get_chat_model`, `nodes.get_tavily_client`, `vectorstore.get_embeddings/get_pinecone_client/get_knowledge_base`, `audit.get_audit_log`. Keep it that way; a test asserts importing makes no network calls.
- **Settings access.** Always call `config.get_settings()` through the module (`from it_copilot.core import config`), never `from ...config import get_settings`. Tests replace `config.get_settings`. Production key validation lives in `Settings._check_production` and is triggered in the FastAPI lifespan, not at import.
- **Outage vs. weak evidence.** `ProviderUnavailable` / `KnowledgeBaseNotReady` (in `rag/state.py`) are raised by nodes/vectorstore for OpenAI (chat and embeddings) and Pinecone failures and missing keys, pass through the graph, and become HTTP 503 in `main.py`. Never convert them to `weak` or fall back to web. Invalid model output (parse/schema errors, truncated or filtered replies) is not an outage: router → `kb`, grader → `weak`. All Tavily failures → `search_web: failed`.
- **Trace strings are an API contract** (`"{node}: {outcome}"`), asserted exactly in tests and mapped to labels in `frontend/static/js/app.js`.
- **Prompts** in `rag/prompts.py` wrap untrusted text with `<question>/<query>/<evidence>` tags via helpers that neutralise those tags. The test fake LLM identifies the calling node by the exact system-prompt constant, so each node must use its own constant.
- **Ingestion IDs** are `{doc_id}#{chunk_index}`; `doc_id` derives from the normalised file name (`services/ingestion.make_doc_id`). Re-upload = upsert new, then list by prefix and delete leftovers. Never delete a Pinecone index.
- **Errors** always use `{"error", "message", "request_id"}`; never return exception text. `/api/ingest` admin-key and Content-Length checks run in the `request_context` middleware before the body is read.

## Tests

Fakes live in `tests/conftest.py` (`FakeChatModel`, `FakeEmbeddings`, `FakePinecone`/`FakeIndex`, `FakeTavily`, PDF/DOCX builders). An autouse fixture clears env vars, swaps `config.get_settings` (use the `use_settings(**overrides)` fixture to change values), points the audit DB at `tmp_path` and clears the factory caches. Tests must stay offline and independent of `.env`. Never weaken a test to make it pass.

## Constraints from the project spec

- Keep the file structure in `README.md` → "Project layout". The only extra files allowed are `__init__.py`, `.dockerignore`, `tests/conftest.py` and the UI assets in `frontend/static/img/`; ask before adding others.
- UI is branded Loriva AI (light workspace, deep-green sidebar). Icons come from the same-origin sprite `static/img/icons.svg` (`<use href>`), which keeps the strict CSP: no inline styles/scripts, no CDN.
- The LLM was switched from Groq to OpenAI at the user's request (spec originally said Groq).
- Don't use `langchain-community`, `langchain-pinecone`, `langchain-tavily`, HuggingFace or `sentence-transformers`. Call the Pinecone and Tavily SDKs directly.
- Chat and ingest handlers stay sync `def`. Don't set `max_tokens` or `temperature` on the chat model (reasoning models reject temperature and a low cap truncates answers).
- Never open, print or commit `.env`. Don't call paid APIs, run live ingestion, commit or push unless asked.
