"""Graph nodes and routing functions.

Failure policy: invalid model output degrades safely (route -> kb, grade -> weak) and
web search failures count as weak evidence. Outages of OpenAI or Pinecone raise
ProviderUnavailable, which the graph lets through so the API can return HTTP 503.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any, Literal, TypeVar
from urllib.parse import urlparse

from langchain_core.documents import Document
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langgraph.types import Command
from pydantic import BaseModel, ValidationError

from it_copilot.core import config
from it_copilot.core.config import secret_value
from it_copilot.core.logging import get_logger
from it_copilot.rag import prompts, vectorstore
from it_copilot.rag.state import (
    Citation,
    GradeDecision,
    GraphState,
    ProviderUnavailable,
    RouteDecision,
    WebResult,
)

log = get_logger(__name__)

ModelT = TypeVar("ModelT", bound=BaseModel)
_MAX_QUERY_LENGTH = 500
_MAX_WEB_CONTENT = 2000
_DIRECT_FALLBACK = "Hello! I'm the NovaRetail IT support copilot. How can I help with IT today?"


# ---------------------------------------------------------------- clients


@lru_cache(maxsize=1)
def get_chat_model() -> Any:
    from langchain_openai import ChatOpenAI

    settings = config.get_settings()
    key = secret_value(settings.OPENAI_API_KEY)
    if not key:
        raise ProviderUnavailable(
            "openai", "The language model service is not configured (OPENAI_API_KEY is missing)."
        )
    # No max_tokens (a low cap can cut off reasoning models) and no temperature
    # (reasoning models reject it).
    return ChatOpenAI(
        model=settings.OPENAI_CHAT_MODEL,
        api_key=key,
        timeout=config.LLM_TIMEOUT_S,
        max_retries=config.LLM_MAX_RETRIES,
    )


class WebSearchNotConfigured(RuntimeError):
    pass


@lru_cache(maxsize=1)
def get_tavily_client() -> Any:
    from tavily import TavilyClient

    key = secret_value(config.get_settings().TAVILY_API_KEY)
    if not key:
        raise WebSearchNotConfigured("TAVILY_API_KEY is missing")
    return TavilyClient(api_key=key)


# ---------------------------------------------------------------- LLM calls


class InvalidModelOutput(Exception):
    pass


def _error_code(exc: Exception) -> str | None:
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        inner = body.get("error", body)
        if isinstance(inner, dict) and isinstance(inner.get("code"), str):
            return inner["code"]
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) else None


def _is_invalid_output(exc: Exception) -> bool:
    import openai

    if isinstance(exc, OutputParserException | ValidationError | json.JSONDecodeError):
        return True
    # A reply cut off by the length limit or blocked by the content filter has no valid JSON.
    if isinstance(exc, openai.LengthFinishReasonError | openai.ContentFilterFinishReasonError):
        return True
    # Some OpenAI-compatible backends report schema violations as HTTP 400 json_validate_failed.
    return isinstance(exc, openai.BadRequestError) and _error_code(exc) == "json_validate_failed"


def _is_provider_failure(exc: Exception) -> bool:
    import openai

    return isinstance(exc, openai.OpenAIError | TimeoutError | ConnectionError)


def _messages(system: str, user: str) -> list[BaseMessage]:
    return [SystemMessage(content=system), HumanMessage(content=user)]


def _call_model(runnable: Any, system: str, user: str) -> Any:
    try:
        return runnable.invoke(_messages(system, user))
    except ProviderUnavailable:
        raise
    except Exception as exc:
        if _is_invalid_output(exc):
            raise InvalidModelOutput from exc
        if _is_provider_failure(exc):
            log.warning("LLM call failed: %s", type(exc).__name__)
            raise ProviderUnavailable("openai") from exc
        raise


def invoke_structured(schema: type[ModelT], system: str, user: str) -> ModelT | None:
    """Return the parsed model, or None when the output is invalid."""
    runnable = get_chat_model().with_structured_output(schema, method="json_schema", strict=True)
    try:
        result = _call_model(runnable, system, user)
    except InvalidModelOutput:
        log.info("Invalid %s output from the model", schema.__name__)
        return None
    return result if isinstance(result, schema) else None


def invoke_text(system: str, user: str) -> str:
    try:
        message = _call_model(get_chat_model(), system, user)
    except InvalidModelOutput as exc:
        raise ProviderUnavailable("openai") from exc
    return _message_text(message)


def _message_text(message: Any) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content.strip()
    parts = []
    for part in content or []:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type") == "text":
            parts.append(str(part.get("text", "")))
    return "".join(parts).strip()


# ---------------------------------------------------------------- redaction

_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"\beyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]{5,}"), "[REDACTED_TOKEN]"),
    (
        re.compile(
            r"(?i)\b(password|passwd|pwd|passcode|passphrase|pin|secret|token|api[ _-]?key|"
            r"access[ _-]?key|client[ _-]?secret|otp|mfa code)"
            r"([\"']?\s*(?:(?:\bis\b|=|:)\s*)+)\S+"
        ),
        r"\1\2[REDACTED_SECRET]",
    ),
    (
        re.compile(
            r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}|\bgsk_[A-Za-z0-9]{16,}|\btvly-[A-Za-z0-9-]{16,}"
            r"|\bpcsk_[A-Za-z0-9_]{16,}|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{20,}"
        ),
        "[REDACTED_SECRET]",
    ),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[REDACTED_EMAIL]"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "[REDACTED_IP]"),
    (re.compile(r"(?i)\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b"), "[REDACTED_IP]"),
    (
        re.compile(r"(?i)\b(?:[0-9a-f]{1,4}:)+:(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?"),
        "[REDACTED_IP]",
    ),
    # Long mixed letter-and-digit strings look like keys or tokens.
    (
        re.compile(r"\b(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{24,}\b"),
        "[REDACTED_SECRET]",
    ),
]


def redact(text: str) -> str:
    """Remove emails, IPs and credential-like strings before a web search or audit write."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


