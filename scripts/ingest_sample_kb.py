"""Load the sample knowledge base in data/sample_kb into Pinecone.

Calls OpenAI (embeddings) and Pinecone, so it needs OPENAI_API_KEY and PINECONE_API_KEY.
Safe to run again: each file replaces its previous version.

    uv run python scripts/ingest_sample_kb.py
"""

from __future__ import annotations

import sys

from pydantic import ValidationError

from it_copilot.core import config
from it_copilot.core.logging import configure_logging
from it_copilot.rag.state import ProviderUnavailable
from it_copilot.rag.vectorstore import IndexDimensionMismatch, get_knowledge_base
from it_copilot.services.ingestion import IngestionError, ingest_file


def _describe(exc: ProviderUnavailable) -> str:
    cause = f" ({type(exc.__cause__).__name__})" if exc.__cause__ else ""
    return f"{exc.service}: {exc.public_message}{cause}"


def main() -> int:
    try:
        settings = config.get_settings()
    except ValidationError as exc:
        problems = "; ".join(str(err["msg"]) for err in exc.errors(include_input=False))
        print(f"Invalid configuration: {problems}", file=sys.stderr)
        return 1
    configure_logging(settings.LOG_LEVEL)

    files = sorted(config.SAMPLE_KB_DIR.glob("*.md"))
    if not files:
        print(f"No Markdown files found in {config.SAMPLE_KB_DIR}", file=sys.stderr)
        return 1

    print(
        f"Ingesting {len(files)} files into index '{settings.PINECONE_INDEX_NAME}', "
        f"namespace '{settings.PINECONE_NAMESPACE}'"
    )
    total = 0
    try:
        knowledge_base = get_knowledge_base()
        for path in files:
            result = ingest_file(path, path.name, knowledge_base)
            total += result.chunks
            print(
                f"  {result.source}: {result.chunks} chunks "
                f"(doc_id {result.doc_id}, {result.removed_stale} stale chunks removed)"
            )
    except ProviderUnavailable as exc:
        print(f"Ingestion failed. {_describe(exc)}", file=sys.stderr)
        return 1
    except (IndexDimensionMismatch, IngestionError) as exc:
        print(f"Ingestion failed: {exc}", file=sys.stderr)
        return 1
    print(f"Done: {total} chunks indexed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
