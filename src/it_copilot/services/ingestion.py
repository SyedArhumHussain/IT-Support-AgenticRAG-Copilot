"""Load uploaded documents, split them into chunks and hand them to the knowledge base."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import unicodedata
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from it_copilot.core.config import CHUNK_OVERLAP, CHUNK_SIZE

ALLOWED_EXTENSIONS = (".pdf", ".txt", ".md", ".docx")
_READ_BLOCK = 1024 * 1024
_MAX_NAME_LENGTH = 255
_SLUG_LENGTH = 40
_HASH_LENGTH = 12
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # encrypted Office files and legacy .doc
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


class IngestionError(Exception):
    """A client-side problem with an upload. `message` is safe to return to the caller."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class DocumentStore(Protocol):
    def replace_document(self, doc_id: str, chunks: list[Document]) -> tuple[int, int]: ...


@dataclass(frozen=True)
class PreparedDocument:
    doc_id: str
    source: str
    chunks: list[Document]


@dataclass(frozen=True)
class IngestResult:
    doc_id: str
    source: str
    chunks: int
    removed_stale: int


# ---------------------------------------------------------------- file names


def _base_name(raw: str | None) -> str:
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C")
    return unicodedata.normalize("NFC", name).strip()


def display_name(raw: str | None) -> str:
    """Printable base name for the upload log; unlike `safe_filename` it never raises."""
    return _base_name(raw)[:_MAX_NAME_LENGTH]


def safe_filename(raw: str | None) -> str:
    """Reduce a client-supplied name to a display-safe base name. Never used as a path."""
    name = _base_name(raw)
    if not name or name in {".", ".."} or len(name) > _MAX_NAME_LENGTH:
        raise IngestionError("invalid_filename", "The file name is missing or invalid.", 400)
    return name


def normalize_name(raw: str) -> str:
    """Base name, Unicode NFC, trimmed and lowercased; the extension is kept."""
    return safe_filename(raw).lower()


def make_doc_id(raw: str) -> str:
    """`{slug}-{hash}`: readable, and unique per normalised name in any script."""
    normalized = normalize_name(raw)
    slug = "-".join(re.findall(r"[a-z0-9]+", normalized))[:_SLUG_LENGTH].strip("-") or "doc"
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:_HASH_LENGTH]
    return f"{slug}-{digest}"


def extension_of(raw: str) -> str:
    ext = Path(normalize_name(raw)).suffix
    if ext not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(ALLOWED_EXTENSIONS)
        raise IngestionError(
            "unsupported_file_type", f"Unsupported file type. Allowed types: {allowed}.", 415
        )
    return ext


# ---------------------------------------------------------------- uploads


@contextmanager
def temporary_upload(stream: BinaryIO, suffix: str, max_bytes: int) -> Iterator[Path]:
    """Copy an upload to a private temp file, enforcing the size limit while reading.

    The temp file name comes from `tempfile`, never from the client, and is always deleted.
    """
    fd, name = tempfile.mkstemp(prefix="it-copilot-upload-", suffix=suffix)
    path = Path(name)
    try:
        total = 0
        with os.fdopen(fd, "wb") as out:
            while block := stream.read(_READ_BLOCK):
                total += len(block)
                if total > max_bytes:
                    limit_mb = max_bytes // (1024 * 1024)
                    raise IngestionError(
                        "file_too_large", f"The file is larger than the {limit_mb} MB limit.", 413
                    )
                out.write(block)
        if total == 0:
            raise IngestionError("empty_file", "The file is empty.", 400)
        yield path
    finally:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------- loaders


def _no_text_error() -> IngestionError:
    return IngestionError(
        "no_text",
        "No readable text was found in the file. Scanned or image-only documents are not "
        "supported.",
    )