# ---------------------------------------------------------------- web search


def _parse_tavily(response: Any) -> list[WebResult]:
    if not isinstance(response, dict) or not isinstance(response.get("results"), list):
        raise ValueError("unexpected Tavily response shape")
    results: list[WebResult] = []
    for item in response["results"]:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        content = str(item.get("content") or "").strip()
        if urlparse(url).scheme not in ("http", "https") or not content:
            continue
        title = str(item.get("title") or "").strip() or url
        results.append({"title": title[:200], "url": url, "content": content[:_MAX_WEB_CONTENT]})
    return results


def tavily_search(query: str) -> list[WebResult]:
    from tavily.errors import (
        BadRequestError,
        ForbiddenError,
        InvalidAPIKeyError,
        MissingAPIKeyError,
        UsageLimitExceededError,
    )

    permanent = (
        BadRequestError,
        ForbiddenError,
        InvalidAPIKeyError,
        MissingAPIKeyError,
        UsageLimitExceededError,
        ValueError,
    )
    client = get_tavily_client()
    attempts = 1 + config.TAVILY_RETRIES
    for attempt in range(1, attempts + 1):
        try:
            response = client.search(
                query,
                max_results=config.get_settings().TOP_K,
                search_depth="basic",
                timeout=config.TAVILY_TIMEOUT_S,
            )
            return _parse_tavily(response)
        except permanent:
            raise
        except Exception:
            if attempt == attempts:
                raise
            log.info("Tavily attempt %d failed; retrying", attempt)
    return []  # unreachable: the loop returns or raises


# ---------------------------------------------------------------- evidence and citations

# [1], [1, 2] and 【1】; gpt-oss sometimes adds a "†..." locator inside 【】.
_CITATION = re.compile(
    r"([ \t]?)[\[【]\s*(\d{1,3}(?:\s*[,，、]\s*\d{1,3})*)\s*(?:†[^\]】\n]*)?[\]】]"
)


