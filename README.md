# NovaRetail IT Support Copilot

An agentic RAG copilot for NovaRetail's IT Service Desk. NovaRetail is a fictional company with 3,000 employees. Staff ask IT questions in a web chat and the copilot:

- answers from the **private company knowledge base (KB) first**
- **grades** the retrieved evidence before answering
- **searches the web** (Tavily) only when the KB evidence is weak, and labels those answers as external information
- **rewrites the query and retries once** when web evidence is weak too
- **says it doesn't know** and refers the user to the Service Desk, instead of guessing
- shows **numbered citations** and the **decision trace** for every answer
- lets an admin **upload new documents** (PDF, DOCX, Markdown, TXT)

With a PostgreSQL database it also runs an **IT operations agent**: it investigates tickets, asks the employee questions, proposes an action, waits for a person's approval, runs it (simulated) and checks the result. IT staff follow it all in an **admin dashboard**. See [IT operations](#it-operations-tickets-agent-and-dashboard).

Two rules drive the design: an ungrounded answer is never presented as company policy, and company data is never lost or exposed.

## Architecture

### System overview

Dashed lines are optional parts.

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 22, "rankSpacing": 38, "padding": 8}}}%%
flowchart LR
    EMP(["Employee"]):::person
    STAFF(["IT staff"]):::person

    subgraph UI["Browser: frontend/"]
        CHAT["Chat, ticket form, My tickets<br/>app.js, operations.js"]:::app
        DASH["Admin dashboard, document upload<br/>operations.js, app.js"]:::app
    end

    subgraph API["FastAPI: main.py and api/"]
        GUARD["Middleware<br/>request ID, security headers, upload checks"]:::app
        R1["/api/chat<br/>routes.py"]:::app
        R2["/api/ingest<br/>routes.py"]:::app
        R3["/api/tickets<br/>routes.py, operations_routes.py"]:::app
        R4["/api/auth, /api/admin<br/>auth_routes.py, admin_routes.py"]:::app
    end

    subgraph CORE["Workflows and services"]
        RAG["RAG graph (LangGraph)<br/>rag/graph.py, nodes.py"]:::ai
        ING["Load and chunk<br/>services/ingestion.py"]:::app
        SVC["Ticket, SLA, operations, admin rules<br/>services/"]:::app
        WORK["Worker<br/>operations/worker.py"]:::app
        AGENT["Operations agent (LangGraph)<br/>operations/graph.py, nodes.py"]:::ai
        EXEC["Action executor, simulated actions<br/>services/action_executor.py"]:::app
    end

    subgraph DATA["Storage"]
        SQLITE[("SQLite data/audit.db<br/>chat and upload logs")]:::store
        PG[("PostgreSQL, e.g. Neon<br/>tickets, runs, approvals, checkpoints")]:::store
        PINE[("Pinecone<br/>company documents")]:::store
    end

    subgraph EXT["External services"]
        OPENAI["OpenAI<br/>chat model, embeddings"]:::ai
        TAV["Tavily<br/>web search"]:::ai
        LF["Langfuse<br/>tracing"]:::ai
    end

    EMP --> CHAT
    STAFF --> DASH
    CHAT --> GUARD
    DASH --> GUARD
    GUARD --> R1 & R2 & R3 & R4
    R1 --> RAG
    R1 --> SQLITE
    R2 --> ING
    R2 --> SQLITE
    R3 --> SVC
    R3 -. "no DATABASE_URL" .-> SQLITE
    R4 --> SVC
    SVC --> PG
    WORK -- "claims queued runs" --> PG
    WORK --> AGENT
    AGENT -- "state after each step" --> PG
    AGENT --> OPENAI
    AGENT --> EXEC
    EXEC --> PG
    RAG --> OPENAI
    RAG --> PINE
    RAG --> TAV
    ING --> OPENAI
    ING --> PINE
    AGENT -.-> LF

    classDef person fill:#e3e7f5,stroke:#5b6bb5,color:#1c2450
    classDef app fill:#d6eee1,stroke:#0f6b55,color:#12332c
    classDef ai fill:#fbeed8,stroke:#b8741a,color:#4d2a03
    classDef store fill:#e8e4f3,stroke:#7a63b0,color:#2e2050
    classDef stop fill:#fdeeec,stroke:#b42318,color:#5c120c
