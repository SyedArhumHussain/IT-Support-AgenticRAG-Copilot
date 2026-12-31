"""Shared offline fakes: no API keys, no network, no dependence on the local .env."""

from __future__ import annotations

import hashlib
import io
import math
import os
import re
import tempfile
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.documents import Document
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, BaseMessage
from pinecone.errors import NotFoundError
from sqlalchemy import select, update
from sqlalchemy import text as sql_text

from it_copilot.api import auth_routes
from it_copilot.core import config, database
from it_copilot.operations import models, observability, worker
from it_copilot.operations import nodes as ops_nodes
from it_copilot.operations.state import Investigation, Proposal
from it_copilot.rag import nodes, prompts, vectorstore
from it_copilot.rag.state import GradeDecision, RouteDecision
from it_copilot.services import admin_service, audit, operations_service, ticket_service

TEST_DIM = 64
ADMIN_KEY = "test-admin-key-" + "x" * 32


# ---------------------------------------------------------------- settings


def make_settings(**overrides: Any) -> config.Settings:
    values: dict[str, Any] = {
        "OPENAI_API_KEY": "test-openai",
        "PINECONE_API_KEY": "test-pinecone",
        "TAVILY_API_KEY": "test-tavily",
        "ADMIN_API_KEY": ADMIN_KEY,
        "EMBEDDING_DIMENSION": TEST_DIM,
        "APP_ENV": "development",
        "TOP_K": 4,
        "MAX_RETRIES": 1,
        "WEB_FALLBACK_ENABLED": True,
        "MAX_UPLOAD_MB": 1,
        "CHAT_RATE_LIMIT_PER_MINUTE": 100,
    }
    values.update(overrides)
    return config.Settings(_env_file=None, **values)


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Iterator[dict[str, Any]]:
    """Every test gets explicit settings, a private audit DB and fresh client caches."""
    for name in config.Settings.model_fields:
        monkeypatch.delenv(name, raising=False)
    holder: dict[str, Any] = {"settings": make_settings()}
    monkeypatch.setattr(config, "get_settings", lambda: holder["settings"])
    monkeypatch.setattr(config, "AUDIT_DB_PATH", tmp_path / "audit.db")
    _clear_caches()
    yield holder
    _clear_caches()


# Captured at import, before any test monkeypatches these names.
_CACHED_FACTORIES = (
    vectorstore.get_embeddings,
    vectorstore.get_pinecone_client,
    vectorstore.get_knowledge_base,
    nodes.get_chat_model,
    nodes.get_tavily_client,
    audit.get_audit_log,
    observability.get_langfuse,
    auth_routes.get_auth_client,
)


def _clear_caches() -> None:
    for cached in _CACHED_FACTORIES:
        cached.cache_clear()
    auth_routes._account_cache.clear()


@pytest.fixture
def use_settings(isolated_settings: dict[str, Any]) -> Callable[..., config.Settings]:
    def apply(**overrides: Any) -> config.Settings:
        isolated_settings["settings"] = make_settings(**overrides)
        return isolated_settings["settings"]

    return apply


# ---------------------------------------------------------------- embeddings


class FakeEmbeddings:
    """Deterministic bag-of-words hashing embeddings."""

    def __init__(self, dim: int = TEST_DIM, error: Exception | None = None) -> None:
        self.dim = dim
        self.error = error
        self.calls = 0

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            bucket = int(hashlib.md5(word.encode(), usedforsecurity=False).hexdigest(), 16)
            vector[bucket % self.dim] += 1.0
        if not any(vector):
            vector[0] = 1.0
        return vector

    def embed_query(self, text: str) -> list[float]:
        self.calls += 1
        if self.error:
            raise self.error
        return self._vector(text)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.error:
            raise self.error
        return [self._vector(text) for text in texts]


# ---------------------------------------------------------------- pinecone


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


