"""Pinecone knowledge base with OpenAI embeddings, using the official SDKs directly.

Clients are created lazily on first use, so importing this module needs no keys and
makes no network calls.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from functools import lru_cache
from itertools import islice
from typing import Any, Protocol, TypeVar

from langchain_core.documents import Document

from it_copilot.core import config
from it_copilot.core.config import secret_value
from it_copilot.core.logging import get_logger
from it_copilot.rag.state import KnowledgeBaseNotReady, ProviderUnavailable

log = get_logger(__name__)

_UPSERT_BATCH = 100
_DELETE_BATCH = 1000  # Pinecone's per-request limit for delete by IDs
_INT_METADATA = ("chunk_index", "page")
T = TypeVar("T")


class Embeddings(Protocol):
    def embed_query(self, text: str) -> list[float]: ...
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...


class IndexDimensionMismatch(RuntimeError):
    """The existing index cannot hold vectors of the configured size."""


def _batched(items: Sequence[T], size: int) -> Iterator[list[T]]:
    iterator = iter(items)
    while batch := list(islice(iterator, size)):
        yield batch


def _pinecone_errors() -> tuple[type[Exception], type[Exception], type[Exception]]:
    from pinecone.errors import ConflictError, NotFoundError, PineconeError

    return PineconeError, NotFoundError, ConflictError


def _openai_errors() -> tuple[type[Exception], ...]:
    import openai

    return (openai.OpenAIError,)


def _index_dimension(description: Any) -> int | None:
    try:
        return description.dimension
    except (AttributeError, KeyError):
        return None


class PineconeKnowledgeBase:
    def __init__(
        self,
        settings: config.Settings,
        embeddings: Embeddings,
        client: Any,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._settings = settings
        self._embeddings = embeddings
        self._client = client
        self._sleep = sleep
        self._index: Any = None
        self._index_checked = False
        self._lock = threading.Lock()

    @property
    def _name(self) -> str:
        return self._settings.PINECONE_INDEX_NAME

    @property
    def _namespace(self) -> str:
        return self._settings.PINECONE_NAMESPACE

    # ------------------------------------------------------------ embeddings

    def _embed(self, texts: list[str], *, query: bool) -> list[list[float]]:
        try:
            if query:
                vectors = [self._embeddings.embed_query(texts[0])]
            else:
                vectors = self._embeddings.embed_documents(texts)
        except _openai_errors() as exc:
            log.warning("Embedding request failed: %s", type(exc).__name__)
            raise ProviderUnavailable("openai") from exc
        expected = self._settings.EMBEDDING_DIMENSION
        if len(vectors) != len(texts) or any(len(vector) != expected for vector in vectors):
            log.error("Embedding model returned vectors that do not match EMBEDDING_DIMENSION")
            raise ProviderUnavailable("openai")
        return vectors

    # ------------------------------------------------------------ index access

    def _open_index(self) -> Any:
        if self._index is not None:
            return self._index
        pinecone_error, not_found, _ = _pinecone_errors()
        with self._lock:
            if self._index is None:
                try:
                    self._index = self._client.index(name=self._name)
                except not_found as exc:
                    raise KnowledgeBaseNotReady() from exc
                except pinecone_error as exc:
                    log.warning("Opening Pinecone index failed: %s", type(exc).__name__)
                    raise ProviderUnavailable("pinecone") from exc
        return self._index

    def ensure_index(self) -> None:
        """Create the index if it is missing and wait until it is ready. Never deletes one."""
        if self._index_checked:
            return
        pinecone_error, _, conflict = _pinecone_errors()
        try:
            if not self._client.has_index(self._name):
                self._create_index(conflict)
            description = self._wait_until_ready()
        except pinecone_error as exc:
            log.warning("Pinecone index setup failed: %s", type(exc).__name__)
            raise ProviderUnavailable("pinecone") from exc
        actual = _index_dimension(description)
        expected = self._settings.EMBEDDING_DIMENSION
        if actual != expected:
            raise IndexDimensionMismatch(
                f"Pinecone index '{self._name}' has dimension {actual}, but EMBEDDING_DIMENSION is "
                f"{expected} for model '{self._settings.EMBEDDING_MODEL}'. Vectors of different "
                "sizes cannot share an index. Fix it by setting EMBEDDING_MODEL and "
                "EMBEDDING_DIMENSION to match the index, or by setting PINECONE_INDEX_NAME to a "
                "new name so a fresh index is created. This app never deletes indexes."
            )
        self._index_checked = True

    def _create_index(self, conflict: type[Exception]) -> None:
        from pinecone import ServerlessSpec

        log.info("Creating Pinecone index '%s'", self._name)
        try:
            self._client.create_index(
                name=self._name,
                spec=ServerlessSpec(
                    cloud=self._settings.PINECONE_CLOUD, region=self._settings.PINECONE_REGION
                ),
                dimension=self._settings.EMBEDDING_DIMENSION,
                metric="cosine",
                timeout=-1,  # return at once; readiness is polled below with our own deadline
            )
        except conflict:
            log.info("Index '%s' was created concurrently", self._name)

    def _wait_until_ready(self) -> Any:
        deadline = time.monotonic() + config.PINECONE_INDEX_READY_TIMEOUT_S
        while True:
            description = self._client.describe_index(self._name)
            if description.status.ready:
                return description
            if time.monotonic() >= deadline:
                raise ProviderUnavailable(
                    "pinecone", "The knowledge base index is still being created. Try again soon."
                )
            self._sleep(2.0)

    # ------------------------------------------------------------ queries

    def search(self, query: str, k: int) -> list[Document]:
        index = self._open_index()
        vector = self._embed([query], query=True)[0]
        pinecone_error, not_found, _ = _pinecone_errors()
        try:
            response = index.query(
                vector=vector,
                top_k=k,
                namespace=self._namespace,
                include_metadata=True,
                timeout=config.PINECONE_QUERY_TIMEOUT_S,
            )
        except not_found as exc:
            self._index = None  # the index was deleted after we opened it
            raise KnowledgeBaseNotReady() from exc
        except pinecone_error as exc:
            log.warning("Pinecone query failed: %s", type(exc).__name__)
            raise ProviderUnavailable("pinecone") from exc
        return [doc for doc in (_to_document(m) for m in response.matches) if doc is not None]

    # ------------------------------------------------------------ writes

    def replace_document(self, doc_id: str, chunks: list[Document]) -> tuple[int, int]:
        """Upsert a document's chunks, then delete chunks left over from an older version.

        New chunks are written first so the document is never missing from the KB.
        Returns (chunks upserted, stale chunks removed).
        """
        self.ensure_index()
        vectors = self._embed([chunk.page_content for chunk in chunks], query=False)
        records = [
            {
                "id": f"{doc_id}#{chunk.metadata['chunk_index']}",
                "values": vector,
                "metadata": {**chunk.metadata, "text": chunk.page_content},
            }
            for chunk, vector in zip(chunks, vectors, strict=True)
        ]
        keep = {record["id"] for record in records}
        index = self._open_index()
        pinecone_error, _, _ = _pinecone_errors()
        try:
            for batch in _batched(records, _UPSERT_BATCH):
                index.upsert(
                    vectors=batch,
                    namespace=self._namespace,
                    show_progress=False,
                    timeout=config.PINECONE_WRITE_TIMEOUT_S,
                )
            stale = [vid for vid in self._list_ids(index, f"{doc_id}#") if vid not in keep]
            for id_batch in _batched(stale, _DELETE_BATCH):
                index.delete(
                    ids=id_batch,
                    namespace=self._namespace,
                    timeout=config.PINECONE_WRITE_TIMEOUT_S,
                )
        except pinecone_error as exc:
            log.warning("Pinecone write failed: %s", type(exc).__name__)
            raise ProviderUnavailable("pinecone") from exc
        return len(records), len(stale)

    def _list_ids(self, index: Any, prefix: str) -> Iterable[str]:
        # index.list() is a generator that follows pagination tokens for us.
        for page in index.list(
            prefix=prefix, namespace=self._namespace, timeout=config.PINECONE_WRITE_TIMEOUT_S
        ):
            for item in page.vectors:
                yield item.id


def _to_document(match: Any) -> Document | None:
    metadata = dict(match.metadata or {})
    text = metadata.pop("text", "")
    if not isinstance(text, str) or not text.strip():
        return None
    for key in _INT_METADATA:  # Pinecone returns numbers as floats
        if isinstance(metadata.get(key), float):
            metadata[key] = int(metadata[key])
    metadata["score"] = float(match.score or 0.0)
    return Document(page_content=text, metadata=metadata)


# ---------------------------------------------------------------- factories


def _require(secret: Any, variable: str, service: str, label: str) -> str:
    value = secret_value(secret)
    if not value:
        raise ProviderUnavailable(
            service, f"The {label} is not configured ({variable} is missing)."
        )
    return value


@lru_cache(maxsize=1)
def get_embeddings() -> Embeddings:
    from langchain_openai import OpenAIEmbeddings

    settings = config.get_settings()
    key = _require(settings.OPENAI_API_KEY, "OPENAI_API_KEY", "openai", "embeddings service")
    return OpenAIEmbeddings(
        model=settings.EMBEDDING_MODEL,
        dimensions=settings.EMBEDDING_DIMENSION,
        api_key=key,
        request_timeout=config.EMBEDDING_TIMEOUT_S,
        max_retries=config.EMBEDDING_MAX_RETRIES,
        # Chunks are far below the token limit; skipping the check avoids a tiktoken download.
        check_embedding_ctx_length=False,
    )


@lru_cache(maxsize=1)
def get_pinecone_client() -> Any:
    from pinecone import Pinecone

    settings = config.get_settings()
    key = _require(settings.PINECONE_API_KEY, "PINECONE_API_KEY", "pinecone", "vector database")
    return Pinecone(api_key=key, timeout=config.PINECONE_CONTROL_TIMEOUT_S)


@lru_cache(maxsize=1)
def get_knowledge_base() -> PineconeKnowledgeBase:
    return PineconeKnowledgeBase(config.get_settings(), get_embeddings(), get_pinecone_client())
