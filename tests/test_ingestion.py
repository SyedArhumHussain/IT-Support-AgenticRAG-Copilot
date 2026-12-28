"""Ingestion: loaders, chunking, stable IDs, re-upload replacement and /api/ingest."""

from __future__ import annotations

import io
import logging
import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import ADMIN_KEY, FakePinecone, make_docx, make_pdf
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter

from it_copilot.core import config
from it_copilot.main import app
from it_copilot.rag import vectorstore
from it_copilot.services import audit
from it_copilot.services.ingestion import (
    IngestionError,
    ingest_file,
    make_doc_id,
    prepare_document,
    safe_filename,
    temporary_upload,
)


def write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def long_markdown(sections: int) -> str:
    body = "Steps to follow for this topic. " * 40  # ~1,300 characters per section
    return "\n\n".join(f"## Topic {n}\n\n{body}" for n in range(sections))


# ---------------------------------------------------------------- loaders and chunking


def test_sample_kb_produces_enough_chunks_with_headings() -> None:
    total = 0
    for path in sorted(config.SAMPLE_KB_DIR.glob("*.md")):
        prepared = prepare_document(path, path.name)
        total += len(prepared.chunks)
        for index, chunk in enumerate(prepared.chunks):
            assert len(chunk.page_content) <= config.CHUNK_SIZE
            assert chunk.metadata == {
                "source": path.name,
                "doc_id": prepared.doc_id,
                "chunk_index": index,
            }
            assert chunk.page_content.startswith("#")  # every chunk carries its heading
    assert total >= 15


def test_markdown_long_section_repeats_heading_on_every_piece(tmp_path: Path) -> None:
    path = write(tmp_path, "guide.md", long_markdown(1).encode())
    chunks = prepare_document(path, "guide.md").chunks
    assert len(chunks) >= 2
    assert all(chunk.page_content.startswith("## Topic 0\n") for chunk in chunks)


def test_markdown_heading_inside_code_fence_is_not_a_section(tmp_path: Path) -> None:
    text = "## Real\n\nIntro text.\n\n```\n# not a heading\n```\nMore text."
    path = write(tmp_path, "code.md", text.encode())
    chunks = prepare_document(path, "code.md").chunks
    assert len(chunks) == 1
    assert "# not a heading" in chunks[0].page_content


def test_txt_file(tmp_path: Path) -> None:
    path = write(tmp_path, "notes.txt", b"Reset the router by holding the button.")
    prepared = prepare_document(path, "notes.txt")
    assert prepared.chunks[0].page_content == "Reset the router by holding the button."
    assert "page" not in prepared.chunks[0].metadata


def test_pdf_file_records_page_numbers(tmp_path: Path) -> None:
    path = write(tmp_path, "vpn.pdf", make_pdf(["Page one about VPN", "Page two about MFA"]))
    chunks = prepare_document(path, "vpn.pdf").chunks
    assert [c.metadata["page"] for c in chunks] == [1, 2]
    assert "VPN" in chunks[0].page_content and "MFA" in chunks[1].page_content


def test_docx_includes_paragraphs_and_tables(tmp_path: Path) -> None:
    data = make_docx(["Printer guide"], table=[["Model", "Floor"], ["HP-400", "Third"]])
    path = write(tmp_path, "printers.docx", data)
    text = "\n".join(c.page_content for c in prepare_document(path, "printers.docx").chunks)
    assert "Printer guide" in text
    assert "Model | Floor" in text and "HP-400 | Third" in text