class FakeIndex:
    def __init__(self, dimension: int, page_size: int = 3) -> None:
        self.dimension = dimension
        self.page_size = page_size
        self.data: dict[str, dict[str, tuple[list[float], dict[str, Any]]]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.query_error: Exception | None = None
        self.write_error: Exception | None = None
        self.pages_listed = 0

    def _record(self, name: str, kwargs: dict[str, Any]) -> None:
        self.calls.append((name, kwargs))

    def upsert(self, *, vectors: list[dict[str, Any]], namespace: str = "", **kwargs: Any) -> None:
        self._record("upsert", kwargs)
        if self.write_error:
            raise self.write_error
        space = self.data.setdefault(namespace, {})
        for record in vectors:
            assert len(record["values"]) == self.dimension
            space[record["id"]] = (record["values"], dict(record["metadata"]))

    def query(
        self, *, vector: list[float], top_k: int, namespace: str = "", **kwargs: Any
    ) -> SimpleNamespace:
        self._record("query", kwargs)
        if self.query_error:
            raise self.query_error
        scored = [
            SimpleNamespace(id=vid, score=_cosine(vector, values), metadata=dict(metadata))
            for vid, (values, metadata) in self.data.get(namespace, {}).items()
        ]
        scored.sort(key=lambda match: match.score, reverse=True)
        for match in scored:  # mimic Pinecone returning numbers as floats
            match.metadata = {
                k: float(v) if isinstance(v, int) else v for k, v in match.metadata.items()
            }
        return SimpleNamespace(matches=scored[:top_k])

    def list(self, *, prefix: str = "", namespace: str = "", **kwargs: Any) -> Iterator[Any]:
        self._record("list", kwargs)
        ids = sorted(vid for vid in self.data.get(namespace, {}) if vid.startswith(prefix))
        for start in range(0, len(ids), self.page_size):
            page = ids[start : start + self.page_size]
            self.pages_listed += 1
            yield SimpleNamespace(vectors=[SimpleNamespace(id=vid) for vid in page])

    def delete(self, *, ids: list[str], namespace: str = "", **kwargs: Any) -> None:
        self._record("delete", kwargs)
        if self.write_error:
            raise self.write_error
        for vid in ids:
            self.data.get(namespace, {}).pop(vid, None)

    def ids(self, namespace: str = "novaretail") -> list[str]:
        return sorted(self.data.get(namespace, {}))


class FakePinecone:
    def __init__(self, dimension: int = TEST_DIM, exists: bool = True, page_size: int = 3) -> None:
        self.dimension = dimension
        self.page_size = page_size
        self.indexes: dict[str, FakeIndex] = {}
        self.created: list[dict[str, Any]] = []
        self.deleted_indexes: list[str] = []
        if exists:
            self.indexes["it-copilot-kb"] = FakeIndex(dimension, page_size)

    def has_index(self, name: str) -> bool:
        return name in self.indexes

    def create_index(self, *, name: str, dimension: int, **kwargs: Any) -> None:
        self.created.append({"name": name, "dimension": dimension, **kwargs})
        self.indexes[name] = FakeIndex(dimension, self.page_size)

    def describe_index(self, name: str) -> SimpleNamespace:
        if name not in self.indexes:
            raise NotFoundError()
        return SimpleNamespace(
            dimension=self.indexes[name].dimension, status=SimpleNamespace(ready=True)
        )

    def index(self, name: str = "", **kwargs: Any) -> FakeIndex:
        if name not in self.indexes:
            raise NotFoundError()
        return self.indexes[name]

    def delete_index(self, name: str, **kwargs: Any) -> None:
        self.deleted_indexes.append(name)
        raise AssertionError("the app must never delete an index")


@pytest.fixture
def fake_pinecone() -> FakePinecone:
    return FakePinecone()


@pytest.fixture
def fake_embeddings() -> FakeEmbeddings:
    return FakeEmbeddings()


@pytest.fixture
def knowledge_base(
    monkeypatch: pytest.MonkeyPatch, fake_pinecone: FakePinecone, fake_embeddings: FakeEmbeddings
) -> vectorstore.PineconeKnowledgeBase:
    kb = vectorstore.PineconeKnowledgeBase(
        config.get_settings(), fake_embeddings, fake_pinecone, sleep=lambda _: None
    )
    monkeypatch.setattr(vectorstore, "get_knowledge_base", lambda: kb)
    return kb


def seed_kb(index: FakeIndex, chunks: dict[str, str], namespace: str = "novaretail") -> None:
    """Store chunks keyed by file name, embedded with FakeEmbeddings."""
    embeddings = FakeEmbeddings(index.dimension)
    for position, (source, text) in enumerate(chunks.items()):
        metadata = {"source": source, "doc_id": f"doc-{position}", "chunk_index": 0, "text": text}
        if source.endswith(".pdf"):
            metadata["page"] = 2
        index.upsert(
            vectors=[
                {
                    "id": f"doc-{position}#0",
                    "values": embeddings._vector(text),
                    "metadata": metadata,
                }
            ],
            namespace=namespace,
            timeout=1,
        )
    index.calls.clear()


# ---------------------------------------------------------------- chat model


INVALID = object()  # makes a structured call fail as invalid output


class FakeChatModel:
    """Scripted LLM. Each purpose maps to a value, a list consumed in order (the last item
    repeats), an exception to raise, INVALID, or a callable taking the messages."""

    PURPOSES = {
        prompts.ROUTER_SYSTEM: "route",
        prompts.GRADE_KB_SYSTEM: "grade_kb",
        prompts.GRADE_WEB_SYSTEM: "grade_web",
        prompts.GENERATE_KB_SYSTEM: "generate_kb",
        prompts.GENERATE_WEB_SYSTEM: "generate_web",
        prompts.DIRECT_SYSTEM: "direct",
        prompts.REWRITE_SYSTEM: "rewrite",
    }

    def __init__(self, **script: Any) -> None:
        self.script: dict[str, Any] = {
            "route": "kb",
            "grade_kb": "good",
            "grade_web": "good",
            "generate_kb": "From the KB [1].",
            "generate_web": "From the web [1].",
            "direct": "Hello! How can I help with IT today?",
            "rewrite": "rewritten query",
        }
        self.script.update(script)
        self.calls: list[tuple[str, list[BaseMessage]]] = []

    def _next(self, purpose: str, messages: list[BaseMessage]) -> Any:
        self.calls.append((purpose, messages))
        value = self.script[purpose]
        if isinstance(value, list):
            value = value.pop(0) if len(value) > 1 else value[0]
        if callable(value) and not isinstance(value, type):
            value = value(messages)
        if isinstance(value, Exception):
            raise value
        return value

    def _purpose(self, messages: list[BaseMessage]) -> str:
        return self.PURPOSES[messages[0].content]

    def invoke(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> AIMessage:
        return AIMessage(content=self._next(self._purpose(messages), messages))

    def with_structured_output(self, schema: type, **kwargs: Any) -> Any:
        assert kwargs == {"method": "json_schema", "strict": True}
        model = self

        class Structured:
            def invoke(self, messages: list[BaseMessage], *args: Any, **kw: Any) -> Any:
                value = model._next(model._purpose(messages), messages)
                if value is INVALID:
                    raise OutputParserException("invalid json")
                if schema is RouteDecision:
                    return RouteDecision(route=value)
                if schema is GradeDecision:
                    return GradeDecision(grade=value)
                raise AssertionError(f"unexpected schema {schema}")

        return Structured()

    def count(self, purpose: str) -> int:
        return sum(1 for name, _ in self.calls if name == purpose)


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> FakeChatModel:
    llm = FakeChatModel()
    monkeypatch.setattr(nodes, "get_chat_model", lambda: llm)
    return llm


# ---------------------------------------------------------------- tavily


class FakeTavily:
    def __init__(self, results: Any = None, error: Exception | None = None) -> None:
        self.results = (
            results
            if results is not None
            else [
                {
                    "title": "Vendor guide",
                    "url": "https://vendor.example/guide",
                    "content": "Public guidance.",
                }
            ]
        )
        self.error = error
        self.queries: list[str] = []
        self.timeouts: list[Any] = []

    def search(self, query: str, **kwargs: Any) -> Any:
        self.queries.append(query)
        self.timeouts.append(kwargs.get("timeout"))
        if self.error:
            raise self.error
        if isinstance(self.results, list):
            return {"query": query, "results": self.results}
        return self.results


@pytest.fixture
def fake_tavily(monkeypatch: pytest.MonkeyPatch) -> FakeTavily:
    client = FakeTavily()
    monkeypatch.setattr(nodes, "get_tavily_client", lambda: client)
    return client


# ---------------------------------------------------------------- file builders


def make_pdf(pages: list[str]) -> bytes:
    """Build a small valid PDF with one line of Helvetica text per page."""
    objects: list[bytes] = []
    page_ids = [4 + 2 * i for i in range(len(pages))]
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i, text in enumerate(pages):
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode()
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {page_ids[i] + 1} 0 R >>".encode()
        )
        objects.append(
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"
        )
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return out.getvalue()


def make_docx(paragraphs: list[str], table: list[list[str]] | None = None) -> bytes:
    from docx import Document as new_docx

    document = new_docx()
    for text in paragraphs:
        document.add_paragraph(text)
    if table:
        grid = document.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, value in enumerate(row):
                grid.cell(r, c).text = value
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def kb_doc(text: str, source: str = "handbook.md", page: int | None = None) -> Document:
    metadata: dict[str, Any] = {"source": source, "doc_id": "d", "chunk_index": 0}
    if page is not None:
        metadata["page"] = page
    return Document(page_content=text, metadata=metadata)


# ---------------------------------------------------------------- operations (PostgreSQL)
#
# These tests need a real PostgreSQL, because locks, unique indexes and JSONB are the point.
# A private one is started from the dev dependency `pixeltable-pgserver`, so nothing has to be
# installed. Set TEST_DATABASE_URL to use another EMPTY server: its it_ops tables are cleared.

PASSWORD = "correct-horse-battery"


@pytest.fixture(scope="session")
def pg_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    if url := os.environ.get("TEST_DATABASE_URL"):
        yield url
        return
    import pixeltable_pgserver

    # A short path: PostgreSQL's socket path has a length limit.
    with tempfile.TemporaryDirectory(prefix="itops-pg-") as directory:
        server = pixeltable_pgserver.get_server(directory, cleanup_mode="stop")
        yield server.get_uri()
        server.cleanup()


@pytest.fixture(scope="session")
def pg_schema(pg_url: str) -> str:
    """The schema comes from the real migration, so the tests cover it too."""
    from alembic import command
    from alembic.config import Config

    original = config.get_settings
    config.get_settings = lambda: make_settings(DATABASE_URL=pg_url)
    database.dispose()
    try:
        command.upgrade(Config(str(config.PROJECT_ROOT / "alembic.ini")), "head")
        with worker.open_checkpointer() as saver:
            saver.setup()
    finally:
        database.dispose()
        config.get_settings = original
    return pg_url


class FakeAgentModel:
    """Scripted answers for the operations agent. Lists are used in order; the last repeats."""

    def __init__(self) -> None:
        self.investigations: list[Any] = [investigation("propose")]
        self.proposals: list[Any] = [proposal("vpn_session_reset")]
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, schema: type, system: str, user: str) -> Any:
        self.calls.append((schema.__name__, system, user))
        script = self.investigations if schema is Investigation else self.proposals
        value = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(value, Exception):
            raise value
        return value