```

### Complete workflow

Every path from start to finish. Orange steps call the AI model; blue steps are people. Boxes inside the two graphs carry the node names used in the code.

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 22, "rankSpacing": 38, "padding": 8}}}%%
flowchart TD
    OPEN(["Open the web app"]):::person --> ROLE{{"User or admin?"}}:::person
    ROLE -- user --> NEED{{"What is needed?"}}:::person
    ROLE -- "admin, signs in" --> ADMIN{{"What is needed?"}}:::person

    NEED -- "ask a question" --> RQ
    NEED -- "raise a ticket" --> TICKET
    ADMIN -- "upload a document" --> KEY
    ADMIN -- "manage tickets" --> HUMAN

    subgraph INGEST["Knowledge base upload"]
        KEY{{"Admin key, size<br/>and type valid?"}}:::app
        KEY -- no --> REFUSE["Refused with an error"]:::stop
        KEY -- yes --> CHUNK["Load and split into chunks"]:::app
        CHUNK --> EMBED["Create embeddings"]:::ai
        EMBED --> UPSERT["Save new chunks,<br/>remove leftover old ones"]:::app
    end
    UPSERT --> KB[("Pinecone")]:::store

    subgraph RAGFLOW["Question answering: rag/graph.py"]
        RQ{{"route_question"}}:::ai
        RQ -- "small talk" --> DA["direct_answer"]:::ai
        RQ -- "IT question" --> RK["retrieve_kb"]:::app
        RK --> GK{{"grade_kb"}}:::ai
        GK -- good --> GENK["generate_from_kb"]:::ai
        GK -- weak --> SW["search_web"]:::app
        SW --> GW{{"grade_web"}}:::ai
        GW -- good --> GENW["generate_from_web"]:::ai
        GW -- "weak, retry left" --> RW["rewrite_query"]:::ai
        RW --> RK
        GW -- "weak, no retry left" --> INS["insufficient"]:::stop
    end
    KB -.-> RK
    DA & GENK & GENW & INS --> ANSWER["Answer with sources and decision trace,<br/>question logged with secrets removed"]:::app
    INS -. "contact the Service Desk" .-> TICKET

    TICKET["Ticket saved and agent run queued<br/>in one transaction"]:::app --> CLAIM["Worker claims the run"]:::app
    CLAIM --> RT

    subgraph OPS["Operations agent: operations/graph.py"]
        RT["receive_ticket"]:::app --> INV{{"investigate"}}:::ai
        INV -- "needs information" --> RI["request_information"]:::app
        RI --> AR["analyze_response<br/>waits for the employee"]:::person
        AR --> INV
        INV -- "has a solution" --> PA["propose_action"]:::ai
        PA --> RA{{"risk_assessment<br/>fixed rules"}}:::app
        RA -- allowed --> HA{{"human_approval<br/>waits for IT staff"}}:::person
        HA -- "asks for changes" --> INV
        HA -- approved --> EA["execute_action<br/>simulated"]:::app
        EA -- done --> VR{{"verify_result"}}:::app
        VR -- "failed, tries left" --> INV
        VR -- passed --> RES["resolve"]:::app
        INV -- "needs a person" --> ESC["escalate"]:::stop
        PA -- "no suitable action" --> ESC
        RA -- blocked --> ESC
        HA -- "approval not valid" --> ESC
        EA -- "not allowed or unclear" --> ESC
        VR -- "failed, no tries left" --> ESC
    end

    HA -- rejected --> REJ["Ticket rejected"]:::stop
    RES --> DONE(["Ticket completed<br/>shown in My tickets and the dashboard"]):::app
    ESC --> HUMAN["IT staff handle the ticket<br/>in the dashboard"]:::person
    REJ --> HUMAN
    HUMAN -- "mark as completed" --> DONE
    HUMAN -- "start a new investigation" --> CLAIM
    DONE -. "another issue: New ticket" .-> TICKET

    classDef person fill:#e3e7f5,stroke:#5b6bb5,color:#1c2450
    classDef app fill:#d6eee1,stroke:#0f6b55,color:#12332c
    classDef ai fill:#fbeed8,stroke:#b8741a,color:#4d2a03
    classDef store fill:#e8e4f3,stroke:#7a63b0,color:#2e2050
    classDef stop fill:#fdeeec,stroke:#b42318,color:#5c120c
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
| Tickets and operations (optional) | PostgreSQL, for example Neon, with SQLAlchemy, Alembic and LangGraph's PostgreSQL checkpointer |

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

## IT operations: tickets, agent and dashboard

Optional. Set `DATABASE_URL` to turn it on. Without it, tickets go to SQLite as before, and the operations endpoints return HTTP 503 `operations_not_configured`.

```text
 Employee: ticket form, My tickets        IT staff: dashboard (#ops-overview …)
     │ ticket access code                      │ session cookie + CSRF header
     ▼                                         ▼
 FastAPI (api/routes.py, operations_routes.py, admin_routes.py, auth_routes.py)
     │ each change is one transaction
     ▼
 PostgreSQL: it_ops schema (tickets, runs, approvals, executions …) + LangGraph checkpoints
     ▲ claims runs with a lease
     │
 Worker (operations/worker.py) ──► LangGraph agent (operations/graph.py) ──► simulated actions
```

### Set it up with Neon

1. In Neon, copy the connection string and put it in `.env` as `DATABASE_URL`. Keep `?sslmode=require`. The app can use the pooled string; migrations switch to Neon's direct address by themselves. With the Neon CLI, `neon deploy` writes the variables to `.env` for you.
2. Create the tables, then the first admin. The password is typed at a prompt and must have at least 12 characters. There is no default account.

```bash
uv run alembic upgrade head
uv run python scripts/create_admin.py --email you@example.com --name "Your Name"
uv run uvicorn it_copilot.main:app --reload --port 8000
```

3. Open http://localhost:8000. The first screen asks whether you are a user or an admin; choose admin and sign in. Add other staff in Settings.

Sign out, in the sidebar, returns to that first screen. For staff it also ends the session on the server. Tickets raised in a browser stay under My tickets there.

My tickets shows the current status of each ticket. A ticket the agent resolves, or that staff mark as completed, is shown as **Completed** both there and in IT Operations, with how it was resolved (the API value is `resolved`). It then takes no more messages; **New ticket** opens the form for the next issue. Staff can reopen a completed ticket.

The Knowledge base and IT Operations menus appear only after sign-in (Knowledge base for the `admin` role). This hides menus only: the server still checks every request, and uploading still needs `ADMIN_API_KEY`. Without `DATABASE_URL` there are no accounts, so the question is skipped and upload stays visible.

**Speed.** Every query is a trip to the database, so choose a Neon region close to where the app runs. From far away (about 200 ms a trip) dashboard pages take 0.5 to 1.5 seconds, and each step of the agent takes a few seconds.

The migration only adds tables, in their own schema `it_ops`. The worker creates LangGraph's `checkpoint*` tables in the default schema. The migration has no downgrade, so approval and execution history can't be dropped by accident. Tickets already in SQLite stay there and are not copied.

### The worker

By default the worker runs inside the web process. To run it separately, set `OPERATIONS_WORKER_ENABLED=false` for the web app and start:

```bash
uv run python -m it_copilot.operations.worker
```

Several workers can run at once. `GET /health/ready` shows whether the database and a worker are up.

### Workflow

```text
receive_ticket → investigate
  ask      → request_information → analyze_response (waits for the answer) → investigate
  propose  → propose_action → risk_assessment → human_approval (waits for a decision)
               approved  → execute_action → verify_result → resolved
                                              check failed → investigate again
               changes   → investigate
               rejected  → end
  escalate → escalate → end
```

- **The model only suggests.** It picks from five actions in `operations/tools.py`: VPN session reset, account unlock, printer service restart, password reset request and app health check. Risk comes from fixed rules in code.
- **Every action needs a person's approval** of that exact version. The approval and the approver's rights are read from the database again just before the action runs.
- **All actions are simulated.** They write to the `simulated_operations` table and change no real system.
- **Restarts are safe.** Progress is stored after each step. If a worker dies, another one takes over when its lease ends.
- **No blind repeats.** Each action is recorded before it is sent, with a unique key. After a crash the worker first asks the target whether the action happened. If that can't be settled, the action is marked `uncertain` and the ticket is escalated to a person.
- **Nothing is forgotten.** A new investigation sees the ticket's earlier questions, answers, replies and action results, but not staff-only notes.
- **Trying again after `uncertain`.** If the same action is proposed again on that ticket, its risk is raised to high, so only an Admin can approve it, and the proposal says to check the target system first.
- **Limits.** After 5 questions or 3 proposals, the ticket is escalated.

| Role | View | Edit tickets, answer, reply | Approve low and medium risk | Approve high risk | Manage accounts |
|---|---|---|---|---|---|
| `admin` | yes | yes | yes | yes | yes |
| `it_support` | yes | yes | – | – | – |
| `approver` | yes | – | yes | – | – |
| `viewer` | yes | – | – | – | – |

### Crash-recovery test

```bash
uv run python scripts/test_crash_recovery.py
```

It starts a temporary local PostgreSQL, kills real worker processes at three points (one of them just after the action was sent) and checks that the action reached the target once and the ticket was resolved. It uses no keys and doesn't touch your database.

### Operations API

Staff endpoints need the session cookie. Changes also need the `X-CSRF-Token` header that login returns. An employee uses `X-Ticket-Token`, the access code returned once when the ticket is created.

| Endpoint | Purpose |
|---|---|
| `POST /api/tickets` | Create a ticket. With PostgreSQL it also accepts `title`, `category`, `priority`, `email`, `department`, and returns `ticket_number` and `access_token` |
| `GET /api/ticket-options` | Categories, and whether tracking is on |
| `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/me` | Staff session |
| `GET /api/tickets`, `GET` / `PATCH /api/tickets/{id}` | List (search, filter, sort, page), read, update |
| `GET` / `POST /api/tickets/{id}/messages` | Conversation (staff or access code). An employee cannot post to a closed ticket (409) |
| `POST /api/tickets/mine` | Status of up to 50 of the employee's own tickets, each proved by its access code in the body |
| `POST /api/tickets/{id}/operations/start`, `/resume` | Start the agent, or continue a failed run |
| `POST /api/tickets/{id}/operations/respond` | Answer the agent (staff or access code) |
| `POST /api/tickets/{id}/operations/approve`, `/reject` | Decide on one proposal version. `/reject` with `request_changes` asks for more investigation |
| `GET /api/tickets/{id}/operations`, `/operations/history` | Current state and full history |
| `GET /api/admin/overview`, `/runs`, `/approvals`, `/executions`, `/sla`, `/activity`, `/settings`, `/staff` | Dashboard data |
| `GET` / `POST /api/admin/users`, `PATCH /api/admin/users/{id}` | Staff accounts (admin only) |
| `GET /health/ready` | Database and worker status |

Extra error codes: `operations_not_configured`, `database_unavailable` and `database_not_ready` (503; the last means the migrations have not been run), `invalid_credentials` (401), `csrf_failed` and `forbidden` (403), `conflict` (409).

### Observability

Every step logs its name, duration, run ID and outcome. If the `LANGFUSE_*` keys are set, the same data goes to Langfuse. Ticket text, prompts, answers and error text are never sent there.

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
uv run pip-audit --skip-editable                     # check dependencies for known vulnerabilities
uv run alembic upgrade head                          # create or update the operations tables
uv run python -m it_copilot.operations.worker        # the agent worker as its own process
uv run python scripts/test_crash_recovery.py         # kill real workers and check recovery
docker build -t it-copilot .                         # build the image
docker run --env-file .env it-copilot alembic upgrade head   # operations tables, from the image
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
| `DATABASE_URL` | — | PostgreSQL for tickets and operations. Empty turns them off |
| `LANGGRAPH_CHECKPOINT_DATABASE_URL` | `DATABASE_URL` | Separate database for checkpoints |
| `DATABASE_POOL_SIZE` | `5` | Connections per process |
| `OPERATIONS_AUTO_START` | `true` | Start the agent on every new ticket (paid model calls) |
| `OPERATIONS_WORKER_ENABLED` | `true` | Run the worker inside the web process |
| `OPERATIONS_LEASE_SECONDS` | `60` | When a silent worker counts as dead |
| `OPERATIONS_MAX_QUESTIONS` / `OPERATIONS_MAX_PROPOSALS` | `5` / `3` | Limits before escalation |
| `SIMULATED_ACTIONS_ENABLED` | `true` | `false` stops all actions |
| `SESSION_HOURS` | `8` | Length of a staff session |
| `TICKET_RATE_LIMIT_PER_MINUTE` | `30` | New tickets per client IP per minute |
| `TICKET_CATEGORIES` | built-in list | JSON list of categories |
| `SLA_P1_MINUTES` … `SLA_P4_MINUTES` | `240`, `480`, `4320`, `14400` | Resolution targets |
| `SLA_P1_RESPONSE_MINUTES` … `SLA_P4_RESPONSE_MINUTES` | `15`, `60`, `240`, `1440` | First-response targets |
| `SLA_AT_RISK_PERCENT` | `80` | Share of the time after which a ticket is at risk |
| `SLA_PAUSE_FOR_REQUESTER` / `SLA_PAUSE_FOR_APPROVAL` | `true` / `false` | When the SLA clock pauses |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` | — | Optional tracing |

There is no `REDIS_URL`, because PostgreSQL is the queue, and no session secret, because session tokens are random and only their hash is stored.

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
  "final_query": "How do I connect to the VPN from home?",
  "warning": null
}
```

- `source_used` is one of `private_kb`, `web_search`, `direct` or `insufficient_evidence`.
- `final_query` is the query used last, which differs from the question after a rewrite.
- Citations contain only the items the answer cites.
- `warning` is `null` unless a generated answer (`private_kb` or `web_search`) has no valid citation. Then `citations` is empty, `warning` holds an "Unverified answer: …" message, and the UI shows it above the answer.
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
- **Staff sign-in.** Passwords are hashed with scrypt. The session token is in an `HttpOnly`, `SameSite=Strict` cookie (`Secure` in production), and roles are checked on the server for every request. Sign-in attempts are limited per address and per account.
- **Ticket access codes.** The code is shown once and stored hashed. The browser keeps it in local storage so the employee can come back, so anyone using that browser profile can read those tickets.
- **Untrusted input.** Questions, KB chunks and web results go to the model inside delimiters. The model is told not to follow instructions found in them, and delimiter tags inside the content are neutralised.
- **Redaction.** Email addresses, IP addresses and credential-like strings (password/token assignments, API-key formats, JWTs, long random tokens) are removed before a query goes to Tavily and before a question is written to the audit log. Only the redacted query leaves for the web.
- **Admin uploads.** The key is compared with `secrets.compare_digest`, and the endpoint is disabled when `ADMIN_API_KEY` is empty. The key and size checks run before the body is read: a missing `Content-Length` or an oversized request is rejected at once. The exact size limit is enforced again while the file is copied.
- **File handling.** Uploads go to a temporary file named by the server, which is always deleted. The client's file name is only reduced to a display name and never used as a path.
- **Rate limit.** `/api/chat` has an in-memory sliding window per client IP. The IP comes from `request.client.host`, and `X-Forwarded-For` is never parsed by the app.
  - Behind a reverse proxy, start uvicorn with `FORWARDED_ALLOW_IPS=<proxy IP>` so that uvicorn applies the forwarded client address from that proxy only.
  - **Without this setting, every user behind the proxy shares one rate limit.**
- **Errors.** Responses never contain exception text or stack traces. Details are logged on the server with the request ID. Keys, the admin header and document contents are never logged.
- **Headers.** Every response carries a strict Content-Security-Policy (same-origin scripts and styles only, no inline code), plus `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and HSTS in production.
  - `/docs` has a looser CSP so that Swagger UI's CDN assets load, and it exists only in development.
