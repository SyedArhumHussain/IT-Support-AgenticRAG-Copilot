"""Graph state, structured LLM outputs and provider errors."""

from __future__ import annotations

import operator
from typing import Annotated, Literal

from langchain_core.documents import Document
from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import TypedDict  # pydantic needs this on Python < 3.12

SourceUsed = Literal["private_kb", "web_search", "direct", "insufficient_evidence"]
Grade = Literal["good", "weak"]


class Citation(TypedDict):
    id: int
    title: str
    url: str
    type: Literal["private_kb", "web"]


class WebResult(TypedDict):
    title: str
    url: str
    content: str


class GraphInput(TypedDict):
    """Callers (API, Studio, tests) send only the question."""

    question: str


class GraphState(TypedDict, total=False):
    question: str
    current_query: str
    kb_docs: list[Document]
    web_results: list[WebResult]
    kb_grade: str
    web_grade: str
    answer: str
    source_used: str
    retry_count: int
    trace: Annotated[list[str], operator.add]
    citations: list[Citation]
    warning: str | None  # set when a generated answer cites no valid evidence


# Strict json_schema mode requires every field to be required. Docstrings and field
# descriptions are sent to the model as part of the schema.
class RouteDecision(BaseModel):
    """Where to send the user's question."""

    model_config = ConfigDict(extra="forbid")
    route: Literal["kb", "direct"] = Field(
        description="'direct' only for greetings, thanks or small talk; otherwise 'kb'."
    )


class GradeDecision(BaseModel):
    """Whether the evidence is good enough to answer the question."""

    model_config = ConfigDict(extra="forbid")
    grade: Grade = Field(
        description="'good' only if the evidence specifically answers the question; else 'weak'."
    )


class ProviderUnavailable(Exception):
    """A required external service (Pinecone, OpenAI) failed or is not configured.

    `public_message` is written by us and is safe to show to users; the
    underlying SDK error is kept as `__cause__` for server-side logs only.
    """

    error_code = "service_unavailable"

    def __init__(self, service: str, public_message: str | None = None) -> None:
        self.service = service
        self.public_message = public_message or (
            "A required service is temporarily unavailable. Please try again shortly, "
            "or contact the IT Service Desk if this continues."
        )
        super().__init__(f"{service} unavailable")


class KnowledgeBaseNotReady(ProviderUnavailable):
    """The Pinecone index does not exist yet, i.e. the KB was never loaded."""

    error_code = "kb_not_ready"

    def __init__(self) -> None:
        super().__init__(
            "pinecone",
            "The company knowledge base hasn't been loaded yet. An administrator needs to "
            "ingest the knowledge base documents before questions can be answered.",
        )