def _kb_title(doc: Document) -> str:
    source = str(doc.metadata.get("source") or "document")
    title = source.replace("\\", "/").rsplit("/", 1)[-1]  # file name only, never a path
    page = doc.metadata.get("page")
    return f"{title} (page {int(page)})" if isinstance(page, int | float) else title


def kb_evidence(docs: list[Document]) -> list[tuple[Citation, str]]:
    return [
        ({"id": number, "title": _kb_title(doc), "url": "", "type": "private_kb"}, doc.page_content)
        for number, doc in enumerate(docs, 1)
    ]


def web_evidence(results: list[WebResult]) -> list[tuple[Citation, str]]:
    return [
        ({"id": number, "title": r["title"], "url": r["url"], "type": "web"}, r["content"])
        for number, r in enumerate(results, 1)
    ]


def finalize_citations(answer: str, evidence: list[Citation]) -> tuple[str, list[Citation]]:
    """Normalise [1], [1, 2] and 【1】 to [n], drop unknown numbers, return cited items.

    If the answer cites nothing valid, no citations are returned: listing evidence the
    answer never pointed to would make an unverified answer look sourced.
    """
    by_id = {item["id"]: item for item in evidence}
    cited: set[int] = set()

    def replace(match: re.Match[str]) -> str:
        numbers = [int(n) for n in re.findall(r"\d+", match.group(2))]
        valid = [n for n in dict.fromkeys(numbers) if n in by_id]
        cited.update(valid)
        if not valid:
            return ""  # drop the marker and the space before it
        return match.group(1) + "".join(f"[{n}]" for n in valid)

    text = _CITATION.sub(replace, answer)
    return text.strip(), [by_id[n] for n in sorted(cited)]


# ---------------------------------------------------------------- nodes


def _question(state: GraphState) -> str:
    return (state.get("question") or "").strip()


def _query(state: GraphState) -> str:
    return state.get("current_query") or _question(state)


def route_question(state: GraphState) -> Command[Literal["direct_answer", "retrieve_kb"]]:
    question = _question(state)
    decision = invoke_structured(RouteDecision, prompts.ROUTER_SYSTEM, prompts.route_user(question))
    route = decision.route if decision else "kb"
    return Command(
        update={
            "current_query": question,
            "retry_count": 0,
            "trace": [f"route_question: {route}"],
        },
        goto="direct_answer" if route == "direct" else "retrieve_kb",
    )


def direct_answer(state: GraphState) -> dict[str, Any]:
    text = invoke_text(prompts.DIRECT_SYSTEM, prompts.direct_user(_question(state)))
    return {
        "answer": text or _DIRECT_FALLBACK,
        "source_used": "direct",
        "citations": [],
        "trace": ["direct_answer: done"],
    }


def retrieve_kb(state: GraphState) -> dict[str, Any]:
    docs = vectorstore.get_knowledge_base().search(_query(state), config.get_settings().TOP_K)
    return {"kb_docs": docs, "trace": [f"retrieve_kb: {len(docs)} chunks"]}


def _grade(system: str, question: str, items: list[tuple[str, str]]) -> str:
    if not items:
        return "weak"  # nothing to grade, so no LLM call
    decision = invoke_structured(GradeDecision, system, prompts.grade_user(question, items))
    return decision.grade if decision else "weak"


def grade_kb(state: GraphState) -> dict[str, Any]:
    items = [(c["title"], text) for c, text in kb_evidence(state.get("kb_docs") or [])]
    grade = _grade(prompts.GRADE_KB_SYSTEM, _question(state), items)
    return {"kb_grade": grade, "trace": [f"grade_kb: {grade}"]}


def search_web(state: GraphState) -> dict[str, Any]:
    try:
        results = tavily_search(redact(_query(state)))
    except Exception as exc:  # any web failure is weak evidence, never an outage
        log.warning("Web search failed: %s", type(exc).__name__)
        return {"web_results": [], "trace": ["search_web: failed"]}
    return {"web_results": results, "trace": [f"search_web: {len(results)} results"]}