def investigation(next_step: str, question: str = "", priority: str = "P3") -> Investigation:
    return Investigation(
        findings="The user cannot connect.",
        next_step=next_step,
        question=question,
        recommended_priority=priority,
    )


def proposal(action_type: str) -> Proposal:
    return Proposal(action_type=action_type, problem_summary="VPN is stuck.", reason="It fits.")


class Ops:
    """Helpers shared by the operations tests."""

    def __init__(self, model: FakeAgentModel, new_worker: Callable[[], Any]) -> None:
        self.model = model
        self.new_worker = new_worker
        self.worker = new_worker()

    def ticket(self, *, start: bool = True, **fields: Any) -> uuid.UUID:
        values = {
            "requester_name": "Sara Khan",
            "requester_email": "sara@example.com",
            "description": "I cannot connect to the VPN from home.",
            "category": "Network / VPN",
            **fields,
        }
        with database.transaction() as session:
            ticket, _ = ticket_service.create_ticket(session, **values)
            if start:
                operations_service.start_run(session, ticket, correlation_id="test")
            return ticket.id

    def user(self, role: str = "admin", email: str | None = None) -> models.AdminUser:
        with database.transaction() as session:
            return admin_service.create_user(
                session,
                email=email or f"{role}@example.com",
                name=role,
                role=role,
                password=PASSWORD,
            )

    def drain(self) -> None:
        """Let the worker do everything it can right now."""
        for _ in range(20):
            if not self.worker.run_once():
                return
        raise AssertionError("the worker never went idle")

    def get(self, ticket_id: uuid.UUID) -> dict[str, Any]:
        with database.transaction() as session:
            return admin_service.ticket_detail(session, session.get(models.Ticket, ticket_id))

    def answer(self, ticket_id: uuid.UUID, text: str) -> None:
        with database.transaction() as session:
            ticket = ticket_service.lock_ticket(session, ticket_id)
            run = operations_service.latest_run(session, ticket_id)
            question = operations_service.pending_question(session, run)
            operations_service.answer_question(
                session, ticket, question_id=question.id, answer=text, admin_id=None
            )

    def decide(
        self, ticket_id: uuid.UUID, admin: models.AdminUser, decision: str = "approved"
    ) -> None:
        with database.transaction() as session:
            ticket = ticket_service.lock_ticket(session, ticket_id)
            pending = admin_service.operations(session, ticket_id)["pending_proposal"]
            operations_service.decide(
                session,
                ticket,
                admin,
                proposal_id=pending["id"],
                proposal_version=pending["proposal_version"],
                decision=decision,
                comments="checked",
            )

    def rows(self, model: type) -> list[Any]:
        with database.transaction() as session:
            return list(session.scalars(select(model)))

    def expire_leases(self) -> None:
        """What time does after a worker is killed."""
        with database.transaction() as session:
            session.execute(
                update(models.OperationsRun).values(
                    lease_expires_at=models.utcnow() - timedelta(seconds=1),
                    next_attempt_at=models.utcnow(),
                )
            )