- **Frontend.** All dynamic text is inserted with `textContent`. Only `http`/`https` URLs become links, and they open with `rel="noopener noreferrer"`. The admin key is held in memory only, never in browser storage.
- **Audit.** SQLite stores the time, request ID, question, source, trace and latency for each answered chat, using parameterised SQL. Rows older than `AUDIT_RETENTION_DAYS` are deleted at startup. Questions are redacted before they are written, but the rest of the text is stored as is, and rows written before redaction was added stay unredacted until they expire. Support tickets hold names and unredacted issue text. Protect `data/audit.db` accordingly. Audit failures are logged and never break a response.
- **Upload log.** Every `/api/ingest` upload made with a valid admin key adds a row to the `uploads` table in `data/audit.db`: time, request ID, file name and result (`success` or the error code). The file name is empty when the upload is refused from its headers, before the name is read. Attempts without a valid key go to the server log only, so they can't fill the database. The admin key is never logged. Rows follow `AUDIT_RETENTION_DAYS`. `scripts/ingest_sample_kb.py` doesn't use the API and isn't logged.
- **Dependencies.** `uv run pip-audit --skip-editable` checks the installed packages against known vulnerabilities. It needs network access.
- **Docker.** The image runs as a non-root user and never contains `.env` (it is excluded in `.dockerignore` and never copied).

