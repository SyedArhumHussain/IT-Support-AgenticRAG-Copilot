"""Shared offline fakes: no API keys, no network, no dependence on the local .env."""

from __future__ import annotations

import hashlib
import io
import math
import re
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.documents import Document
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, BaseMessage
from pinecone.errors import NotFoundError

from it_copilot.core import config
from it_copilot.rag import nodes, prompts, vectorstore
from it_copilot.rag.state import GradeDecision, RouteDecision
from it_copilot.services import audit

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
)


def _clear_caches() -> None:
    for cached in _CACHED_FACTORIES:
        cached.cache_clear()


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