@pytest.fixture
def ops_db(pg_schema: str, use_settings: Callable[..., config.Settings]) -> Iterator[Callable]:
    """Empty tables, and a function to change settings while staying on the test database."""

    def apply(**overrides: Any) -> config.Settings:
        values = {"DATABASE_URL": pg_schema, "OPERATIONS_WORKER_ENABLED": False, **overrides}
        return use_settings(**values)

    apply()
    database.dispose()
    with database.transaction() as session:
        names = [f"it_ops.{table.name}" for table in models.Base.metadata.sorted_tables]
        names += ["checkpoints", "checkpoint_blobs", "checkpoint_writes"]
        session.execute(sql_text(f"TRUNCATE {', '.join(names)} CASCADE"))
    yield apply
    database.dispose()


@pytest.fixture
def ops(ops_db: Callable, monkeypatch: pytest.MonkeyPatch) -> Iterator[Ops]:
    model = FakeAgentModel()
    monkeypatch.setattr(ops_nodes, "invoke_structured", model)
    with worker.open_checkpointer() as saver:
        yield Ops(model, lambda: worker.Worker(saver))


class Staff:
    """An HTTP client signed in with one role. Sends the CSRF header like the dashboard."""

    def __init__(self, app: Any, email: str) -> None:
        from fastapi.testclient import TestClient

        self.client = TestClient(app, raise_server_exceptions=False)
        response = self.client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
        assert response.status_code == 200, response.text
        self.headers = {"X-CSRF-Token": response.json()["csrf_token"]}

    def __call__(self, method: str, path: str, **kwargs: Any) -> Any:
        kwargs.setdefault("headers", self.headers)
        return self.client.request(method, path, **kwargs)


@pytest.fixture
def api(ops: Ops) -> Iterator[Any]:
    """The public client; `api.staff(role)` signs in, creating the account if needed."""
    from fastapi.testclient import TestClient

    from it_copilot.main import app

    with TestClient(app, raise_server_exceptions=False) as client:
        signed_in: dict[str, Staff] = {}

        def staff(role: str = "admin") -> Staff:
            if role not in signed_in:
                ops.user(role)
                signed_in[role] = Staff(app, f"{role}@example.com")
            return signed_in[role]

        client.staff = staff
        yield client