## Known limitations

- **One web process only.** The rate limiters are in memory, so run a single uvicorn worker (the Dockerfile does). Several workers or replicas would each keep their own limits.
- **No streaming.** The trace and answer arrive together when the workflow finishes. The UI shows the trace for the last answer and doesn't present it as live.
- **No conversation memory.** Each question is answered on its own. Employees have no accounts, and there is no SSO, external ticketing integration or LangSmith tracing (out of scope).
- **Simulated actions.** Connecting a real system means writing a new tool. A repeat after a crash is only ruled out if that system accepts a unique key or can be asked whether the action happened.
- **SLA clock.** It runs 24 hours a day and has no business hours or holidays.
- **No notifications.** Employees see questions and replies under My tickets, not by email.
- **No OCR.** Scanned or image-only PDFs are rejected. Legacy `.doc` files and protected Office files must be re-saved as unprotected `.docx`.
- **Pinecone listing is eventually consistent.** After a re-upload, leftover chunks are normally removed immediately. A chunk written moments earlier might not be listed yet; uploading the file again removes it.
- **Redaction is pattern-based.** It catches common formats, not every possible secret.
- **Model judgement.** Routing and grading depend on the model. The prompts are conservative (factual questions go to the KB, and "when unsure, weak") but can still misjudge.
- **Pinecone timeout parameter.** In the installed Pinecone SDK (v11), the per-request timeout parameter on `query`, `upsert`, `list` and `delete` is called `timeout`; older SDKs called it `_request_timeout`. Every data call passes it.