def _encrypted_pdf() -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf(["secret text"]))))
    writer.encrypt(user_password="pw", owner_password="owner", algorithm="RC4-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _blank_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.parametrize(
    ("name", "data", "code"),
    [
        ("bad.pdf", b"this is not a pdf at all", "corrupt_file"),
        ("locked.pdf", _encrypted_pdf(), "password_protected"),
        ("scan.pdf", _blank_pdf(), "no_text"),
        ("bad.docx", b"PK\x03\x04 not really a zip", "corrupt_file"),
        ("locked.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64, "password_protected"),
        ("binary.txt", b"abc\x00def", "invalid_text"),
        ("latin.md", "caf\xe9".encode("latin-1"), "invalid_text"),
        ("blank.md", b"   \n\n  ", "no_text"),
        ("image.png", b"\x89PNG", "unsupported_file_type"),
        ("noext", b"hello", "unsupported_file_type"),
    ],
)
def test_bad_files_are_rejected(tmp_path: Path, name: str, data: bytes, code: str) -> None:
    path = write(tmp_path, "upload.bin", data)
    with pytest.raises(IngestionError) as excinfo:
        prepare_document(path, name)
    assert excinfo.value.code == code
    assert 400 <= excinfo.value.status_code < 500


def test_temporary_upload_enforces_size_and_always_deletes(tmp_path: Path) -> None:
    with temporary_upload(io.BytesIO(b"x" * 10), ".md", max_bytes=10) as path:
        assert path.read_bytes() == b"x" * 10
    assert not path.exists()

    with pytest.raises(IngestionError) as excinfo:  # noqa: SIM117
        with temporary_upload(io.BytesIO(b"x" * 11), ".md", max_bytes=10):
            pass
    assert excinfo.value.code == "file_too_large" and excinfo.value.status_code == 413

    with pytest.raises(IngestionError) as excinfo:  # noqa: SIM117
        with temporary_upload(io.BytesIO(b""), ".md", max_bytes=10):
            pass
    assert excinfo.value.code == "empty_file"


# ---------------------------------------------------------------- stable IDs


def test_doc_id_format_and_stability() -> None:
    doc_id = make_doc_id("VPN Guide.pdf")
    assert re.fullmatch(r"[a-z0-9-]{1,40}-[0-9a-f]{12}", doc_id)
    assert doc_id.startswith("vpn-guide-pdf-")
    assert make_doc_id("  vpn guide.PDF ") == doc_id  # trimmed and lowercased
    assert make_doc_id("/some/dir/vpn guide.pdf") == doc_id  # base name only


def test_same_stem_different_extension_differ() -> None:
    assert make_doc_id("vpn.pdf") != make_doc_id("vpn.md")


def test_urdu_file_names_are_distinct() -> None:
    first, second = make_doc_id("وی پی این.md"), make_doc_id("پاس ورڈ پالیسی.md")
    assert first != second
    assert first.startswith("md-") and second.startswith("md-")
    assert make_doc_id("سب.").startswith("doc-")  # no ASCII letters or digits at all


def test_unicode_names_are_nfc_normalised() -> None:
    composed, decomposed = "caf\u00e9.md", "cafe\u0301.md"
    assert make_doc_id(composed) == make_doc_id(decomposed)


def test_safe_filename_strips_paths_and_control_characters() -> None:
    assert safe_filename("../../etc/passwd.md") == "passwd.md"
    assert safe_filename("..\\..\\windows\\evil.txt") == "evil.txt"
    assert safe_filename("bad\x00name\n.md") == "badname.md"
    for bad in ("", "..", "dir/", None):
        with pytest.raises(IngestionError):
            safe_filename(bad)


# ---------------------------------------------------------------- knowledge base writes


def _kb(client: FakePinecone) -> vectorstore.PineconeKnowledgeBase:
    from conftest import FakeEmbeddings

    return vectorstore.PineconeKnowledgeBase(
        config.get_settings(), FakeEmbeddings(), client, sleep=lambda _: None
    )


def test_reupload_shorter_version_removes_old_chunks_across_pages(tmp_path: Path) -> None:
    client = FakePinecone(page_size=2)
    kb = _kb(client)
    index = client.indexes["it-copilot-kb"]

    other = write(tmp_path, "other.md", long_markdown(3).encode())
    ingest_file(other, "other.md", kb)
    other_ids = set(index.ids())

    long_doc = write(tmp_path, "guide.md", long_markdown(8).encode())
    first = ingest_file(long_doc, "guide.md", kb)
    assert first.chunks >= 8 and first.removed_stale == 0

    index.calls.clear()
    index.pages_listed = 0
    short_doc = write(tmp_path, "guide.md", long_markdown(1).encode())
    second = ingest_file(short_doc, "Guide.md", kb)  # same normalised name

    doc_ids = [vid for vid in index.ids() if vid.startswith(f"{second.doc_id}#")]
    assert doc_ids == [f"{second.doc_id}#{i}" for i in range(second.chunks)]
    assert second.removed_stale == first.chunks - second.chunks
    assert other_ids <= set(index.ids())  # other documents are untouched

    names = [name for name, _ in index.calls]
    assert names.index("upsert") < names.index("delete")  # new chunks land first
    assert index.pages_listed > 1  # the IDs really did span several pages


def test_every_pinecone_data_call_has_a_timeout(tmp_path: Path) -> None:
    client = FakePinecone()
    kb = _kb(client)
    path = write(tmp_path, "guide.md", long_markdown(2).encode())
    ingest_file(path, "guide.md", kb)
    ingest_file(write(tmp_path, "g2.md", long_markdown(1).encode()), "guide.md", kb)
    kb.search("topic steps", 4)
    calls = client.indexes["it-copilot-kb"].calls
    assert {name for name, _ in calls} == {"upsert", "list", "delete", "query"}
    for name, kwargs in calls:
        expected = (
            config.PINECONE_QUERY_TIMEOUT_S if name == "query" else config.PINECONE_WRITE_TIMEOUT_S
        )
        assert kwargs["timeout"] == expected, name


def test_missing_index_is_created_with_configured_dimension(tmp_path: Path) -> None:
    client = FakePinecone(exists=False)
    kb = _kb(client)
    path = write(tmp_path, "guide.md", long_markdown(1).encode())
    result = ingest_file(path, "guide.md", kb)
    assert client.created[0]["dimension"] == config.get_settings().EMBEDDING_DIMENSION
    assert client.created[0]["metric"] == "cosine"
    assert len(client.indexes["it-copilot-kb"].ids()) == result.chunks


def test_dimension_mismatch_raises_without_deleting(tmp_path: Path) -> None:
    client = FakePinecone(dimension=1536)
    kb = _kb(client)
    path = write(tmp_path, "guide.md", long_markdown(1).encode())
    with pytest.raises(vectorstore.IndexDimensionMismatch) as excinfo:
        ingest_file(path, "guide.md", kb)
    message = str(excinfo.value)
    assert "1536" in message and "PINECONE_INDEX_NAME" in message
    assert client.deleted_indexes == []
    assert client.indexes["it-copilot-kb"].calls == []  # nothing written or deleted


# ---------------------------------------------------------------- /api/ingest


@pytest.fixture
def client(knowledge_base: vectorstore.PineconeKnowledgeBase) -> TestClient:
    with TestClient(app) as test_client:
        yield test_client


def post_file(client: TestClient, name: str, data: bytes, key: str | None = ADMIN_KEY) -> object:
    headers = {"X-Admin-Key": key} if key is not None else {}
    return client.post("/api/ingest", files={"file": (name, data, "text/plain")}, headers=headers)


def assert_error(response: object, status: int, code: str) -> None:
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error", "message", "request_id"}
    assert body["error"] == code


def test_ingest_success(client: TestClient, fake_pinecone: FakePinecone) -> None:
    response = post_file(client, "vpn.md", b"## VPN\n\nUse GlobalProtect to connect.")
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "vpn.md" and body["chunks"] == 1 and body["removed_stale"] == 0
    assert body["doc_id"] == make_doc_id("vpn.md")
    assert fake_pinecone.indexes["it-copilot-kb"].ids() == [f"{body['doc_id']}#0"]


def test_ingest_missing_key(client: TestClient) -> None:
    assert_error(post_file(client, "vpn.md", b"text", key=None), 401, "unauthorized")


def test_ingest_wrong_key(client: TestClient) -> None:
    assert_error(post_file(client, "vpn.md", b"text", key="wrong"), 401, "unauthorized")


def test_ingest_disabled_without_configured_key(client: TestClient, use_settings) -> None:
    use_settings(ADMIN_API_KEY=None)
    assert_error(post_file(client, "vpn.md", b"text"), 403, "ingest_disabled")


def test_ingest_oversized_declared_length(client: TestClient) -> None:
    big = b"a" * (2 * 1024 * 1024)  # MAX_UPLOAD_MB is 1 in tests
    assert_error(post_file(client, "big.txt", big), 413, "file_too_large")


def test_ingest_oversized_file_within_multipart_allowance(client: TestClient) -> None:
    just_over = b"a" * (1024 * 1024 + 10)  # passes the header check, fails while reading
    assert_error(post_file(client, "big.txt", just_over), 413, "file_too_large")


def test_ingest_unsafe_file_name_is_reduced_to_base_name(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    response = post_file(client, "../../etc/evil.md", b"## Note\n\nSafe content here.")
    assert response.status_code == 200
    assert response.json()["source"] == "evil.md"
    assert list(scratch.iterdir()) == []  # temp file was deleted
    assert not (tmp_path / "etc").exists()


def test_ingest_unsupported_type_and_bad_file(client: TestClient) -> None:
    assert_error(post_file(client, "malware.exe", b"MZ"), 415, "unsupported_file_type")
    assert_error(post_file(client, "broken.pdf", b"not a pdf"), 422, "corrupt_file")
    assert_error(post_file(client, "empty.md", b""), 400, "empty_file")


def test_ingest_dimension_mismatch_returns_409(
    monkeypatch: pytest.MonkeyPatch, use_settings
) -> None:
    kb = _kb(FakePinecone(dimension=1536))
    monkeypatch.setattr(vectorstore, "get_knowledge_base", lambda: kb)
    with TestClient(app) as test_client:
        response = post_file(test_client, "vpn.md", b"## VPN\n\nText.")
    assert_error(response, 409, "index_dimension_mismatch")


# ---------------------------------------------------------------- upload log


def uploads() -> list[tuple[str, str]]:
    """(file name, result) of every logged upload, oldest first."""
    rows = reversed(audit.get_audit_log().recent_uploads())
    return [(row["file_name"], row["result"]) for row in rows]


def test_uploads_are_logged_with_time_name_and_result(client: TestClient) -> None:
    response = post_file(client, "../vpn.md", b"## VPN\n\nUse GlobalProtect.")
    post_file(client, "malware.exe", b"MZ")
    post_file(client, "broken.pdf", b"not a pdf")
    post_file(client, "n" * 300 + ".md", b"text")
    post_file(client, "big.txt", b"a" * (1024 * 1024 + 10))
    post_file(client, "huge.txt", b"a" * (2 * 1024 * 1024))
    assert uploads() == [
        ("vpn.md", "success"),
        ("malware.exe", "unsupported_file_type"),
        ("broken.pdf", "corrupt_file"),
        ("n" * 255, "invalid_filename"),
        ("big.txt", "file_too_large"),
        ("", "file_too_large"),  # refused from its headers, before the name was read
    ]
    first = audit.get_audit_log().recent_uploads()[-1]
    assert first["request_id"] == response.json()["request_id"]
    assert datetime.now(UTC) - datetime.fromisoformat(first["created_at"]) < timedelta(minutes=1)


@pytest.mark.parametrize(
    ("error", "result"),
    [
        (vectorstore.ProviderUnavailable("pinecone"), "service_unavailable"),
        (vectorstore.IndexDimensionMismatch("size"), "index_dimension_mismatch"),
        (RuntimeError("boom"), "internal_error"),
    ],
)
def test_failed_storage_is_logged(
    knowledge_base: vectorstore.PineconeKnowledgeBase,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    result: str,
) -> None:
    def fail(*_: object) -> None:
        raise error

    monkeypatch.setattr(knowledge_base, "replace_document", fail)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        assert post_file(test_client, "vpn.md", b"text").json()["error"] == result
    assert uploads() == [("vpn.md", result)]


def test_admin_key_is_never_logged(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    post_file(client, "vpn.md", b"## VPN\n\nText.")
    post_file(client, "vpn.md", b"text", key="wrong-key-attempt")
    post_file(client, "vpn.md", b"text", key=None)
    assert uploads() == [("vpn.md", "success")]  # no database rows without a valid key
    assert caplog.text.count("refused: unauthorized") == 2
    raw = b"".join(p.read_bytes() for p in config.AUDIT_DB_PATH.parent.glob("audit.db*"))
    for key in (ADMIN_KEY, "wrong-key-attempt"):
        assert key not in caplog.text and key.encode() not in raw


def test_upload_log_failure_does_not_break_upload(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    broken = audit.AuditLog(tmp_path / "missing-dir" / "audit.db")
    monkeypatch.setattr(audit, "get_audit_log", lambda: broken)
    assert post_file(client, "vpn.md", b"## VPN\n\nText.").status_code == 200