def grade_web(state: GraphState) -> dict[str, Any]:
    items = [(c["title"], text) for c, text in web_evidence(state.get("web_results") or [])]
    grade = _grade(prompts.GRADE_WEB_SYSTEM, _question(state), items)
    return {"web_grade": grade, "trace": [f"grade_web: {grade}"]}


def _generate(
    state: GraphState, system: str, evidence: list[tuple[Citation, str]]
) -> tuple[str, list[Citation]]:
    items = [(citation["title"], text) for citation, text in evidence]
    text = invoke_text(system, prompts.generate_user(_question(state), items))
    return finalize_citations(text, [citation for citation, _ in evidence])


def _unverified_warning(citations: list[Citation]) -> str | None:
    return None if citations else prompts.UNVERIFIED_WARNING


def generate_from_kb(state: GraphState) -> dict[str, Any]:
    answer, citations = _generate(
        state, prompts.GENERATE_KB_SYSTEM, kb_evidence(state.get("kb_docs") or [])
    )
    if not answer:
        return _insufficient_update("generate_from_kb: done")
    return {
        "answer": answer,
        "source_used": "private_kb",
        "citations": citations,
        "warning": _unverified_warning(citations),
        "trace": ["generate_from_kb: done"],
    }


def generate_from_web(state: GraphState) -> dict[str, Any]:
    answer, citations = _generate(
        state, prompts.GENERATE_WEB_SYSTEM, web_evidence(state.get("web_results") or [])
    )
    if not answer:
        return _insufficient_update("generate_from_web: done")
    return {
        "answer": f"{answer}\n\n{prompts.WEB_NOTICE}",
        "source_used": "web_search",
        "citations": citations,
        "warning": _unverified_warning(citations),
        "trace": ["generate_from_web: done"],
    }


def _clean_query(raw: str) -> str:
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return ""
    query = re.sub(r"(?i)^(rewritten )?query:\s*", "", lines[0])
    return query.strip("\"'` ")[:_MAX_QUERY_LENGTH]


def rewrite_query(state: GraphState) -> dict[str, Any]:
    current = _query(state)
    rewritten = _clean_query(
        invoke_text(prompts.REWRITE_SYSTEM, prompts.rewrite_user(_question(state), current))
    )
    changed = bool(rewritten) and rewritten != current
    return {
        "current_query": rewritten if changed else current,
        "retry_count": (state.get("retry_count") or 0) + 1,
        "trace": [f"rewrite_query: {'rewritten' if changed else 'unchanged'}"],
    }


def _insufficient_update(trace_entry: str) -> dict[str, Any]:
    return {
        "answer": prompts.INSUFFICIENT_MESSAGE,
        "source_used": "insufficient_evidence",
        "citations": [],
        "trace": [trace_entry],
    }


def insufficient(state: GraphState) -> dict[str, Any]:
    return _insufficient_update("insufficient: done")


# ---------------------------------------------------------------- routing


def _retry_or_give_up(state: GraphState) -> Literal["rewrite_query", "insufficient"]:
    if (state.get("retry_count") or 0) < config.get_settings().MAX_RETRIES:
        return "rewrite_query"
    return "insufficient"


def route_after_kb_grade(
    state: GraphState,
) -> Literal["generate_from_kb", "search_web", "rewrite_query", "insufficient"]:
    if state.get("kb_grade") == "good":
        return "generate_from_kb"
    if config.get_settings().WEB_FALLBACK_ENABLED:
        return "search_web"
    return _retry_or_give_up(state)


def route_after_web_grade(
    state: GraphState,
) -> Literal["generate_from_web", "rewrite_query", "insufficient"]:
    if state.get("web_grade") == "good":
        return "generate_from_web"
    return _retry_or_give_up(state)