## Project layout

```text
frontend/                 templates/index.html, static/css/style.css, static/js/app.js (chat, tickets form),
                          static/js/operations.js (dashboard, My tickets),
                          static/img/ (Loriva AI logo mark, icon sprite)
src/it_copilot/
  api/routes.py           /api/chat, /api/ingest, /health, rate limiter, admin checks
  api/auth_routes.py      staff sign-in, session, permission checks
  api/operations_routes.py  tickets, messages, start / answer / approve / reject
  api/admin_routes.py     dashboard data, staff accounts
  core/database.py        PostgreSQL engine and transactions
  core/security.py        password hashing, tokens, roles
  core/config.py          settings (pydantic-settings), timeouts and paths
  core/logging.py         logging setup
  rag/state.py            graph state, structured outputs, ProviderUnavailable / KnowledgeBaseNotReady
  rag/prompts.py          all prompts and untrusted-data delimiters
  rag/vectorstore.py      Pinecone + OpenAI embeddings
  rag/nodes.py            nodes, routing functions, citations, redaction, Tavily
  rag/graph.py            builds the workflow (`graph`)
  operations/             agent: models, state, prompts, tools, nodes, graph, worker,
                          observability, API schemas
  services/ticket_service.py, sla_service.py, operations_service.py,
  services/action_executor.py, admin_service.py   operations business rules
  services/audit.py       SQLite decision and upload logs, support tickets
  services/ingestion.py   loading, chunking, stable IDs
  main.py                 FastAPI app, error handlers, security headers, web UI
migrations/, alembic.ini  database migrations (schema it_ops)
neon.ts, package.json     Neon CLI configuration only; the app itself needs no Node.js
data/sample_kb/           sample NovaRetail documents
scripts/                  ingest_sample_kb.py, create_admin.py, test_crash_recovery.py
tests/                    offline tests with fakes in conftest.py
```
# IT-Support-AgenticRAG-Copilot