def _load_text(path: Path) -> str:
    data = path.read_bytes()
    if b"\x00" in data:
        raise IngestionError("invalid_text", "The file is not a valid UTF-8 text file.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise IngestionError("invalid_text", "The file is not a valid UTF-8 text file.") from exc


def _load_pdf(path: Path) -> list[tuple[str, int]]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(""):
            raise IngestionError("password_protected", "Password-protected PDFs are not supported.")
        pages = [(page.extract_text() or "", number) for number, page in enumerate(reader.pages, 1)]
    except IngestionError:
        raise
    except PdfReadError as exc:
        if "decrypt" in str(exc).lower() or "password" in str(exc).lower():
            raise IngestionError(
                "password_protected", "Password-protected PDFs are not supported."
            ) from exc
        raise IngestionError("corrupt_file", "The PDF is damaged or not a valid PDF.") from exc
    except Exception as exc:  # pypdf raises many types for malformed or encrypted input
        raise IngestionError(
            "corrupt_file", "The PDF could not be read. It may be damaged or encrypted."
        ) from exc
    return [(text, number) for text, number in pages if text.strip()]


def _load_docx(path: Path) -> str:
    from docx import Document as open_docx
    from docx.table import Table

    with path.open("rb") as handle:
        if handle.read(len(_OLE_MAGIC)) == _OLE_MAGIC:
            raise IngestionError(
                "password_protected",
                "This looks like a password-protected or legacy Word file. Save it as an "
                "unprotected .docx and try again.",
            )
    try:
        document = open_docx(str(path))
    except (zipfile.BadZipFile, KeyError, ValueError, OSError) as exc:
        raise IngestionError("corrupt_file", "The file is damaged or not a valid .docx.") from exc
    except Exception as exc:  # python-docx surfaces several package errors
        raise IngestionError("corrupt_file", "The file is damaged or not a valid .docx.") from exc

    blocks: list[str] = []
    for item in document.iter_inner_content():  # paragraphs and tables in document order
        if isinstance(item, Table):
            blocks.extend(_table_rows(item))
        elif item.text.strip():
            blocks.append(item.text.strip())
    return "\n\n".join(blocks)


def _table_rows(table: object) -> list[str]:
    rows: list[str] = []
    for row in table.rows:  # type: ignore[attr-defined]
        cells: list[str] = []
        for cell in row.cells:
            text = " ".join(cell.text.split())
            if text and (not cells or cells[-1] != text):  # merged cells repeat their text
                cells.append(text)
        if cells:
            rows.append(" | ".join(cells))
    return rows


# ---------------------------------------------------------------- chunking


def _splitter(size: int) -> RecursiveCharacterTextSplitter:
    return RecursiveCharacterTextSplitter(
        chunk_size=size, chunk_overlap=min(CHUNK_OVERLAP, size // 4)
    )


def split_markdown_sections(text: str) -> list[tuple[str, str]]:
    """Return (heading, body) pairs. Lines inside fenced code blocks are never headings."""
    sections: list[tuple[str, list[str]]] = [("", [])]
    in_fence = False
    for line in text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        match = None if in_fence else _HEADING.match(line)
        if match:
            sections.append((line.strip(), []))
        else:
            sections[-1][1].append(line)
    return [(heading, "\n".join(body).strip()) for heading, body in sections]


def _chunk_markdown(text: str) -> list[str]:
    chunks: list[str] = []
    for heading, body in split_markdown_sections(text):
        if not body:
            continue
        if not heading:
            chunks.extend(_splitter(CHUNK_SIZE).split_text(body))
            continue
        # Each piece carries its section heading so it can be understood on its own.
        size = max(CHUNK_SIZE - len(heading) - 1, 300)
        chunks.extend(f"{heading}\n{piece}" for piece in _splitter(size).split_text(body))
    return chunks


def _make_chunk(text: str, source: str, doc_id: str, index: int, page: int | None) -> Document:
    metadata: dict[str, object] = {"source": source, "doc_id": doc_id, "chunk_index": index}
    if page is not None:
        metadata["page"] = page
    return Document(page_content=text, metadata=metadata)


def prepare_document(path: Path, filename: str) -> PreparedDocument:
    """Load a file from `path` and chunk it. `filename` is used for metadata only."""
    source = safe_filename(filename)
    ext = extension_of(source)
    doc_id = make_doc_id(source)

    pieces: list[tuple[str, int | None]]
    if ext == ".pdf":
        pieces = [
            (chunk, page)
            for text, page in _load_pdf(path)
            for chunk in _splitter(CHUNK_SIZE).split_text(text)
        ]
    elif ext == ".md":
        pieces = [(chunk, None) for chunk in _chunk_markdown(_load_text(path))]
    elif ext == ".docx":
        pieces = [(chunk, None) for chunk in _splitter(CHUNK_SIZE).split_text(_load_docx(path))]
    else:
        pieces = [(chunk, None) for chunk in _splitter(CHUNK_SIZE).split_text(_load_text(path))]

    pieces = [(text.strip(), page) for text, page in pieces if text.strip()]
    if not pieces:
        raise _no_text_error()
    chunks = [
        _make_chunk(text, source, doc_id, index, page) for index, (text, page) in enumerate(pieces)
    ]
    return PreparedDocument(doc_id=doc_id, source=source, chunks=chunks)


def ingest_file(path: Path, filename: str, store: DocumentStore) -> IngestResult:
    prepared = prepare_document(path, filename)
    upserted, removed = store.replace_document(prepared.doc_id, prepared.chunks)
    return IngestResult(
        doc_id=prepared.doc_id, source=prepared.source, chunks=upserted, removed_stale=removed
    )
